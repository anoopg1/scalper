"""Read-only async gateway to Kite Connect.

Exposes no place/modify/cancel methods. Order calls live in broker.LiveBroker,
which is only constructed when DRY_RUN=false; it gets the client through
client_for_orders().

The kiteconnect library is blocking, so each call runs in a worker thread.
Results come back to the event loop; callers do all state/DB work there.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from kiteconnect import KiteConnect

from .kite_errors import ErrorKind, KiteCallError, classify
from .throttle import RateLimiter

log = logging.getLogger(__name__)

# Kite limits: quote/ltp 1 req/s, historical 3 req/s, everything else 10 req/s. Stay just under.
QUOTE_LIMIT = (1, 1.05)
HISTORICAL_LIMIT = (3, 1.05)
GENERAL_LIMIT = (9, 1.0)


@dataclass
class ApiStatus:
    reachable: bool | None = None  # None until the first call
    last_ok: datetime | None = None
    last_error: KiteCallError | None = None
    last_error_at: datetime | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "reachable": self.reachable,
            "last_ok": self.last_ok.isoformat() if self.last_ok else None,
            "last_error": self.last_error.to_dict() if self.last_error else None,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
        }


class KiteGateway:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        now: Callable[[], datetime],
        kite_factory: Callable[..., Any] = KiteConnect,
        on_token_invalid: Callable[[], None] | None = None,
    ) -> None:
        self._api_secret = api_secret
        self._kite = kite_factory(api_key=api_key)
        self._now = now
        self._on_token_invalid = on_token_invalid
        self._quote_limiter = RateLimiter(*QUOTE_LIMIT)
        self._general_limiter = RateLimiter(*GENERAL_LIMIT)
        self._historical_limiter = RateLimiter(*HISTORICAL_LIMIT)
        self.status = ApiStatus()
        self.has_token = False

    # ------------------------------------------------------------ session

    def login_url(self) -> str:
        return self._kite.login_url()

    def set_access_token(self, token: str | None) -> None:
        if token:
            self._kite.set_access_token(token)
        self.has_token = bool(token)

    async def generate_session(self, request_token: str) -> dict[str, Any]:
        """Exchange a request token for an access token and start using it."""
        data = await self._call(
            self._general_limiter, self._kite.generate_session, request_token, self._api_secret,
            needs_token=False,
        )
        self.has_token = True  # generate_session sets the token on the client
        return data

    # ------------------------------------------------------------ read-only calls

    async def profile(self) -> dict[str, Any]:
        return await self._call(self._general_limiter, self._kite.profile)

    async def margins(self, segment: str | None = None) -> dict[str, Any]:
        return await self._call(self._general_limiter, self._kite.margins, segment)

    async def instruments(self, exchange: str) -> list[dict[str, Any]]:
        return await self._call(self._general_limiter, self._kite.instruments, exchange)

    async def ltp(self, keys: list[str]) -> dict[str, Any]:
        """keys like 'NSE:INFY' or instrument tokens as strings. Max 1000."""
        return await self._call(self._quote_limiter, self._kite.ltp, *keys)

    async def quote(self, keys: list[str]) -> dict[str, Any]:
        """Full quote. Max 500 keys."""
        return await self._call(self._quote_limiter, self._kite.quote, *keys)

    async def historical(self, instrument_token: int, from_dt: datetime, to_dt: datetime, interval: str,
                         oi: bool = False) -> list[dict[str, Any]]:
        """Candles (read-only). Shares one 3 req/s limiter across the process."""
        return await self._call(self._historical_limiter, self._kite.historical_data, instrument_token,
                                from_dt, to_dt, interval, False, oi)

    async def orders(self) -> list[dict[str, Any]]:
        """Today's order book for the whole account."""
        return await self._call(self._general_limiter, self._kite.orders)

    async def positions(self) -> dict[str, Any]:
        return await self._call(self._general_limiter, self._kite.positions)

    async def virtual_contract_note(self, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Charges for executed orders (Kite's calculator; places nothing)."""
        return await self._call(self._general_limiter, self._kite.get_virtual_contract_note, orders)

    def client_for_orders(self) -> Any:
        """The underlying KiteConnect client, for broker.LiveBroker only."""
        return self._kite

    async def order_margins(self, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Margin required for hypothetical orders. Calculation only; places nothing."""
        return await self._call(self._general_limiter, self._kite.order_margins, orders)

    # ------------------------------------------------------------ plumbing

    async def _call(self, limiter: RateLimiter, fn: Callable[..., Any], *args: Any,
                    needs_token: bool = True) -> Any:
        if needs_token and not self.has_token:
            raise KiteCallError(ErrorKind.TOKEN, "Not logged in to Kite")
        await limiter.acquire()
        try:
            result = await asyncio.to_thread(fn, *args)
        except Exception as exc:  # noqa: BLE001 - every failure is classified and re-raised
            err = classify(exc)
            self._record_error(err)
            if err.kind is ErrorKind.TOKEN:
                self.has_token = False
                if self._on_token_invalid:
                    self._on_token_invalid()
            raise err from exc
        self.status.reachable = True
        self.status.last_ok = self._now()
        return result

    def _record_error(self, err: KiteCallError) -> None:
        log.warning("Kite call failed: %s %s", err.kind.value, err.message)
        self.status.last_error = err
        self.status.last_error_at = self._now()
        # Any HTTP response (even an error) proves the API is reachable.
        self.status.reachable = err.kind is not ErrorKind.NETWORK
