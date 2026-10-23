"""KiteTicker (WebSocket) for live prices.

KiteTicker runs on Twisted. The reactor runs in one daemon thread for the life
of the process (it cannot be restarted once stopped), and each login gets a new
KiteTicker on that reactor. Twisted is not thread-safe, so:
  * every call into the ticker from the event loop goes through call_in_reactor;
  * every callback from the reactor hops to the event loop via
    loop.call_soon_threadsafe before touching any state.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)

MAX_TOKENS = 3000  # Kite's per-connection subscription limit


def _reactor_call(fn: Callable[..., Any], *args: Any) -> None:
    from twisted.internet import reactor

    if reactor.running:
        reactor.callFromThread(fn, *args)
    else:
        fn(*args)  # first connect: KiteTicker.connect starts the reactor thread


def _default_factory(api_key: str, access_token: str) -> Any:
    from kiteconnect import KiteTicker

    return KiteTicker(api_key, access_token)


@dataclass
class TickerStatus:
    connected: bool = False
    subscribed: int = 0
    last_tick_at: datetime | None = None
    last_error: str | None = None
    reconnect_attempts: int = 0
    gave_up: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "connected": self.connected,
            "subscribed": self.subscribed,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_error": self.last_error,
            "reconnect_attempts": self.reconnect_attempts,
            "gave_up": self.gave_up,
        }


class TickerService:
    def __init__(
        self,
        on_ticks: Callable[[list[dict[str, Any]]], None],
        now: Callable[[], datetime],
        ticker_factory: Callable[[str, str], Any] = _default_factory,
        call_in_reactor: Callable[..., None] = _reactor_call,
    ) -> None:
        self._on_ticks = on_ticks
        self._now = now
        self._factory = ticker_factory
        self._call = call_in_reactor
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kws: Any = None
        self._gen = 0  # callbacks from a replaced ticker are ignored
        # Replaced wholesale (never mutated) so the reactor thread reads a consistent set.
        self._desired: frozenset[int] = frozenset()
        self._full: frozenset[int] = frozenset()  # tokens streamed in full mode (adds OI): F&O
        self.status = TickerStatus()
        self.on_order_update: Callable[[dict[str, Any]], None] | None = None  # Stage 4

    # ------------------------------------------------------------ event-loop side

    @property
    def running(self) -> bool:
        return self._kws is not None

    def start(self, api_key: str, access_token: str) -> None:
        """Connect with a (new) access token, replacing any existing connection."""
        self.stop()
        self._loop = asyncio.get_running_loop()
        self._gen += 1
        gen = self._gen
        kws = self._factory(api_key, access_token)

        kws.on_connect = lambda ws, resp: self._reactor_on_connect(gen, ws)
        kws.on_ticks = lambda ws, ticks: self._hop(gen, self._handle_ticks, ticks)
        kws.on_close = lambda ws, code, reason: self._hop(gen, self._handle_down, f"closed {code} {reason}")
        kws.on_error = lambda ws, code, reason: self._hop(gen, self._handle_down, f"error {code} {reason}")
        kws.on_reconnect = lambda ws, n: self._hop(gen, self._handle_reconnect, n)
        kws.on_noreconnect = lambda ws: self._hop(gen, self._handle_gave_up)
        kws.on_order_update = lambda ws, data: self._hop(gen, self._handle_order_update, data)

        self._kws = kws
        self.status = TickerStatus(subscribed=len(self._desired))
        log.info("ticker connecting with %d tokens", len(self._desired))
        self._call(kws.connect, True)

    def stop(self) -> None:
        if self._kws is None:
            return
        kws, self._kws = self._kws, None
        self._gen += 1
        self._call(kws.close)
        self.status.connected = False
        log.info("ticker stopped")

    def set_tokens(self, tokens: set[int], full: set[int] | None = None) -> None:
        """Subscribe exactly `tokens`; those in `full` use full mode (OI), the rest quote mode."""
        tokens = set(tokens)
        if len(tokens) > MAX_TOKENS:
            log.error("%d tokens exceeds Kite's limit of %d; extra tokens dropped", len(tokens), MAX_TOKENS)
            tokens = set(sorted(tokens)[:MAX_TOKENS])
        full_set = frozenset((full or set()) & tokens)
        add = sorted(tokens - self._desired)
        remove = sorted(self._desired - tokens)
        remode = sorted((full_set ^ self._full) & (tokens & self._desired))
        self._desired = frozenset(tokens)
        self._full = full_set
        self.status.subscribed = len(tokens)
        if self._kws is not None and self.status.connected and (add or remove or remode):
            self._call(self._reactor_apply, self._kws, add, remove, remode, full_set)

    # ------------------------------------------------------------ reactor side

    @staticmethod
    def _set_modes(ws: Any, tokens: list[int], full: frozenset[int]) -> None:
        quote = [t for t in tokens if t not in full]
        fulls = [t for t in tokens if t in full]
        if quote:
            ws.set_mode(ws.MODE_QUOTE, quote)
        if fulls:
            ws.set_mode(ws.MODE_FULL, fulls)

    def _reactor_on_connect(self, gen: int, ws: Any) -> None:
        tokens = sorted(self._desired)
        if tokens:
            ws.subscribe(tokens)
            self._set_modes(ws, tokens, self._full)
        self._hop(gen, self._handle_up)

    @classmethod
    def _reactor_apply(cls, kws: Any, add: list[int], remove: list[int], remode: list[int],
                       full: frozenset[int]) -> None:
        if not kws.is_connected():
            return  # on_connect will subscribe the full desired set
        if remove:
            kws.unsubscribe(remove)
        if add:
            kws.subscribe(add)
        if add or remode:
            cls._set_modes(kws, sorted(set(add) | set(remode)), full)

    def _hop(self, gen: int, fn: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._guarded, gen, fn, args)

    # ------------------------------------------------------------ back on the event loop

    def _guarded(self, gen: int, fn: Callable[..., None], args: tuple[Any, ...]) -> None:
        if gen == self._gen:
            fn(*args)

    def _handle_up(self) -> None:
        log.info("ticker connected")
        self.status.connected = True
        self.status.last_error = None
        self.status.reconnect_attempts = 0
        self.status.gave_up = False

    def _handle_down(self, reason: str) -> None:
        log.warning("ticker %s", reason)
        self.status.connected = False
        self.status.last_error = reason

    def _handle_reconnect(self, attempts: int) -> None:
        self.status.reconnect_attempts = attempts

    def _handle_gave_up(self) -> None:
        log.error("ticker gave up reconnecting")
        self.status.connected = False
        self.status.gave_up = True

    def _handle_ticks(self, ticks: list[dict[str, Any]]) -> None:
        self.status.last_tick_at = self._now()
        self._on_ticks(ticks)

    def _handle_order_update(self, data: dict[str, Any]) -> None:
        if self.on_order_update:
            self.on_order_update(data)
