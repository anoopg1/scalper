"""FastAPI app. Stage 2: Kite login and read-only calls. No order endpoints.

Endpoints are async so all DB/state access stays on the event-loop thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from kiteconnect import KiteConnect
from pydantic import BaseModel

from . import __version__
from . import instruments as inst
from .config import Settings
from .db import open_db, schema_version
from .kite_client import KiteGateway
from .kite_errors import ErrorKind, KiteCallError
from .session import SessionStore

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


class AppState:
    def __init__(self, settings: Settings, now: Callable[[], datetime],
                 kite_factory: Callable[..., Any], background_tasks: bool = True) -> None:
        self.settings = settings
        self.background_tasks = background_tasks
        self._tasks: set[asyncio.Task[None]] = set()
        self.now = now
        self.db = open_db(settings.db_path)
        self.sessions = SessionStore(self.db)
        self.gateway = KiteGateway(
            settings.api_key, settings.api_secret, now=now,
            kite_factory=kite_factory, on_token_invalid=self._token_invalid,
        )
        self.session = self.sessions.load_valid(now())
        self.gateway.set_access_token(self.session.access_token if self.session else None)
        self.user_name: str | None = None
        self.instrument_refresh: dict[str, object] = {"running": False, "error": None}
        self._refresh_lock = asyncio.Lock()

    def _token_invalid(self) -> None:
        log.warning("Kite rejected the access token; login needed")
        self.sessions.clear()
        self.session = None

    def check_expiry(self) -> None:
        if self.session and not self.session.valid_at(self.now()):
            log.info("Kite access token expired at %s", self.session.expires_at.isoformat())
            self.sessions.clear()
            self.session = None
            self.gateway.set_access_token(None)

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
        if self.background_tasks:
            task = asyncio.create_task(self._refresh_quietly())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _refresh_quietly(self) -> None:
        with contextlib.suppress(KiteCallError):  # error is kept in instrument_refresh
            await self.refresh_instruments()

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
            return stored

    async def probe(self) -> None:
        """Keeps API status fresh and catches a token revoked elsewhere."""
        if self.login_needed:
            return
        with contextlib.suppress(KiteCallError):
            profile = await self.gateway.profile()
            self.user_name = profile.get("user_name")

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
            "websocket": {"connected": None},  # Stage 3
            "instruments": {
                "counts": inst.counts(self.db),
                "fetched_on": {e: (d.isoformat() if (d := inst.fetched_on(self.db, e)) else None)
                               for e in inst.EXCHANGES},
                **self.instrument_refresh,
            },
        }


def create_app(
    settings: Settings,
    now: Callable[[], datetime] | None = None,
    kite_factory: Callable[..., Any] = KiteConnect,
    background_tasks: bool = True,
) -> FastAPI:
    now = now or (lambda: datetime.now(settings.timezone))

    async def probe_loop(state: AppState) -> None:
        while True:
            await state.probe()
            if not state.login_needed:
                await state._refresh_quietly()
            await asyncio.sleep(PROBE_INTERVAL_S)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = AppState(settings, now, kite_factory, background_tasks)
        app.state.s = state
        log.info(
            "started v%s mode=%s protection=%s db=%s login_needed=%s",
            __version__, "DRY_RUN" if settings.dry_run else "LIVE",
            settings.protection_mode, settings.db_path, state.login_needed,
        )
        task = asyncio.create_task(probe_loop(state)) if background_tasks else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            state.db.close()

    app = FastAPI(title="kite-scalp", version=__version__, lifespan=lifespan)

    def st(request: Request) -> AppState:
        return request.app.state.s

    @app.exception_handler(KiteCallError)
    async def kite_error(request: Request, exc: KiteCallError) -> JSONResponse:
        return JSONResponse({"error": exc.to_dict()}, status_code=ERROR_STATUS.get(exc.kind, 502))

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
        state = st(request)
        state.sessions.clear()
        state.session = None
        state.gateway.set_access_token(None)
        return state.status()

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
