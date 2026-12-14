"""FastAPI app. Stage 6: login, read-only Kite calls, watchlists, indices, live prices,
Event and Position pages with the trade engine, kill switch, auto square-off,
startup reconciliation and the protection check.

DRY_RUN=true (default) simulates every order. DRY_RUN=false sends real orders
through broker.LiveBroker; the UI then shows a LIVE banner.

Endpoints are async so all DB/state access stays on the event-loop thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from kiteconnect import KiteConnect
from pydantic import BaseModel

from . import __version__
from . import constituents as cons
from . import instruments as inst
from . import journal as jr
from . import cloudsync, maintenance
from . import screener as scr
from . import security
from . import settings_store
from . import events as evs
from . import watchlists as wl
from .broker import BrokerError, DryRunBroker, LiveBroker
from .config import PROJECT_ROOT, Settings
from .db import open_db, schema_version
from .engine import EngineError, TradeEngine
from .kite_client import KiteGateway
from .kite_errors import ErrorKind, KiteCallError
from .prices import PriceHub
from .reconcile import Reconciler
from .session import SessionStore
from .squareoff import SquareOff, SquareOffBusy, SquareOffUnavailable
from .order_gateway import OrderGateway
from .system import SuspendMonitor
from .ticker import TickerService, _default_factory, _reactor_call

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

PROBE_INTERVAL_S = 30
ORDER_POLL_INTERVAL_S = 3
SQUAREOFF_CHECK_S = 5
CHARGES_INTERVAL_S = 60
MAX_LTP_KEYS = 1000
MAX_QUOTE_KEYS = 500

ERROR_STATUS = {
    ErrorKind.TOKEN: 401,
    ErrorKind.IP_NOT_ALLOWED: 403,
    ErrorKind.PERMISSION: 403,
    ErrorKind.INPUT: 400,
    ErrorKind.RATE_LIMIT: 429,
    ErrorKind.NETWORK: 503,
}


class LoginRequest(BaseModel):
    request_token: str


class WatchlistBody(BaseModel):
    name: str


class ItemBody(BaseModel):
    exchange: str
    tradingsymbol: str


class AnnotateBody(BaseModel):
    notes: str | None = None
    tags: list[str] | None = None


class SimFillBody(BaseModel):
    order_id: str
    quantity: int
    price: str | None = None




class AppState:
    def __init__(
        self,
        settings: Settings,
        now: Callable[[], datetime],
        kite_factory: Callable[..., Any],
        ticker_factory: Callable[[str, str], Any],
        call_in_reactor: Callable[..., None],
        csv_fetcher: Callable[[str], str],
        background_tasks: bool = True,
    ) -> None:
        self.settings = settings
        self.now = now
        self.background_tasks = background_tasks
        self._tasks: set[asyncio.Task[None]] = set()
        self.db = open_db(settings.db_path)
        self.sessions = SessionStore(self.db)
        self.gateway = KiteGateway(
            settings.api_key, settings.api_secret, now=now,
            kite_factory=kite_factory, on_token_invalid=self._token_invalid,
        )
        self.prices = PriceHub()
        self.order_gateway = OrderGateway(settings.gateway, now) if settings.gateway and settings.gateway.enabled \
            else None
        order_client = (kite_factory(api_key=settings.api_key, proxies=self.order_gateway.proxies)
                        if self.order_gateway else None)
        self.broker: DryRunBroker | LiveBroker = (
            DryRunBroker(self.db, now) if settings.dry_run else
            LiveBroker(self.gateway, now, order_client=order_client, order_gateway=self.order_gateway))
        self.engine = TradeEngine(self.db, self.broker, now, notify=self.notify_trades)
        self.squareoff = SquareOff(self.db, self.broker, self.engine, now, settings.auto_squareoff_time,
                                   notify=self.notify_trades)
        self.reconciler = Reconciler(self.db, self.broker, self.engine, now, notify=self.notify_trades,
                                     squaring_off=lambda: self.squareoff.running_id is not None)
        self.journal = self.engine.journal
        self.system_info: dict[str, Any] = {}
        self.history_target = cloudsync.resolve_target(settings.cloud_dir)
        self._history_version: tuple[Any, ...] | None = None
        self._history_lock = asyncio.Lock()
        self.last_suspend: dict[str, Any] | None = None
        self.candles = scr.CandleCache(self.db, self.gateway.historical, now,
                                       logged_in=lambda: not self.login_needed)
        self._placing: set[int] = set()
        self._notify_pending = False
        self.ticker = TickerService(self._on_ticks, now,
                                    ticker_factory=ticker_factory, call_in_reactor=call_in_reactor)
        if isinstance(self.broker, LiveBroker):
            self.ticker.on_order_update = self.broker.deliver_update  # Kite order updates over the socket
        self.index_config = cons.load_index_config(settings.indices_config)
        self.csv_fetcher = csv_fetcher
        self.constituents_dir = settings.db_path.parent / "constituents"
        self.session = self.sessions.load_valid(now())
        self.gateway.set_access_token(self.session.access_token if self.session else None)
        self.user_name: str | None = None
        self.instrument_refresh: dict[str, object] = {"running": False, "error": None}
        self.constituent_refresh: dict[str, object] = {"running": False}
        self._refresh_lock = asyncio.Lock()
        self._constituent_lock = asyncio.Lock()
        self.update_subscriptions()

    # ------------------------------------------------------------ background helpers

    def spawn(self, coro: Awaitable[None]) -> None:
        """Run a coroutine in the background (skipped in tests that disable it)."""
        if not self.background_tasks:
            coro.close()  # type: ignore[attr-defined]
            return
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_ticks(self, ticks: list[dict[str, Any]]) -> None:
        self.prices.update_from_ticks(ticks)
        self.broker.on_ticks(ticks)  # DRY_RUN: simulated orders fill against live prices

    def notify_trades(self) -> None:
        """Tell browsers that trades/events changed (coalesced)."""
        if self._notify_pending:
            return
        self._notify_pending = True

        async def push() -> None:
            await asyncio.sleep(0.05)
            self._notify_pending = False
            await self.prices.broadcast({"type": "trades"})

        self.spawn(push())
        if not self.background_tasks:
            self._notify_pending = False

    # ------------------------------------------------------------ orders

    async def fetch_charges(self) -> dict[int, str]:
        """Kite contract-note charges for closed trades that don't have them yet."""
        done: dict[int, str] = {}
        if self.login_needed:
            return done
        for tid in self.journal.charges_pending():
            params = self.journal.contract_note_params(tid)
            if not params:
                continue
            try:
                note = await self.gateway.virtual_contract_note(params)
            except KiteCallError as err:
                log.warning("charges for trade %s not fetched: %s", tid, err.message)
                break  # try again on the next run
            self.journal.record_charges(tid, note)
            done[tid] = self.journal.summary(tid)["charges"]
        if done:
            self.notify_trades()
        return done

    async def sync_history(self, force: bool = False) -> dict[str, Any]:
        """Back up the database (locally and to the cloud folder) and export readable history,
        if trade history changed since the last copy or no copy was made today."""
        version = cloudsync.history_version(self.db)
        state = cloudsync.load_state(self.db) or {}
        today = self.now().date().isoformat()
        if not force and version == self._history_version and (state.get("ok_at") or "")[:10] == today \
                and not state.get("error"):
            return cloudsync.status_dict(state, self.history_target, self.now())
        async with self._history_lock:
            try:
                info = await asyncio.to_thread(cloudsync.run, self.settings.db_path,
                                               self.settings.db_path.parent / "backups", self.history_target,
                                               self.now().date())
            except Exception as exc:  # noqa: BLE001 - shown as a banner; retried next minute
                log.error("trade history copy failed: %s", exc)
                cloudsync.save_state(self.db, False, self.now(), error=f"{type(exc).__name__}: {exc}")
            else:
                cloudsync.save_state(self.db, True, self.now(), info)
                self._history_version = version
                if self.history_target is not None:
                    maintenance.secure(self.history_target)
        self.notify_trades()
        return cloudsync.status_dict(cloudsync.load_state(self.db), self.history_target, self.now())

    def record_suspend(self, start: float, end: float) -> None:
        tz = self.settings.timezone
        a, b = datetime.fromtimestamp(start, tz), datetime.fromtimestamp(end, tz)
        open_t, close_t = datetime.strptime("09:15", "%H:%M").time(), datetime.strptime("15:30", "%H:%M").time()
        in_market = a.weekday() < 5 and a.time() < close_t and b.time() > open_t
        self.last_suspend = {"from": a.isoformat(), "to": b.isoformat(),
                             "minutes": round((end - start) / 60), "market_hours": in_market}
        self.engine.audit("SUSPENDED", f"The computer was asleep {a:%H:%M}-{b:%H:%M} ({self.last_suspend['minutes']} min)"
                          + ("; fills and stop-losses were not tracked meanwhile. Checked again on wake." if in_market else ""),
                          level=logging.ERROR if in_market else logging.WARNING)
        self.notify_trades()

    def entry_block(self) -> str | None:
        """Why new entries are refused right now (startup check, kill switch, square-off time)."""
        return self.reconciler.entry_block() or self.squareoff.entry_block()

    async def margin_check(self, ev: dict[str, Any]) -> dict[str, object]:
        """Required margin (Kite order margins) vs available equity margin."""
        result = await self.gateway.order_margins(evs.margin_params(ev))
        paise = Decimal("0.01")
        required = Decimal(str(result[0]["total"])).quantize(paise)
        margins = await self.gateway.margins("equity")
        available = Decimal(str(margins["net"])).quantize(paise)
        return {"required": str(required), "available": str(available),
                "sufficient": required <= available}

    async def place_event(self, event_id: int) -> int:
        if event_id in self._placing:
            raise EngineError("this row is already being placed", 409)
        self._placing.add(event_id)
        try:
            block = self.entry_block()
            if block:
                raise EngineError(f"New entries are blocked: {block}", 409)
            ev = evs.get(self.db, event_id)
            if ev.get("problem"):
                raise EngineError(ev["problem"], 409)
            check = await self.margin_check(ev)
            if not check["sufficient"]:
                raise EngineError(f"Insufficient margin: required {check['required']}, "
                                  f"available {check['available']}", 409)
            trade_id = await self.engine.place_entry(ev)
            evs.delete(self.db, event_id)  # the row moves to the Position Page
            return trade_id
        finally:
            self._placing.discard(event_id)

    # ------------------------------------------------------------ session

    def _token_invalid(self) -> None:
        log.warning("Kite rejected the access token; login needed")
        self.sessions.clear()
        self.session = None
        self.ticker.stop()

    def check_expiry(self) -> None:
        if self.session and not self.session.valid_at(self.now()):
            log.info("Kite access token expired at %s", self.session.expires_at.isoformat())
            self.sessions.clear()
            self.session = None
            self.gateway.set_access_token(None)
            self.ticker.stop()

    @property
    def login_needed(self) -> bool:
        self.check_expiry()
        return self.session is None or not self.gateway.has_token

    async def complete_login(self, request_token: str) -> None:
        data = await self.gateway.generate_session(request_token.strip())
        self.session = self.sessions.save(data["user_id"], data["access_token"], self.now())
        self.user_name = data.get("user_name")
        log.info("Logged in to Kite as %s; token valid until %s",
                 self.session.user_id, self.session.expires_at.isoformat())
        self.ensure_ticker(restart=True)
        if self.reconciler.report["status"] in ("PENDING", "ERROR"):
            await self.reconciler.run()  # LIVE: the startup check needs a session
        self.spawn(self._refresh_quietly())

    def logout(self) -> None:
        self.sessions.clear()
        self.session = None
        self.gateway.set_access_token(None)
        self.ticker.stop()

    def ensure_ticker(self, restart: bool = False) -> None:
        if self.login_needed:
            return
        if restart or not self.ticker.running:
            self.ticker.start(self.settings.api_key, self.session.access_token)

    # ------------------------------------------------------------ instruments & constituents

    async def _refresh_quietly(self) -> None:
        with contextlib.suppress(KiteCallError):  # error is kept in instrument_refresh
            await self.refresh_instruments()
        await self.refresh_constituents()

    async def refresh_instruments(self, force: bool = False) -> dict[str, int]:
        async with self._refresh_lock:
            today = self.now().date()
            self.instrument_refresh.update(running=True, error=None)
            stored: dict[str, int] = {}
            try:
                for exchange in inst.EXCHANGES:
                    if not force and inst.fetched_on(self.db, exchange) == today:
                        continue
                    rows = await self.gateway.instruments(exchange)
                    stored[exchange] = inst.store_instruments(self.db, exchange, rows, today)
                    log.info("Stored %d %s instruments", stored[exchange], exchange)
            except KiteCallError as err:
                self.instrument_refresh["error"] = err.to_dict()
                raise
            finally:
                self.instrument_refresh["running"] = False
            if stored:
                self.update_subscriptions()
            return stored

    async def refresh_constituents(self, force: bool = False) -> dict[str, object]:
        """Download stale (or all, if force) constituent CSVs. Failures keep old data."""
        async with self._constituent_lock:
            self.constituent_refresh["running"] = True
            max_age = timedelta(days=self.index_config.refresh_days)
            result: dict[str, object] = {}
            try:
                for src in self.index_config.sources:
                    last = cons.last_fetched(self.db, src.kite_symbol)
                    if not force and last and self.now() - last < max_age:
                        continue
                    try:
                        text = await asyncio.to_thread(self.csv_fetcher, src.csv_url)
                        rows = cons.parse_constituents_csv(text)
                    except Exception as exc:  # noqa: BLE001 - recorded per index and shown in UI
                        msg = f"{type(exc).__name__}: {exc}"
                        log.warning("constituents for %s not refreshed: %s", src.kite_symbol, msg)
                        cons.record_error(self.db, src.kite_symbol, msg, self.now())
                        result[src.kite_symbol] = {"error": msg}
                        continue
                    cons.store(self.db, src.kite_symbol, rows, self.now())
                    self._save_raw(src, text)
                    result[src.kite_symbol] = len(rows)
            finally:
                self.constituent_refresh["running"] = False
            if result:
                self.update_subscriptions()
            return result

    def _save_raw(self, src: cons.IndexSource, text: str) -> None:
        """Keep the downloaded CSV so the source of each list can be audited."""
        try:
            self.constituents_dir.mkdir(parents=True, exist_ok=True)
            (self.constituents_dir / Path(src.csv_url).name).write_text(text, encoding="utf-8")
        except OSError as exc:
            log.warning("could not save %s: %s", src.csv_url, exc)

    # ------------------------------------------------------------ live prices

    def wanted_tokens(self) -> set[int]:
        return cons.subscribed_tokens(self.db, self.index_config) | wl.all_tokens(self.db)

    def is_fno(self, token: int) -> bool:
        r = self.db.execute("SELECT exchange FROM instruments WHERE instrument_token = ?", (token,)).fetchone()
        return bool(r and r[0] == "NFO")

    def update_subscriptions(self) -> None:
        tokens = self.wanted_tokens()
        full = {r[0] for r in self.db.execute("SELECT instrument_token FROM instruments WHERE exchange = 'NFO'")}
        self.ticker.set_tokens(tokens, full=tokens & full)  # F&O in full mode for open interest
        if not self.login_needed and self.prices.missing(tokens):
            self.spawn(self.seed_prices())

    async def seed_prices(self) -> None:
        """Fill prices the ticker has not sent yet (e.g. outside market hours) via REST quote."""
        missing = self.prices.missing(self.wanted_tokens())
        if not missing:
            return
        marks = ",".join("?" * len(missing))
        keys = [f"{r[0]}:{r[1]}" for r in self.db.execute(
            f"SELECT exchange, tradingsymbol FROM instruments WHERE instrument_token IN ({marks})",
            list(missing))]
        for i in range(0, len(keys), MAX_QUOTE_KEYS):
            with contextlib.suppress(KiteCallError):
                self.prices.update_from_quotes(await self.gateway.quote(keys[i:i + MAX_QUOTE_KEYS]))

    # ------------------------------------------------------------ periodic

    async def probe(self) -> None:
        """Keeps API status fresh and catches a token revoked elsewhere."""
        if self.login_needed:
            return
        with contextlib.suppress(KiteCallError):
            profile = await self.gateway.profile()
            self.user_name = profile.get("user_name")
        self.ensure_ticker()

    def status(self) -> dict[str, object]:
        login_needed = self.login_needed
        return {
            "mode": "DRY_RUN" if self.settings.dry_run else "LIVE",
            "login_needed": login_needed,
            "has_credentials": self.settings.has_credentials,
            "user_id": None if login_needed else self.session.user_id,
            "user_name": None if login_needed else self.user_name,
            "token_expires_at": None if login_needed else self.session.expires_at.isoformat(),
            "api": self.gateway.status.to_dict(),
            "websocket": self.ticker.status.to_dict(),
            "instruments": {
                "counts": inst.counts(self.db),
                "fetched_on": {e: (d.isoformat() if (d := inst.fetched_on(self.db, e)) else None)
                               for e in inst.EXCHANGES},
                **self.instrument_refresh,
            },
            "constituents": self.constituent_refresh,
            "reconcile": {k: self.reconciler.report[k] for k in ("status", "ran_at", "acknowledged")}
            | {"findings": len(self.reconciler.report["items"])},
            "protection": self.reconciler.protection,
            "system": {**self.system_info, "last_suspend": self.last_suspend},
            "history": cloudsync.status_dict(cloudsync.load_state(self.db), self.history_target, self.now()),
            "order_gateway": {**self.order_gateway.state, "host": self.settings.gateway.host,
                              "expected_ip": self.settings.gateway.expected_ip}
            if self.order_gateway else {"enabled": False},
            "trading": {
                "entry_block": self.entry_block(),
                "halt": self.squareoff.halt_info(),
                "squareoff_time": self.settings.auto_squareoff_time.strftime("%H:%M"),
                "running": self.squareoff.running_id,
                "auto_blocked": self.squareoff.auto_blocked(),
            },
        }


def create_app(
    settings: Settings,
    now: Callable[[], datetime] | None = None,
    kite_factory: Callable[..., Any] = KiteConnect,
    ticker_factory: Callable[[str, str], Any] = _default_factory,
    call_in_reactor: Callable[..., None] = _reactor_call,
    csv_fetcher: Callable[[str], str] = cons.fetch_csv,
    background_tasks: bool = True,
    system_info: dict[str, Any] | None = None,
    on_restart: Callable[[], None] | None = None,
    env_path: Path | None = None,
) -> FastAPI:
    env_path = env_path or PROJECT_ROOT / ".env"
    now = now or (lambda: datetime.now(settings.timezone))

    async def order_poll_loop(state: AppState) -> None:
        """Backup for dropped order updates."""
        while True:
            await asyncio.sleep(ORDER_POLL_INTERVAL_S)
            if state.broker.ready:  # LIVE without a Kite session: nothing to poll
                with contextlib.suppress(Exception):
                    await state.engine.poll()
            with contextlib.suppress(Exception):
                await state.reconciler.check_protection()

    async def squareoff_loop(state: AppState) -> None:
        """Runs the auto square-off at AUTO_SQUAREOFF_TIME (retried until it completes)."""
        while True:
            try:
                await state.squareoff.tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive; the run itself records failures
                log.exception("auto square-off check failed")
            await asyncio.sleep(SQUAREOFF_CHECK_S)

    async def maintenance_loop(state: AppState) -> None:
        """Backups, permissions and pruning: at startup, then once a day."""
        last = None
        while True:
            today = state.now().date()
            if today != last:
                try:
                    maintenance.daily(state.db, settings.db_path, PROJECT_ROOT, state.now())
                    last = today
                except Exception:  # noqa: BLE001 - housekeeping must never stop trading
                    log.exception("daily maintenance failed")
            await asyncio.sleep(600)

    async def history_loop(state: AppState) -> None:
        """Copy trade history (local backups + cloud folder) whenever it changes, and daily."""
        while True:
            with contextlib.suppress(Exception):
                await state.sync_history()
            await asyncio.sleep(60)

    async def suspend_loop(state: AppState) -> None:
        """Notice that the computer slept with the app open, and catch up at once on wake."""
        monitor = SuspendMonitor()
        while True:
            await asyncio.sleep(monitor.interval_s)
            frozen = monitor.tick()
            if frozen is None:
                continue
            state.record_suspend(*frozen)
            with contextlib.suppress(Exception):
                if state.broker.ready:
                    await state.engine.poll()
                await state.reconciler.check_protection()
                await state.squareoff.tick()

    async def charges_loop(state: AppState) -> None:
        while True:
            await asyncio.sleep(CHARGES_INTERVAL_S)
            with contextlib.suppress(Exception):
                await state.fetch_charges()

    async def probe_loop(state: AppState) -> None:
        await state.refresh_constituents()
        while True:
            await state.probe()
            if not state.login_needed:
                await state._refresh_quietly()
            await asyncio.sleep(PROBE_INTERVAL_S)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = AppState(settings, now, kite_factory, ticker_factory, call_in_reactor,
                         csv_fetcher, background_tasks)
        state.system_info = system_info or {}
        app.state.s = state
        log.info(
            "started v%s mode=%s protection=%s db=%s login_needed=%s",
            __version__, "DRY_RUN" if settings.dry_run else "LIVE",
            settings.protection_mode, settings.db_path, state.login_needed,
        )
        state.ensure_ticker()
        await state.reconciler.run()  # rebuild state from the broker before any new action
        tasks = [asyncio.create_task(probe_loop(state)), asyncio.create_task(state.prices.run()),
                 asyncio.create_task(order_poll_loop(state)),
                 asyncio.create_task(squareoff_loop(state)),
                 asyncio.create_task(charges_loop(state)),
                 asyncio.create_task(suspend_loop(state)),
                 asyncio.create_task(maintenance_loop(state)),
                 asyncio.create_task(history_loop(state)),
                 *([asyncio.create_task(state.order_gateway.run())] if state.order_gateway else []),
                 asyncio.create_task(state.candles.work(state.is_fno))] if background_tasks else []
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            state.ticker.stop()
            if state.order_gateway:
                state.order_gateway.stop()
            await state.engine.wait_idle()
            if background_tasks:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(state.sync_history(force=True), timeout=20)   # last copy on exit
            state.db.close()

    app = FastAPI(title="kite-scalp", version=__version__, lifespan=lifespan)
    hosts = security.allowed_hosts(settings.host)

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        problem = security.check(request.method, {k.lower(): v for k, v in request.headers.items()}, hosts)
        if problem:
            log.warning("refused %s %s: %s (origin=%s host=%s)", request.method, request.url.path, problem,
                        request.headers.get("origin"), request.headers.get("host"))
            return JSONResponse({"detail": f"Refused: {problem}"}, status_code=403)
        return await call_next(request)

    def st(request: Request) -> AppState:
        return request.app.state.s

    @app.exception_handler(KiteCallError)
    async def kite_error(request: Request, exc: KiteCallError) -> JSONResponse:
        return JSONResponse({"error": exc.to_dict()}, status_code=ERROR_STATUS.get(exc.kind, 502))

    @app.exception_handler(wl.WatchlistError)
    async def watchlist_error(request: Request, exc: wl.WatchlistError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(evs.EventError)
    async def event_error(request: Request, exc: evs.EventError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(jr.JournalError)
    async def journal_error(request: Request, exc: jr.JournalError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(scr.ScreenerError)
    async def screener_error(request: Request, exc: scr.ScreenerError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(settings_store.SettingsError)
    async def settings_error(request: Request, exc: settings_store.SettingsError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(EngineError)
    async def engine_error(request: Request, exc: EngineError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    # ------------------------------------------------------------ pages & status

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        return {
            "version": __version__,
            "schema_version": schema_version(st(request).db),
            **settings.public_dict(),
        }

    @app.get("/api/status")
    async def status(request: Request) -> dict[str, object]:
        return st(request).status()

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        """Pushes {"type": "prices", "data": {token: {ltp, close, change, ts}}}."""
        state: AppState = websocket.app.state.s
        problem = security.check("GET", {k.lower(): v for k, v in websocket.headers.items()}, hosts)
        if problem:
            log.warning("refused WebSocket: %s (origin=%s)", problem, websocket.headers.get("origin"))
            await websocket.close(code=1008)
            return
        await websocket.accept()
        await state.prices.add_client(websocket)
        try:
            while True:
                await websocket.receive_text()  # client sends nothing meaningful; keeps socket open
        except WebSocketDisconnect:
            pass
        finally:
            state.prices.remove_client(websocket)

    # ------------------------------------------------------------ login

    @app.get("/login")
    async def login(request: Request):
        if not settings.has_credentials:
            raise HTTPException(400, "API_KEY and API_SECRET must be set in .env")
        return RedirectResponse(st(request).gateway.login_url())

    @app.get("/login/callback")
    async def login_callback(
        request: Request, request_token: str | None = None, status: str | None = None
    ):
        if status != "success" or not request_token:
            return HTMLResponse(f"<p>Kite login did not succeed (status={status!r}). "
                                "<a href='/'>Back</a></p>", status_code=400)
        try:
            await st(request).complete_login(request_token)
        except KiteCallError as err:
            return HTMLResponse(f"<p>Login failed: {err.message}</p><p>{err.hint or ''}</p>"
                                "<p><a href='/'>Back</a></p>", status_code=400)
        return RedirectResponse("/", status_code=303)

    @app.post("/api/login")
    async def login_with_token(request: Request, body: LoginRequest) -> dict[str, object]:
        """Paste a request_token by hand if the redirect cannot reach this machine."""
        await st(request).complete_login(body.request_token)
        return st(request).status()

    @app.post("/api/logout")
    async def logout(request: Request) -> dict[str, object]:
        """Forget the stored token locally."""
        st(request).logout()
        return st(request).status()

    # ------------------------------------------------------------ read-only Kite

    @app.get("/api/profile")
    async def profile(request: Request) -> dict[str, Any]:
        return await st(request).gateway.profile()

    @app.get("/api/margins")
    async def margins(request: Request, segment: str | None = None) -> dict[str, Any]:
        if segment not in (None, "equity", "commodity"):
            raise HTTPException(400, "segment must be equity or commodity")
        return await st(request).gateway.margins(segment)

    @app.get("/api/ltp")
    async def ltp(request: Request, i: list[str] = Query(default=[])) -> dict[str, Any]:
        return await st(request).gateway.ltp(_keys(i, MAX_LTP_KEYS))

    @app.get("/api/quote")
    async def quote(request: Request, i: list[str] = Query(default=[])) -> dict[str, Any]:
        return await st(request).gateway.quote(_keys(i, MAX_QUOTE_KEYS))

    @app.get("/api/instruments/search")
    async def search_instruments(
        request: Request, q: str, exchange: str | None = None, limit: int = 20
    ) -> list[dict[str, object]]:
        if exchange and exchange not in inst.EXCHANGES:
            raise HTTPException(400, f"exchange must be one of {inst.EXCHANGES}")
        found = inst.search(st(request).db, q, exchange, min(max(limit, 1), 100))
        return [i.to_dict() for i in found]

    @app.post("/api/instruments/refresh")
    async def refresh_instruments(request: Request) -> dict[str, int]:
        return await st(request).refresh_instruments(force=True)

    # ------------------------------------------------------------ indices

    @app.get("/api/indices")
    async def indices(request: Request) -> list[dict[str, object]]:
        state = st(request)
        return cons.indices_view(state.db, state.index_config)

    @app.post("/api/indices/refresh")
    async def refresh_indices(request: Request) -> dict[str, object]:
        return await st(request).refresh_constituents(force=True)

    # ------------------------------------------------------------ watchlists

    @app.get("/api/watchlists")
    async def list_watchlists(request: Request) -> list[dict[str, object]]:
        return wl.list_all(st(request).db)

    @app.post("/api/watchlists", status_code=201)
    async def create_watchlist(request: Request, body: WatchlistBody) -> dict[str, object]:
        state = st(request)
        new_id = wl.create(state.db, body.name, state.now())
        return {"id": new_id}

    @app.patch("/api/watchlists/{watchlist_id}")
    async def rename_watchlist(request: Request, watchlist_id: int,
                               body: WatchlistBody) -> dict[str, object]:
        wl.rename(st(request).db, watchlist_id, body.name)
        return {"id": watchlist_id}

    @app.delete("/api/watchlists/{watchlist_id}", status_code=204)
    async def delete_watchlist(request: Request, watchlist_id: int) -> None:
        state = st(request)
        wl.delete(state.db, watchlist_id)
        state.update_subscriptions()

    @app.post("/api/watchlists/{watchlist_id}/items", status_code=201)
    async def add_item(request: Request, watchlist_id: int, body: ItemBody) -> dict[str, object]:
        state = st(request)
        item_id = wl.add_item(state.db, watchlist_id, body.exchange, body.tradingsymbol)
        state.update_subscriptions()
        return {"id": item_id}

    @app.delete("/api/watchlists/{watchlist_id}/items/{item_id}", status_code=204)
    async def remove_item(request: Request, watchlist_id: int, item_id: int) -> None:
        state = st(request)
        wl.remove_item(state.db, watchlist_id, item_id)
        state.update_subscriptions()

    # ------------------------------------------------------------ Event Page

    @app.get("/api/events")
    async def list_events(request: Request) -> list[dict[str, Any]]:
        return evs.list_all(st(request).db)

    @app.post("/api/events/preview")
    async def preview_event(request: Request) -> dict[str, Any]:
        """Validate an add-form body and return quantity, exposure and exit prices. Saves nothing."""
        f = evs.validate(st(request).db, await request.json())
        return {"tick_size": str(f["tick_size"]), "lot_size": f["lot_size"], **f["computed"]}

    @app.post("/api/events", status_code=201)
    async def create_event(request: Request) -> dict[str, Any]:
        state = st(request)
        new_id = evs.create(state.db, await request.json(), state.now())
        state.notify_trades()
        return evs.get(state.db, new_id)

    @app.patch("/api/events/{event_id}")
    async def modify_event(request: Request, event_id: int) -> dict[str, Any]:
        state = st(request)
        evs.modify(state.db, event_id, await request.json(), state.now())
        state.notify_trades()
        return evs.get(state.db, event_id)

    @app.delete("/api/events/{event_id}", status_code=204)
    async def remove_event(request: Request, event_id: int) -> None:
        state = st(request)
        evs.delete(state.db, event_id)
        state.notify_trades()

    @app.get("/api/events/{event_id}/margin")
    async def event_margin(request: Request, event_id: int) -> dict[str, object]:
        state = st(request)
        ev = evs.get(state.db, event_id)
        if ev.get("problem"):
            return {"required": None, "available": None, "sufficient": False, "problem": ev["problem"]}
        return await state.margin_check(ev)

    @app.post("/api/events/{event_id}/place", status_code=201)
    async def place_event(request: Request, event_id: int) -> dict[str, object]:
        """Buy (long rows) or Sell (short rows): places the MIS limit entry."""
        trade_id = await st(request).place_event(event_id)
        return {"trade_id": trade_id}

    # ------------------------------------------------------------ Position Page

    @app.get("/api/trades")
    async def trades(request: Request) -> list[dict[str, Any]]:
        state = st(request)
        return state.engine.trades_view(state.now().date().isoformat())

    @app.post("/api/trades/{trade_id}/cancel")
    async def cancel_trade(request: Request, trade_id: int) -> dict[str, object]:
        """Cancel the unfilled part of the entry (rule 10)."""
        await st(request).engine.cancel_entry(trade_id)
        return {"ok": True}

    @app.post("/api/kill")
    async def kill_switch(request: Request) -> dict[str, object]:
        """Cancel every open MIS order and exit every MIS position at market. Blocks entries until Resume."""
        state = st(request)
        try:
            run_id = await state.squareoff.run("KILL")
        except (SquareOffBusy, SquareOffUnavailable) as exc:
            raise HTTPException(409, str(exc)) from exc
        return state.squareoff.runs(1)[0] | {"id": run_id}

    @app.post("/api/resume")
    async def resume(request: Request) -> dict[str, object]:
        state = st(request)
        try:
            state.squareoff.resume()
        except SquareOffBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"entry_block": state.squareoff.entry_block()}

    @app.get("/api/squareoff/runs")
    async def squareoff_runs(request: Request, limit: int = 5) -> list[dict[str, Any]]:
        return st(request).squareoff.runs(min(max(limit, 1), 50))

    @app.get("/api/reconcile")
    async def reconcile_report(request: Request) -> dict[str, Any]:
        return st(request).reconciler.report

    @app.post("/api/reconcile")
    async def reconcile_again(request: Request) -> dict[str, Any]:
        return await st(request).reconciler.run()

    @app.post("/api/reconcile/ack")
    async def reconcile_ack(request: Request) -> dict[str, Any]:
        state = st(request)
        try:
            state.reconciler.acknowledge()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return state.reconciler.report

    @app.get("/api/protection")
    async def protection(request: Request) -> dict[str, Any]:
        return await st(request).reconciler.check_protection()

    # ------------------------------------------------------------ Journal

    def journal_filters(date_from: str | None, date_to: str | None, instrument: str | None, side: str | None,
                        exit_type: str | None, tag: str | None, mode: str) -> dict[str, Any]:
        if mode not in ("all", "dry", "live"):
            raise HTTPException(400, "mode must be all, dry or live")
        return {"date_from": date_from or None, "date_to": date_to or None, "instrument": instrument or None,
                "side": side or None, "exit_type": exit_type or None, "tag": tag or None,
                "dry_run": None if mode == "all" else mode == "dry"}

    @app.get("/api/journal")
    async def journal_list(request: Request, date_from: str | None = None, date_to: str | None = None,
                           instrument: str | None = None, side: str | None = None, exit_type: str | None = None,
                           tag: str | None = None, mode: str = "all") -> dict[str, Any]:
        state = st(request)
        rows = state.journal.query(**journal_filters(date_from, date_to, instrument, side, exit_type, tag, mode))
        return {"trades": rows, "stats": jr.stats(rows), "tags": state.journal.all_tags(),
                "exit_types": list(jr.EXIT_TYPES) + ["cancelled before fill", "rejected"]}

    @app.get("/api/journal.csv")
    async def journal_csv(request: Request, date_from: str | None = None, date_to: str | None = None,
                          instrument: str | None = None, side: str | None = None, exit_type: str | None = None,
                          tag: str | None = None, mode: str = "all") -> Response:
        state = st(request)
        rows = state.journal.query(**journal_filters(date_from, date_to, instrument, side, exit_type, tag, mode))
        name = f"kite-scalp-journal-{state.now():%Y%m%d-%H%M}.csv"
        return Response(jr.to_csv(rows), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/journal/{trade_id}")
    async def journal_detail(request: Request, trade_id: int) -> dict[str, Any]:
        state = st(request)
        return {**state.journal.summary(trade_id), "events": state.journal.events(trade_id)}

    @app.patch("/api/journal/{trade_id}")
    async def journal_annotate(request: Request, trade_id: int, body: AnnotateBody) -> dict[str, Any]:
        state = st(request)
        state.journal.annotate(trade_id, body.notes, body.tags)
        return state.journal.summary(trade_id)

    @app.post("/api/journal/charges")
    async def journal_charges(request: Request) -> dict[str, Any]:
        """Fetch Kite charges now for closed trades that lack them."""
        return {"updated": await st(request).fetch_charges()}

    # ------------------------------------------------------------ Screener (read-only; never orders)

    @app.get("/api/screener/meta")
    async def screener_meta(request: Request) -> dict[str, Any]:
        state = st(request)
        return {"fields": {k: {"label": v[0], "source": v[1]} for k, v in scr.FIELDS.items()},
                "intervals": list(scr.INTERVALS), "defaults": scr.DEFAULT_CONFIG,
                "watchlists": [{"id": w["id"], "name": w["name"]} for w in wl.list_all(state.db)],
                "indices": [{"kite_symbol": i.kite_symbol, "name": i.name} for i in state.index_config.sources]}

    @app.post("/api/screener/run")
    async def screener_run(request: Request) -> dict[str, Any]:
        state = st(request)
        cfg = scr.validate_config(await request.json())
        uni = scr.universe(state.db, cfg, state.index_config)
        result = scr.evaluate(cfg, uni, state.prices.prices, state.candles)
        return {**result, "config": cfg, "ran_at": state.now().isoformat(), "logged_in": not state.login_needed}

    @app.get("/api/screens")
    async def screens(request: Request) -> list[dict[str, Any]]:
        return scr.list_screens(st(request).db)

    @app.post("/api/screens", status_code=201)
    async def create_screen(request: Request) -> dict[str, Any]:
        state = st(request)
        body = await request.json()
        return {"id": scr.save_screen(state.db, body.get("name", ""), body.get("config") or {}, state.now())}

    @app.put("/api/screens/{screen_id}")
    async def update_screen(request: Request, screen_id: int) -> dict[str, Any]:
        state = st(request)
        body = await request.json()
        return {"id": scr.save_screen(state.db, body.get("name", ""), body.get("config") or {}, state.now(),
                                      screen_id)}

    @app.delete("/api/screens/{screen_id}", status_code=204)
    async def remove_screen(request: Request, screen_id: int) -> None:
        scr.delete_screen(st(request).db, screen_id)

    # ------------------------------------------------------------ Settings

    @app.get("/api/settings")
    async def get_settings(request: Request) -> dict[str, Any]:
        return {"values": settings_store.read(env_path), "restart_supported": on_restart is not None,
                "running": {"mode": "LIVE" if settings.live else "DRY_RUN",
                            "auto_squareoff_time": settings.auto_squareoff_time.strftime("%H:%M"),
                            "port": settings.port},
                "go_live_phrase": settings_store.GO_LIVE_PHRASE, "version": __version__}

    @app.put("/api/settings")
    async def put_settings(request: Request) -> dict[str, Any]:
        body = await request.json()
        result = settings_store.update(env_path, body.get("values") or {}, body.get("confirm"))
        if result["changed"]:
            st(request).engine.audit("SETTINGS", f"Settings changed: {', '.join(result['changed'])} "
                                     "(take effect after restart)")
        return {**result, "restart_needed": bool(result["changed"])}

    @app.post("/api/restart")
    async def restart(request: Request) -> dict[str, Any]:
        state = st(request)
        if on_restart is None:
            raise HTTPException(409, "Started without the launcher: stop the app (Ctrl+C) and start it again.")
        if state.squareoff.running_id is not None:
            raise HTTPException(409, "A square-off is running; restart when it has finished.")
        state.engine.audit("RESTART", "Restart requested from the Settings page")
        asyncio.get_running_loop().call_later(0.5, on_restart)
        return {"restarting": True}

    @app.post("/api/gateway/test")
    async def gateway_test(request: Request) -> dict[str, Any]:
        """Check now that order requests would leave from the registered static IP."""
        state = st(request)
        if state.order_gateway is None:
            raise HTTPException(409, "No order gateway is configured (Settings → Order gateway), "
                                     "or it was saved but the app hasn't restarted yet.")
        return await state.order_gateway.check()

    @app.post("/api/history/sync")
    async def history_sync(request: Request) -> dict[str, Any]:
        """Copy trade history now (local backup + cloud folder)."""
        return await st(request).sync_history(force=True)

    @app.get("/api/audit")
    async def audit(request: Request, limit: int = 100) -> list[dict[str, Any]]:
        rows = st(request).db.execute(
            "SELECT ts, kind, trade_id, order_id, message FROM audit_log ORDER BY id DESC LIMIT ?",
            (min(max(limit, 1), 500),))
        return [dict(r) for r in rows]

    @app.post("/api/sim/fill")
    async def sim_fill(request: Request, body: SimFillBody) -> dict[str, object]:
        """DRY_RUN testing aid: fill part or all of a simulated order."""
        state = st(request)
        if not state.broker.dry_run:
            raise HTTPException(403, "simulated fills exist only in DRY_RUN")
        book = {o["order_id"]: o for o in await state.broker.orders()}
        order = book.get(body.order_id)
        if order is None:
            raise HTTPException(404, "unknown order")
        try:
            price = Decimal(body.price) if body.price else Decimal(order["price"])
            state.broker.sim_fill(body.order_id, body.quantity, price)
        except (BrokerError, ArithmeticError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True}

    return app


def _keys(raw: list[str], limit: int) -> list[str]:
    keys = [k.strip().upper() for part in raw for k in part.split(",") if k.strip()]
    if not keys:
        raise HTTPException(400, "pass instruments as ?i=NSE:INFY&i=NSE:TCS")
    if len(keys) > limit:
        raise HTTPException(400, f"at most {limit} instruments per call")
    for k in keys:
        exchange, _, symbol = k.partition(":")
        if not exchange or not symbol:
            raise HTTPException(400, f"bad instrument key {k!r}; use EXCHANGE:SYMBOL")
    return keys
