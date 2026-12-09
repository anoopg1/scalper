"""Order placement: DryRunBroker (simulated, the default) and LiveBroker (Kite).

Every order is product MIS, variety regular (rule 1). Order requests from this
process share one throttle that stays under Kite's 10 requests/second.

LiveBroker is constructed only when DRY_RUN=false is set in .env. Tests never
call Kite's order endpoints (tests/conftest.py blocks them).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from .kite_errors import HINTS, ErrorKind, KiteCallError, classify
from .throttle import RateLimiter

log = logging.getLogger(__name__)

PRODUCT = "MIS"
VARIETY = "regular"
ORDER_LIMIT = (9, 1.0)  # Kite allows 10 order requests per second per account

TERMINAL = frozenset({"COMPLETE", "CANCELLED", "REJECTED"})
ORDER_TYPES = frozenset({"LIMIT", "SL", "MARKET"})
# Market orders always carry market protection. -1 = automatic, per exchange guidelines
# (approved 2026-10-22). Market orders are used only by kill switch and auto square-off.
MARKET_PROTECTION = -1


HINTS_GATEWAY = HINTS[ErrorKind.GATEWAY]


class BrokerError(Exception):
    def __init__(self, message: str, kind: ErrorKind | None = None, hint: str | None = None) -> None:
        super().__init__(f"{message} — {hint}" if hint else message)
        self.kind = kind
        self.hint = hint


def is_terminal(status: str | None) -> bool:
    return status in TERMINAL


class DryRunBroker:
    """Simulates Kite's order book. Never calls any Kite endpoint.

    Fills come from live prices (on_ticks) or explicitly from sim_fill, and are
    reported through on_update in the same shape as Kite order updates.
    """

    dry_run = True
    ready = True  # the simulator needs no Kite session

    def __init__(self, conn: sqlite3.Connection, now: Callable[[], datetime],
                 limiter: RateLimiter | None = None) -> None:
        self.conn = conn
        self.now = now
        self.limiter = limiter or RateLimiter(*ORDER_LIMIT)
        self.on_update: Callable[[dict[str, Any]], None] | None = None
        self._orders: dict[str, dict[str, Any]] = {}
        self._ltp: dict[int, Decimal] = {}
        for row in conn.execute("SELECT data FROM sim_orders"):
            o = json.loads(row["data"])
            self._orders[o["order_id"]] = o
        self._seq = len(self._orders)

    # ------------------------------------------------------------ order API

    async def place_order(self, *, exchange: str, tradingsymbol: str, instrument_token: int,
                          transaction_type: str, quantity: int, order_type: str,
                          price: Decimal | None = None, trigger_price: Decimal | None = None,
                          tag: str | None = None, market_protection: int | None = None) -> str:
        await self.limiter.acquire()
        if transaction_type not in ("BUY", "SELL"):
            raise BrokerError(f"bad transaction_type {transaction_type!r}")
        if order_type not in ORDER_TYPES:
            raise BrokerError(f"order_type {order_type!r} not supported")
        if quantity <= 0:
            raise BrokerError("quantity must be > 0")
        if order_type == "MARKET":
            if market_protection is None:
                raise BrokerError("market orders must carry market_protection")
        elif price is None or (order_type == "SL" and trigger_price is None):
            raise BrokerError("LIMIT needs price; SL needs price and trigger_price")
        self._seq += 1
        order_id = f"SIM{self.now():%y%m%d}{self._seq:05d}"
        order = {
            "order_id": order_id, "exchange": exchange, "tradingsymbol": tradingsymbol,
            "instrument_token": instrument_token, "transaction_type": transaction_type,
            "order_type": order_type, "product": PRODUCT, "variety": VARIETY,
            "quantity": quantity, "filled_quantity": 0, "pending_quantity": quantity,
            "price": str(price) if price is not None else "0",
            "trigger_price": str(trigger_price) if trigger_price is not None else None,
            "market_protection": market_protection,
            "average_price": "0", "status": "TRIGGER PENDING" if order_type == "SL" else "OPEN",
            "status_message": None, "tag": tag, "order_timestamp": self.now().isoformat(),
            "triggered": False,
        }
        log.info("DRY_RUN place_order %s", {k: order[k] for k in (
            "order_id", "exchange", "tradingsymbol", "transaction_type", "order_type", "quantity",
            "price", "trigger_price", "market_protection", "product", "tag")})
        self._orders[order_id] = order
        self._save(order)
        self._emit(order)
        if order_type == "MARKET":
            last = self._last_price(instrument_token, exchange, tradingsymbol)
            if last is not None:
                self.sim_fill(order_id, quantity, last)
            else:
                log.warning("DRY_RUN market order %s left open: no price known for %s", order_id, tradingsymbol)
        elif instrument_token in self._ltp:
            self._match(order, self._ltp[instrument_token], at_place=True)
        return order_id

    async def modify_order(self, order_id: str, *, quantity: int) -> None:
        """Quantity-only modification, used by the program to resize protective legs."""
        await self.limiter.acquire()
        order = self._get(order_id)
        if is_terminal(order["status"]):
            raise BrokerError(f"order {order_id} is {order['status']}; cannot modify")
        if quantity <= order["filled_quantity"]:
            raise BrokerError(f"new quantity {quantity} must exceed filled {order['filled_quantity']}")
        log.info("DRY_RUN modify_order %s quantity %s -> %s", order_id, order["quantity"], quantity)
        order["quantity"] = quantity
        order["pending_quantity"] = quantity - order["filled_quantity"]
        self._save(order)
        self._emit(order)

    async def cancel_order(self, order_id: str) -> None:
        await self.limiter.acquire()
        order = self._get(order_id)
        if is_terminal(order["status"]):
            raise BrokerError(f"order {order_id} is {order['status']}; cannot cancel")
        log.info("DRY_RUN cancel_order %s", order_id)
        order["status"] = "CANCELLED"
        order["pending_quantity"] = 0
        self._save(order)
        self._emit(order)

    async def orders(self) -> list[dict[str, Any]]:
        return [dict(o) for o in self._orders.values()]

    async def positions(self) -> list[dict[str, Any]]:
        """Net MIS quantity per instrument, like Kite's positions()['net']."""
        net: dict[tuple[str, str], dict[str, Any]] = {}
        for o in self._orders.values():
            if not o["filled_quantity"]:
                continue
            key = (o["exchange"], o["tradingsymbol"])
            p = net.setdefault(key, {"exchange": key[0], "tradingsymbol": key[1], "product": PRODUCT,
                                     "instrument_token": o["instrument_token"], "quantity": 0})
            sign = 1 if o["transaction_type"] == "BUY" else -1
            p["quantity"] += sign * o["filled_quantity"]
        return list(net.values())

    # ------------------------------------------------------------ simulation

    def sim_fill(self, order_id: str, quantity: int, price: Decimal) -> None:
        """Fill part or all of an order (DRY_RUN testing aid)."""
        order = self._get(order_id)
        if is_terminal(order["status"]):
            raise BrokerError(f"order {order_id} is {order['status']}")
        pending = order["quantity"] - order["filled_quantity"]
        if not 0 < quantity <= pending:
            raise BrokerError(f"fill quantity must be 1..{pending}")
        filled = order["filled_quantity"]
        avg = Decimal(order["average_price"])
        new_filled = filled + quantity
        order["average_price"] = str(((avg * filled) + (price * quantity)) / new_filled)
        order["filled_quantity"] = new_filled
        order["pending_quantity"] = order["quantity"] - new_filled
        order["status"] = "COMPLETE" if new_filled == order["quantity"] else "OPEN"
        order["triggered"] = True
        log.info("DRY_RUN fill %s %d @ %s (%d/%d)", order_id, quantity, price, new_filled, order["quantity"])
        self._save(order)
        self._emit(order)

    def on_ticks(self, ticks: list[dict[str, Any]]) -> None:
        """Match resting simulated orders against live prices."""
        for t in ticks:
            token, ltp = t.get("instrument_token"), t.get("last_price")
            if token is None or ltp is None:
                continue
            price = Decimal(str(ltp))
            self._ltp[int(token)] = price
            for order in list(self._orders.values()):
                if order["instrument_token"] == token and not is_terminal(order["status"]):
                    self._match(order, price, at_place=False)

    def _last_price(self, token: int, exchange: str, tradingsymbol: str) -> Decimal | None:
        """Last tick, else the most recent simulated fill price for the instrument."""
        if token in self._ltp:
            return self._ltp[token]
        fills = [o for o in self._orders.values() if o["filled_quantity"]
                 and (o["exchange"], o["tradingsymbol"]) == (exchange, tradingsymbol)]
        return Decimal(fills[-1]["average_price"]) if fills else None

    def _match(self, order: dict[str, Any], ltp: Decimal, at_place: bool) -> None:
        if order["order_type"] == "MARKET":
            self.sim_fill(order["order_id"], order["quantity"] - order["filled_quantity"], ltp)
            return
        buy = order["transaction_type"] == "BUY"
        limit = Decimal(order["price"])
        if order["order_type"] == "SL" and not order["triggered"]:
            trigger = Decimal(order["trigger_price"])
            if (buy and ltp >= trigger) or (not buy and ltp <= trigger):
                order["triggered"] = True
                order["status"] = "OPEN"
                self._save(order)
                self._emit(order)
            else:
                return
        marketable = (buy and ltp <= limit) or (not buy and ltp >= limit)
        if not marketable:
            return
        # A resting limit fills at its price; an order that is marketable on arrival
        # (or a stop-limit just triggered) fills at the current price.
        fill_at = ltp if at_place or order["order_type"] == "SL" else limit
        self.sim_fill(order["order_id"], order["quantity"] - order["filled_quantity"], fill_at)

    # ------------------------------------------------------------ helpers

    def _get(self, order_id: str) -> dict[str, Any]:
        try:
            return self._orders[order_id]
        except KeyError:
            raise BrokerError(f"unknown order {order_id}") from None

    def _save(self, order: dict[str, Any]) -> None:
        self.conn.execute("INSERT OR REPLACE INTO sim_orders(order_id, data) VALUES (?, ?)",
                          (order["order_id"], json.dumps(order)))

    def _emit(self, order: dict[str, Any]) -> None:
        """Deliver an order update asynchronously, as Kite's WebSocket would."""
        if self.on_update is None:
            return
        update = {k: v for k, v in order.items() if k != "triggered"}
        try:
            asyncio.get_running_loop().call_soon(self.on_update, update)
        except RuntimeError:
            self.on_update(update)


class LiveBroker:
    """Real orders through Kite Connect. Same interface as DryRunBroker.

    Order updates arrive from KiteTicker (deliver_update) and from the engine's
    polling of orders(). Kite reports every order in the account; the engine
    ignores the ones it does not know.
    """

    dry_run = False

    @property
    def ready(self) -> bool:
        """Kite can only be reached with a valid session (it expires at 06:00 IST daily)."""
        return bool(self.gateway.has_token)

    def __init__(self, gateway: Any, now: Callable[[], datetime],
                 limiter: RateLimiter | None = None, order_client: Any = None,
                 order_gateway: Any = None) -> None:
        self.gateway = gateway
        # Order requests may use their own client routed through the static-IP gateway.
        self.kite = order_client or gateway.client_for_orders()
        self.order_gateway = order_gateway
        self.now = now
        self.limiter = limiter or RateLimiter(*ORDER_LIMIT)
        self.on_update: Callable[[dict[str, Any]], None] | None = None
        self._known: dict[str, dict[str, Any]] = {}  # order_id -> variety/order_type/price/trigger

    # ------------------------------------------------------------ order API

    async def place_order(self, *, exchange: str, tradingsymbol: str, instrument_token: int | None,
                          transaction_type: str, quantity: int, order_type: str,
                          price: Decimal | None = None, trigger_price: Decimal | None = None,
                          tag: str | None = None, market_protection: int | None = None) -> str:
        if order_type not in ORDER_TYPES:
            raise BrokerError(f"order_type {order_type!r} not supported")
        if order_type == "MARKET" and market_protection is None:
            raise BrokerError("market orders must carry market_protection")
        if order_type in ("LIMIT", "SL") and price is None or order_type == "SL" and trigger_price is None:
            raise BrokerError("LIMIT needs price; SL needs price and trigger_price")
        if quantity <= 0:
            raise BrokerError("quantity must be > 0")
        params: dict[str, Any] = {
            "variety": VARIETY, "exchange": exchange, "tradingsymbol": tradingsymbol,
            "transaction_type": transaction_type, "quantity": int(quantity), "product": PRODUCT,
            "order_type": order_type, "validity": "DAY", "tag": tag,
        }
        if order_type in ("LIMIT", "SL"):
            params["price"] = float(price)
        if order_type == "SL":
            params["trigger_price"] = float(trigger_price)
        if order_type == "MARKET":
            params["market_protection"] = market_protection
        log.info("LIVE place_order %s", params)
        order_id = str(await self._call(self.kite.place_order, **params))
        self._known[order_id] = {"variety": VARIETY, "order_type": order_type,
                                 "price": params.get("price"), "trigger_price": params.get("trigger_price")}
        log.info("LIVE order accepted %s", order_id)
        return order_id

    async def modify_order(self, order_id: str, *, quantity: int) -> None:
        """Quantity-only resize of a protective leg; type and prices are re-sent unchanged."""
        info = self._known.get(order_id) or await self._lookup(order_id)
        params: dict[str, Any] = {"variety": info["variety"], "order_id": order_id, "quantity": int(quantity),
                                  "order_type": info["order_type"]}
        if info.get("price"):
            params["price"] = info["price"]
        if info.get("trigger_price"):
            params["trigger_price"] = info["trigger_price"]
        log.info("LIVE modify_order %s", params)
        await self._call(self.kite.modify_order, **params)

    async def cancel_order(self, order_id: str) -> None:
        info = self._known.get(order_id) or await self._lookup(order_id)
        log.info("LIVE cancel_order %s (variety %s)", order_id, info["variety"])
        await self._call(self.kite.cancel_order, variety=info["variety"], order_id=order_id)

    async def orders(self) -> list[dict[str, Any]]:
        book = await self._read(self.gateway.orders)
        for o in book:
            self._known.setdefault(str(o["order_id"]), {
                "variety": o.get("variety") or VARIETY, "order_type": o.get("order_type"),
                "price": o.get("price"), "trigger_price": o.get("trigger_price")})
        return book

    async def positions(self) -> list[dict[str, Any]]:
        data = await self._read(self.gateway.positions)
        return [{"exchange": p["exchange"], "tradingsymbol": p["tradingsymbol"],
                 "instrument_token": p.get("instrument_token"), "product": p.get("product"),
                 "quantity": int(p.get("quantity") or 0)} for p in data.get("net", [])]

    # ------------------------------------------------------------ updates

    def deliver_update(self, data: dict[str, Any]) -> None:
        """KiteTicker order update (already on the event loop)."""
        if self.on_update and data.get("order_id"):
            self.on_update(data)

    def on_ticks(self, ticks: list[dict[str, Any]]) -> None:
        """Live orders are matched by the exchange, not here."""

    # ------------------------------------------------------------ helpers

    async def _lookup(self, order_id: str) -> dict[str, Any]:
        await self.orders()
        info = self._known.get(order_id)
        if info is None:
            raise BrokerError(f"order {order_id} not found in the Kite order book")
        return info

    async def _read(self, fn: Callable[[], Any]) -> Any:
        try:
            return await fn()
        except KiteCallError as err:
            raise BrokerError(err.message, err.kind, err.hint) from err

    async def _call(self, fn: Callable[..., Any], **params: Any) -> Any:
        if not self.gateway.has_token:
            raise BrokerError("Not logged in to Kite", ErrorKind.TOKEN, "Log in again.")
        if self.order_gateway is not None:
            try:
                self.order_gateway.require()   # never send an order from an unconfirmed IP
            except Exception as exc:
                log.error("LIVE order not sent: %s", exc)
                raise BrokerError(str(exc), ErrorKind.GATEWAY, HINTS_GATEWAY) from exc
        if self.kite is not self.gateway.client_for_orders():
            self.kite.set_access_token(self.gateway.client_for_orders().access_token)
        await self.limiter.acquire()
        try:
            return await asyncio.to_thread(fn, **params)
        except Exception as exc:  # noqa: BLE001 - classified and re-raised for the engine/UI
            err = classify(exc)
            self.gateway._record_error(err)  # surfaces e.g. the static-IP banner in the status bar
            log.error("LIVE %s failed: %s %s", getattr(fn, "__name__", fn), err.kind.value, err.message)
            raise BrokerError(err.message, err.kind, err.hint) from exc
