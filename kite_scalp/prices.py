"""Latest prices per instrument token, pushed to browser WebSocket clients.

All methods run on the event-loop thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from typing import Any, Protocol

log = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 0.25


class Client(Protocol):
    async def send_json(self, data: Any) -> None: ...


def _pct(ltp: float, close: float | None) -> float | None:
    if not close:
        return None
    return (ltp - close) * 100 / close


class PriceHub:
    def __init__(self) -> None:
        self.prices: dict[int, dict[str, object]] = {}
        self._dirty: set[int] = set()
        self._clients: set[Client] = set()

    def _set(self, token: int, ltp: float, close: float | None, ts: Any, extra: dict[str, Any]) -> None:
        prev = self.prices.get(token, {})
        p = {
            "ltp": ltp,
            "close": close,
            "change": _pct(ltp, close),
            "ts": ts.isoformat() if hasattr(ts, "isoformat") else ts,
        }
        # Screener fields; kept from the previous update when a packet lacks them (e.g. ltp mode).
        for k in ("volume", "vwap", "open", "high", "low", "oi"):
            v = extra.get(k)
            p[k] = v if v is not None else prev.get(k)
        self.prices[token] = p
        self._dirty.add(token)

    def update_from_ticks(self, ticks: list[dict[str, Any]]) -> None:
        """KiteTicker ticks (ltp, quote or full mode)."""
        for t in ticks:
            token = t.get("instrument_token")
            ltp = t.get("last_price")
            if token is None or ltp is None:
                continue
            ohlc = t.get("ohlc") or {}
            close = ohlc.get("close")
            if close is None and token in self.prices:
                close = self.prices[token]["close"]  # ltp-mode ticks carry no close
            self._set(int(token), float(ltp), close, t.get("exchange_timestamp") or t.get("last_trade_time"),
                      {"volume": t.get("volume_traded"), "vwap": t.get("average_traded_price"),
                       "open": ohlc.get("open"), "high": ohlc.get("high"), "low": ohlc.get("low"),
                       "oi": t.get("oi")})

    def update_from_quotes(self, quotes: dict[str, dict[str, Any]]) -> None:
        """Response of Kite's REST quote endpoint, used to seed prices."""
        for q in quotes.values():
            token, ltp = q.get("instrument_token"), q.get("last_price")
            if token is None or ltp is None:
                continue
            ohlc = q.get("ohlc") or {}
            self._set(int(token), float(ltp), ohlc.get("close"), q.get("timestamp"),
                      {"volume": q.get("volume"), "vwap": q.get("average_price"), "open": ohlc.get("open"),
                       "high": ohlc.get("high"), "low": ohlc.get("low"), "oi": q.get("oi")})

    def missing(self, tokens: set[int]) -> set[int]:
        return tokens - self.prices.keys()

    # ------------------------------------------------------------ clients

    async def add_client(self, client: Client) -> None:
        self._clients.add(client)
        await client.send_json({"type": "prices", "data": self.prices})

    def remove_client(self, client: Client) -> None:
        self._clients.discard(client)

    async def broadcast(self, message: dict[str, Any]) -> None:
        for client in list(self._clients):
            try:
                await client.send_json(message)
            except Exception:  # noqa: BLE001 - a dead socket must not stop the others
                self._clients.discard(client)

    async def flush(self) -> None:
        if not self._dirty:
            return
        batch = {t: self.prices[t] for t in self._dirty}
        self._dirty.clear()
        await self.broadcast({"type": "prices", "data": batch})

    async def run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL_S)
            with contextlib.suppress(Exception):
                await self.flush()
