"""FastAPI app. Stage 3: login, read-only Kite calls, watchlists, indices, live prices.

No order endpoints yet.

Endpoints are async so all DB/state access stays on the event-loop thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from kiteconnect import KiteConnect
from pydantic import BaseModel

from . import __version__
from . import constituents as cons
from . import instruments as inst
from . import watchlists as wl
from .config import Settings
from .db import open_db, schema_version
from .kite_client import KiteGateway
from .kite_errors import ErrorKind, KiteCallError
from .prices import PriceHub
from .session import SessionStore
from .ticker import TickerService, _default_factory, _reactor_call

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

PROBE_INTERVAL_S = 30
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
        self.ticker = TickerService(self.prices.update_from_ticks, now,
                                    ticker_factory=ticker_factory, call_in_reactor=call_in_reactor)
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

    def update_subscriptions(self) -> None:
        tokens = self.wanted_tokens()
        self.ticker.set_tokens(tokens)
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
        }


def create_app(
    settings: Settings,
    now: Callable[[], datetime] | None = None,
    kite_factory: Callable[..., Any] = KiteConnect,
    ticker_factory: Callable[[str, str], Any] = _default_factory,
    call_in_reactor: Callable[..., None] = _reactor_call,
    csv_fetcher: Callable[[str], str] = cons.fetch_csv,
    background_tasks: bool = True,
) -> FastAPI:
    now = now or (lambda: datetime.now(settings.timezone))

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
        app.state.s = state
        log.info(
            "started v%s mode=%s protection=%s db=%s login_needed=%s",
            __version__, "DRY_RUN" if settings.dry_run else "LIVE",
            settings.protection_mode, settings.db_path, state.login_needed,
        )
        state.ensure_ticker()
        tasks = [asyncio.create_task(probe_loop(state)), asyncio.create_task(state.prices.run())] \
            if background_tasks else []
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            state.ticker.stop()
            state.db.close()

    app = FastAPI(title="kite-scalp", version=__version__, lifespan=lifespan)

    def st(request: Request) -> AppState:
        return request.app.state.s

    @app.exception_handler(KiteCallError)
    async def kite_error(request: Request, exc: KiteCallError) -> JSONResponse:
        return JSONResponse({"error": exc.to_dict()}, status_code=ERROR_STATUS.get(exc.kind, 502))

    @app.exception_handler(wl.WatchlistError)
    async def watchlist_error(request: Request, exc: wl.WatchlistError) -> JSONResponse:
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
