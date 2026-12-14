"""Trade state machine and protection logic (PROTECTION_MODE = "program").

One trade = one Buy/Sell click: an ENTRY limit order plus protective TARGET
(limit) and STOPLOSS (stop-limit) legs placed by the program once the entry
fills. Behaviour, including decisions approved on 2026-10-22:

* Legs are placed when the entry first fills, sized to the open quantity.
  Their prices come from the entry's average fill price at that moment and
  never change afterwards.
* More entry fills -> each live leg's QUANTITY is modified in place.
* A leg fills -> first re-read the broker's order book and positions. If the
  trade is over-closed or the broker's net position disagrees with ours,
  flag it and place nothing. Otherwise: fully exited -> cancel the other leg;
  partly exited -> shrink the other leg to the open quantity.
* Cancelling an entry cancels only its unfilled remainder; legs protecting
  the filled part stay.
* A leg that is rejected, or cancelled by someone other than this program,
  is never re-placed automatically; the trade is flagged UNPROTECTED.
* While halted (kill switch / auto square-off) the engine places and modifies
  nothing on its own and refuses new entries.
* A network error on place_order does not prove the order was refused: Kite may
  have accepted it before the connection failed. The engine then looks the order
  up by its tag and adopts it if found, so a "failed" request never leaves a real,
  untracked order behind (which would get no stop-loss).

Order updates arrive from the broker (WebSocket or simulator) and from a
polling backup. Handling is idempotent: filled quantity never goes down and
terminal statuses are final. Each trade is processed under its own lock.
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from .broker import BrokerError, is_terminal
from .kite_errors import ErrorKind
from .journal import Journal, plain
from .pricing import Side, exit_prices

log = logging.getLogger(__name__)

ENTRY, TARGET, STOPLOSS, EXIT = "ENTRY", "TARGET", "STOPLOSS", "EXIT"
LEG_ROLES = (TARGET, STOPLOSS)
# One outside order that closed several trades is stored once per trade as "<order_id>/<trade_id>".
SPLIT_SEP = "/"
TAG_LETTER = {ENTRY: "E", TARGET: "T", STOPLOSS: "S", EXIT: "X"}

# Flags that stop the program from placing or changing any order for a trade.
BLOCKING_FLAGS = frozenset({"OVER_CLOSED", "MISMATCH"})
_TAG = re.compile(r"^ks(\d+)([ETS])$")
_ROLE_BY_LETTER = {"E": "ENTRY", "T": "TARGET", "S": "STOPLOSS"}
MAX_UNMATCHED = 500


class EngineError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Quantities:
    entry_filled: int
    entry_avg: Decimal
    exited: int
    realized: Decimal

    @property
    def open(self) -> int:
        return self.entry_filled - self.exited


def _dec(v: Any) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal(0)


class TradeEngine:
    def __init__(self, conn: sqlite3.Connection, broker: Any, now: Callable[[], datetime],
                 notify: Callable[[], None] = lambda: None, journal: Journal | None = None) -> None:
        self.conn = conn
        self.journal = journal or Journal(conn, now)
        self.broker = broker
        self.now = now
        self.notify = notify
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._unmatched: dict[str, dict[str, Any]] = {}  # updates that beat place_order's reply
        self._tasks: set[asyncio.Task[None]] = set()
        self.halted: str | None = None  # reason, while kill switch / square-off is in force
        self.recover_wait_s = 1.5  # give Kite a moment before looking for a timed-out order
        broker.on_update = self.on_order_update

    # ================================================================ commands

    async def place_entry(self, ev: dict[str, Any]) -> int:
        """Place the limit entry for a validated Event row. Returns the trade id."""
        if self.halted:
            raise EngineError(f"New entries are blocked: {self.halted}", 409)
        now = self.now().isoformat()
        cur = self.conn.execute(
            "INSERT INTO trades(instrument_token, exchange, tradingsymbol, side, limit_price, quantity,"
            " target_pct, sl_pct, tick_size, lot_size, status, dry_run, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)",
            (ev["instrument_token"], ev["exchange"], ev["tradingsymbol"], ev["side"],
             str(ev["limit_price"]), ev["quantity"], str(ev["target_pct"]), str(ev["sl_pct"]),
             str(ev["tick_size"]), ev["lot_size"], int(self.broker.dry_run), now, now),
        )
        trade_id = int(cur.lastrowid)
        self.journal.open_record(trade_id, ev["exchange"], ev["tradingsymbol"], ev["side"], self.broker.dry_run)
        async with self._locks[trade_id]:
            side = Side(ev["side"])
            recovered = None
            try:
                order_id = await self.broker.place_order(
                    exchange=ev["exchange"], tradingsymbol=ev["tradingsymbol"],
                    instrument_token=ev["instrument_token"],
                    transaction_type="BUY" if side is Side.LONG else "SELL",
                    quantity=ev["quantity"], order_type="LIMIT", price=Decimal(str(ev["limit_price"])),
                    tag=self._tag(trade_id, ENTRY),
                )
            except BrokerError as exc:
                recovered = await self._recover_after_error(exc, self._tag(trade_id, ENTRY))
                if recovered is None:
                    self._fail_entry(trade_id, exc)
                    raise EngineError(f"Entry not placed: {exc}", 502) from exc
                order_id = str(recovered["order_id"])
                self.audit("ENTRY_RECOVERED", f"Entry request failed ({exc}) but Kite had accepted it as "
                           f"{order_id}; tracking it", trade_id, order_id, level=logging.WARNING)
            self._insert_order(order_id, trade_id, ENTRY, "BUY" if side is Side.LONG else "SELL",
                               "LIMIT", ev["quantity"], Decimal(str(ev["limit_price"])), None, ev)
            self.journal.record(trade_id, "PLACED", order_id=order_id, side=side.value, quantity=ev["quantity"],
                                limit_price=str(ev["limit_price"]), target_pct=str(ev["target_pct"]),
                                sl_pct=str(ev["sl_pct"]))
            self.audit("ENTRY_PLACED", f"{side.value} {ev['quantity']} {ev['tradingsymbol']} limit "
                       f"{ev['limit_price']}", trade_id, order_id)
        self._replay_unmatched(order_id)
        if recovered is not None:
            self.on_order_update(recovered)  # apply its current status/fills
        self.notify()
        return trade_id

    def _fail_entry(self, trade_id: int, exc: BrokerError) -> None:
        self._set_trade(trade_id, status="REJECTED")
        self.journal.record(trade_id, "ENTRY_REJECTED", order_id=None, message=str(exc))
        self.journal.record(trade_id, "STATUS", status="REJECTED")
        self.audit("ENTRY_FAILED", f"Entry not placed: {exc}", trade_id)
        self.notify()

    async def _recover_after_error(self, exc: BrokerError, tag: str) -> dict[str, Any] | None:
        """After a network error, find an order Kite accepted anyway (by tag). None if there is none."""
        if exc.kind is not ErrorKind.NETWORK:
            return None  # Kite answered with a definite refusal
        await asyncio.sleep(self.recover_wait_s)
        try:
            book = await self.broker.orders()
        except BrokerError as err:
            self.audit("RECOVER_FAILED", f"Order request for {tag} timed out and the order book could not be "
                       f"read ({err}). Check Kite for an order tagged {tag}.", level=logging.ERROR)
            return None
        known = {r[0] for r in self.conn.execute("SELECT order_id FROM orders")}
        found = [o for o in book if o.get("tag") == tag and str(o["order_id"]) not in known]
        return found[-1] if found else None

    def untracked_tagged(self, book: list[dict[str, Any]]) -> list[tuple[int, str, dict[str, Any]]]:
        """Orders carrying this app's entry/leg tags (ks<trade><E|T|S>) that it does not track."""
        known = {r[0] for r in self.conn.execute("SELECT order_id FROM orders")}
        out = []
        for o in book:
            m = _TAG.match(str(o.get("tag") or ""))
            if m and str(o["order_id"]) not in known and self._trade(int(m.group(1))) is not None:
                out.append((int(m.group(1)), _ROLE_BY_LETTER[m.group(2)], o))
        return out

    async def adopt_order(self, trade_id: int, role: str, order: dict[str, Any]) -> None:
        """Start tracking an order this app placed but lost track of (e.g. a timed-out request)."""
        async with self._locks[trade_id]:
            if self._order(str(order["order_id"])) is not None:
                return
            t = self._trade(trade_id)
            price = _dec(order.get("price")) or None
            trigger = _dec(order.get("trigger_price")) or None
            self._insert_order(str(order["order_id"]), trade_id, role, order["transaction_type"],
                               order.get("order_type") or "LIMIT", int(order["quantity"]), price, trigger, t)
            self.journal.record(trade_id, "PLACED" if role == ENTRY else "LEG_PLACED", order_id=order["order_id"],
                                role=role, quantity=int(order["quantity"]), recovered=True,
                                **({"side": t["side"], "limit_price": str(price)} if role == ENTRY else
                                   {"price": str(price), "trigger": str(trigger) if trigger else None}))
            self.audit("ORDER_RECOVERED", f"{role} order {order['order_id']} (tag {order.get('tag')}) was "
                       "placed by this app but not tracked; now tracked", trade_id, str(order["order_id"]),
                       level=logging.WARNING)
        await self.handle_update(order)

    async def cancel_entry(self, trade_id: int) -> None:
        """Cancel the unfilled part of a trade's entry. Legs on the filled part stay."""
        async with self._locks[trade_id]:
            entry = self._entry(trade_id)
            if entry is None:
                raise EngineError("trade not found", 404)
            if is_terminal(entry["status"]) or entry["filled_quantity"] >= entry["quantity"]:
                raise EngineError("this entry has no unfilled quantity to cancel", 409)
            self.conn.execute("UPDATE orders SET cancel_requested = 1 WHERE order_id = ?",
                              (entry["order_id"],))
            try:
                await self.broker.cancel_order(entry["order_id"])
            except BrokerError as exc:
                self.audit("CANCEL_FAILED", f"Cancel of entry failed: {exc}", trade_id, entry["order_id"])
                raise EngineError(f"cancel failed: {exc}", 502) from exc
            self.audit("ENTRY_CANCEL", f"Cancel requested for unfilled "
                       f"{entry['quantity'] - entry['filled_quantity']} of entry", trade_id, entry["order_id"])
        self.notify()

    # ================================================================ order updates

    def on_order_update(self, data: dict[str, Any]) -> None:
        """Entry point for broker updates (any thread-safe loop callback)."""
        task = asyncio.ensure_future(self.handle_update(data))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def handle_update(self, data: dict[str, Any]) -> None:
        order_id = str(data.get("order_id") or "")
        row = self._order(order_id)
        if row is None:
            if order_id:
                # Kite streams every order in the account; keep only recent unknown ones,
                # in case one is ours and beat place_order's reply.
                self._unmatched[order_id] = data
                while len(self._unmatched) > MAX_UNMATCHED:
                    self._unmatched.pop(next(iter(self._unmatched)))
            return
        trade_id = row["trade_id"]
        if trade_id is None:  # square-off exit for a position this app did not open
            if self._apply(order_id, data)[0]:
                self.notify()
            return
        async with self._locks[trade_id]:
            changed, filled_more = self._apply(order_id, data)
            if not changed:
                return
            row = self._order(order_id)
            try:
                if row["role"] == EXIT:
                    if row["status"] == "REJECTED":
                        self.audit("EXIT_REJECTED", f"Exit rejected: {row['status_message'] or 'no reason'}",
                                   trade_id, order_id, level=logging.ERROR)
                elif self.halted:
                    pass  # no automatic orders while halted
                elif row["role"] == ENTRY:
                    await self._sync_protection(trade_id)
                elif filled_more:
                    await self._after_leg_fill(trade_id)
                elif row["status"] == "REJECTED" or (row["status"] == "CANCELLED" and not row["cancel_requested"]):
                    self._flag(trade_id, "UNPROTECTED",
                               f"{row['role']} leg {row['status'].lower()}: {row['status_message'] or 'no reason given'}")
            finally:
                self._refresh_trade(trade_id)
        self.notify()

    async def poll(self) -> None:
        """Backup for dropped WebSocket updates: feed the broker's order book through handle_update."""
        live = {r[0] for r in self.conn.execute(
            "SELECT order_id FROM orders WHERE status NOT IN ('COMPLETE', 'CANCELLED', 'REJECTED')"
            " AND dry_run = ?", (int(self.broker.dry_run),))}
        if not live and not self._unmatched:
            return
        for o in await self.broker.orders():
            if o["order_id"] in live or o["order_id"] in self._unmatched:
                await self.handle_update(o)

    async def wait_idle(self) -> None:
        """Wait for scheduled update handling to finish (tests and shutdown)."""
        while pending := [t for t in self._tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    # ================================================================ protection

    async def _after_leg_fill(self, trade_id: int) -> None:
        """A protective leg filled. Check the broker's book before doing anything else."""
        book = {o["order_id"]: o for o in await self.broker.orders()}
        for row in self._orders(trade_id):
            if row["order_id"] in book:
                self._apply(row["order_id"], book[row["order_id"]])
        positions = await self.broker.positions()

        t = self._trade(trade_id)
        q = self._quantities(trade_id)
        if q.open < 0:
            self._flag(trade_id, "OVER_CLOSED",
                       f"Exits filled {q.exited} against {q.entry_filled} bought/sold: position over-closed "
                       f"by {-q.open}. No further orders will be placed for this trade.")
            return
        expected = self._expected_net(t["exchange"], t["tradingsymbol"])
        actual = sum(p["quantity"] for p in positions
                     if p["exchange"] == t["exchange"] and p["tradingsymbol"] == t["tradingsymbol"]
                     and p.get("product", "MIS") == "MIS")
        if actual != expected:
            self._flag(trade_id, "MISMATCH",
                       f"Broker net position {actual} for {t['tradingsymbol']} differs from expected "
                       f"{expected}. No further orders will be placed for this trade.")
            return
        await self._sync_protection(trade_id)

    async def _sync_protection(self, trade_id: int) -> None:
        """Make the live legs match the open quantity."""
        t = self._trade(trade_id)
        if t["flag"] in BLOCKING_FLAGS or self.halted:
            return
        q = self._quantities(trade_id)
        legs = [r for r in self._orders(trade_id) if r["role"] in LEG_ROLES]
        live = [r for r in legs if not is_terminal(r["status"])]

        if q.open < 0:
            self._flag(trade_id, "OVER_CLOSED", f"Position over-closed by {-q.open}.")
            return
        if q.open == 0:
            for leg in live:  # fully exited (or nothing filled yet): nothing left to protect
                await self._cancel_leg(trade_id, leg)
            return

        if t["target_price"] is None:
            prices = exit_prices(Side(t["side"]), q.entry_avg, Decimal(t["target_pct"]),
                                 Decimal(t["sl_pct"]), Decimal(t["tick_size"]))
            self._set_trade(trade_id, target_price=str(prices.target), sl_trigger=str(prices.sl_trigger),
                            sl_limit=str(prices.sl_limit))
            self.audit("EXITS_SET", f"Exit prices from avg fill {q.entry_avg}: target {prices.target}, "
                       f"SL trigger {prices.sl_trigger} limit {prices.sl_limit}", trade_id)
            t = self._trade(trade_id)

        for leg in live:
            desired = leg["filled_quantity"] + q.open
            if leg["quantity"] != desired:
                await self._resize_leg(trade_id, leg, desired)

        live_roles = {leg["role"] for leg in live}
        for role in LEG_ROLES:
            if role in live_roles:
                continue
            dead = [r for r in legs if r["role"] == role and (
                r["status"] == "REJECTED" or (r["status"] == "CANCELLED" and not r["cancel_requested"]))]
            if dead:
                self._flag(trade_id, "UNPROTECTED", f"{role} leg is {dead[-1]['status'].lower()}; "
                           "not re-placed automatically.")
                continue
            await self._place_leg(t, role, q.open)

    async def _place_leg(self, t: sqlite3.Row, role: str, quantity: int) -> None:
        trade_id = t["id"]
        exit_side = "SELL" if t["side"] == Side.LONG.value else "BUY"
        if role == TARGET:
            kwargs = {"order_type": "LIMIT", "price": Decimal(t["target_price"])}
        else:
            kwargs = {"order_type": "SL", "price": Decimal(t["sl_limit"]),
                      "trigger_price": Decimal(t["sl_trigger"])}
        recovered = None
        try:
            order_id = await self.broker.place_order(
                exchange=t["exchange"], tradingsymbol=t["tradingsymbol"],
                instrument_token=t["instrument_token"], transaction_type=exit_side,
                quantity=quantity, tag=self._tag(trade_id, role), **kwargs)
        except BrokerError as exc:
            recovered = await self._recover_after_error(exc, self._tag(trade_id, role))
            if recovered is None:
                self._flag(trade_id, "UNPROTECTED", f"{role} leg not placed: {exc}")
                return
            order_id = str(recovered["order_id"])
            self.audit("LEG_RECOVERED", f"{role} request failed ({exc}) but Kite had accepted it as {order_id}",
                       trade_id, order_id, level=logging.WARNING)
        self._insert_order(order_id, trade_id, role, exit_side, kwargs["order_type"], quantity,
                           kwargs["price"], kwargs.get("trigger_price"), t)
        self.journal.record(trade_id, "LEG_PLACED", order_id=order_id, role=role, quantity=quantity,
                            price=str(kwargs["price"]), trigger=str(kwargs.get("trigger_price") or "") or None)
        what = (f"limit {kwargs['price']}" if role == TARGET
                else f"trigger {kwargs['trigger_price']} limit {kwargs['price']}")
        self.audit("LEG_PLACED", f"{role} {exit_side} {quantity} {what}", trade_id, order_id)
        self._replay_unmatched(order_id)
        if recovered is not None:
            self.on_order_update(recovered)

    async def _resize_leg(self, trade_id: int, leg: sqlite3.Row, quantity: int) -> None:
        try:
            await self.broker.modify_order(leg["order_id"], quantity=quantity)
        except BrokerError as exc:
            self.audit("RESIZE_FAILED", f"{leg['role']} resize to {quantity} failed: {exc}",
                       trade_id, leg["order_id"])
            return
        self.conn.execute("UPDATE orders SET quantity = ?, updated_at = ? WHERE order_id = ?",
                          (quantity, self.now().isoformat(), leg["order_id"]))
        self.journal.record(trade_id, "LEG_RESIZED", order_id=leg["order_id"], role=leg["role"], quantity=quantity)
        self.audit("LEG_RESIZED", f"{leg['role']} quantity {leg['quantity']} -> {quantity}",
                   trade_id, leg["order_id"])

    async def _cancel_leg(self, trade_id: int, leg: sqlite3.Row) -> None:
        self.conn.execute("UPDATE orders SET cancel_requested = 1 WHERE order_id = ?", (leg["order_id"],))
        try:
            await self.broker.cancel_order(leg["order_id"])
        except BrokerError as exc:
            # Usually the leg filled at the same moment; its fill update will follow.
            self.audit("CANCEL_FAILED", f"{leg['role']} cancel failed: {exc}", trade_id, leg["order_id"])
            return
        self.audit("LEG_CANCEL", f"{leg['role']} cancel requested (position exited)", trade_id, leg["order_id"])

    # ================================================================ state

    def _apply(self, order_id: str, data: dict[str, Any]) -> tuple[bool, bool]:
        """Merge a broker update into the orders row. Returns (changed, filled_more)."""
        row = self._order(order_id)
        new_status = data.get("status") or row["status"]
        new_filled = int(data.get("filled_quantity") or 0)
        if new_filled < row["filled_quantity"]:
            return False, False  # stale
        if is_terminal(row["status"]) and new_filled == row["filled_quantity"]:
            return False, False  # terminal states are final
        new_qty = int(data.get("quantity") or row["quantity"])
        avg = data.get("average_price")
        new_avg = str(_dec(avg)) if avg not in (None, "", 0, "0") else row["average_price"]
        if (new_status, new_filled, new_qty) == (row["status"], row["filled_quantity"], row["quantity"]):
            return False, False
        self.conn.execute(
            "UPDATE orders SET status = ?, filled_quantity = ?, quantity = ?, average_price = ?,"
            " status_message = ?, updated_at = ? WHERE order_id = ?",
            (new_status, new_filled, new_qty, new_avg, data.get("status_message") or row["status_message"],
             self.now().isoformat(), order_id),
        )
        if new_status != row["status"] or new_filled != row["filled_quantity"]:
            log.info("order %s %s %s -> %s filled %d/%d", order_id, row["role"], row["status"],
                     new_status, new_filled, new_qty)
            self._journal_order(row, new_status, new_filled, new_qty, new_avg, data)
        return True, new_filled > row["filled_quantity"]

    def _journal_order(self, row: sqlite3.Row, status: str, filled: int, quantity: int, avg: Any,
                       data: dict[str, Any]) -> None:
        """Append journal events for one order transition (fills are recorded incrementally)."""
        tid, role, oid = row["trade_id"], row["role"], row["order_id"]
        delta = filled - row["filled_quantity"]
        if delta > 0:
            old_val = _dec(row["average_price"]) * row["filled_quantity"]
            price = (_dec(avg) * filled - old_val) / delta if _dec(avg) else _dec(row["price"])
            price = plain(price.quantize(Decimal("0.0001")))
            extra = {"exchange_ts": str(data["exchange_update_timestamp"])} \
                if data.get("exchange_update_timestamp") else {}
            if role == ENTRY:
                self.journal.record(tid, "ENTRY_FILL", order_id=oid, qty=delta, price=price,
                                    filled=filled, of=quantity, **extra)
            elif role in LEG_ROLES:
                self.journal.record(tid, "LEG_FILL", order_id=oid, role=role, txn=row["transaction_type"],
                                    qty=delta, price=price, **extra)
            else:
                self.journal.record(tid, "EXIT_FILL", order_id=oid, txn=row["transaction_type"],
                                    qty=delta, price=price, **extra)
        if status != row["status"]:
            msg = data.get("status_message") or row["status_message"]
            if role == ENTRY and status == "CANCELLED":
                self.journal.record(tid, "ENTRY_CANCELLED", order_id=oid, unfilled=quantity - filled)
            elif role == ENTRY and status == "REJECTED":
                self.journal.record(tid, "ENTRY_REJECTED", order_id=oid, message=msg)
            elif role in LEG_ROLES and status == "CANCELLED":
                self.journal.record(tid, "LEG_CANCELLED", order_id=oid, role=role, by_app=bool(row["cancel_requested"]))
            elif role in LEG_ROLES and status == "REJECTED":
                self.journal.record(tid, "LEG_REJECTED", order_id=oid, role=role, message=msg)

    def _quantities(self, trade_id: int) -> Quantities:
        t = self._trade(trade_id)
        rows = self._orders(trade_id)
        entry = next((r for r in rows if r["role"] == ENTRY), None)
        filled = entry["filled_quantity"] if entry else 0
        avg = _dec(entry["average_price"]) if entry else Decimal(0)
        sign = 1 if t["side"] == Side.LONG.value else -1
        exit_side = "SELL" if sign == 1 else "BUY"
        exited = 0
        realized = Decimal(0)
        for r in rows:
            if r["role"] != ENTRY and r["filled_quantity"]:
                # Legs always reduce the position. A square-off EXIT can go either way
                # (e.g. buying back an over-closed long), so count it by direction.
                qty = r["filled_quantity"] if r["transaction_type"] == exit_side else -r["filled_quantity"]
                exited += qty
                realized += sign * (_dec(r["average_price"]) - avg) * qty
        return Quantities(filled, avg, exited, realized)

    def open_by_instrument(self) -> dict[tuple[str, str], list[tuple[int, int]]]:
        """Signed open quantity of every app trade with a position, per (exchange, symbol)."""
        out: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        for t in self.conn.execute("SELECT id, side, exchange, tradingsymbol FROM trades WHERE dry_run = ?",
                                   (int(self.broker.dry_run),)):
            q = self._quantities(t["id"]).open
            if q:
                sign = 1 if t["side"] == Side.LONG.value else -1
                out[(t["exchange"], t["tradingsymbol"])].append((t["id"], sign * q))
        return out

    def record_exit(self, order_id: str, trade_id: int | None, txn: str, quantity: int,
                    instrument: dict[str, Any], reason: str) -> None:
        """Track a square-off market exit (reason KILL or AUTO) so its fills update the trade."""
        self._insert_order(order_id, trade_id, EXIT, txn, "MARKET", quantity, None, None, instrument)
        self.journal.record(trade_id, "EXIT_PLACED", order_id=order_id, reason=reason, txn=txn, quantity=quantity)
        self._replay_unmatched(order_id)

    async def link_external_exit(self, trade_id: int, order: dict[str, Any], quantity: int | None = None) -> None:
        """Attach an order placed outside this app (e.g. a sell in Kite web) that closed part
        or all of a trade. Its real fill is applied, then the legs are resized or cancelled
        exactly as after a leg fill (approved rules). `quantity`: this trade's share of a
        finished order that closed several trades (stored as its own row, see SPLIT_SEP)."""
        if quantity is not None:
            order = {**order, "order_id": f"{order['order_id']}{SPLIT_SEP}{trade_id}",
                     "quantity": quantity, "filled_quantity": quantity}
        async with self._locks[trade_id]:
            if self._order(order["order_id"]) is not None:
                return
            t = self._trade(trade_id)
            self._insert_order(order["order_id"], trade_id, EXIT, order["transaction_type"],
                               order.get("order_type") or "MARKET", int(order["quantity"]), None, None,
                               {"instrument_token": t["instrument_token"], "exchange": t["exchange"],
                                "tradingsymbol": t["tradingsymbol"]})
            self.journal.record(trade_id, "EXIT_PLACED", order_id=order["order_id"], reason="MANUAL",
                                txn=order["transaction_type"], quantity=int(order["quantity"]), external=True)
            self.audit("MANUAL_EXIT", f"{order['transaction_type']} {order['filled_quantity']} "
                       f"{t['tradingsymbol']} placed outside this app closed (part of) the trade",
                       trade_id, order["order_id"], level=logging.WARNING)
            self._apply(order["order_id"], order)
            if not self.halted and t["flag"] not in BLOCKING_FLAGS:
                await self._sync_protection(trade_id)
            self._refresh_trade(trade_id)
        self.notify()

    def mark_cancel_requested(self, order_id: str) -> None:
        self.conn.execute("UPDATE orders SET cancel_requested = 1 WHERE order_id = ?", (order_id,))

    def refresh(self, trade_id: int) -> None:
        self._refresh_trade(trade_id)

    def _expected_net(self, exchange: str, tradingsymbol: str) -> int:
        net = 0
        for t in self.conn.execute(
            "SELECT id, side FROM trades WHERE exchange = ? AND tradingsymbol = ? AND dry_run = ?",
            (exchange, tradingsymbol, int(self.broker.dry_run)),
        ):
            sign = 1 if t["side"] == Side.LONG.value else -1
            net += sign * self._quantities(t["id"]).open
        return net

    def _refresh_trade(self, trade_id: int) -> None:
        t = self._trade(trade_id)
        entry = self._entry(trade_id)
        q = self._quantities(trade_id)
        entry_live = entry is not None and not is_terminal(entry["status"])
        if q.open < 0:
            status = "OVER_CLOSED"
        elif q.entry_filled == 0:
            status = {"REJECTED": "REJECTED", "CANCELLED": "CANCELLED"}.get(entry["status"], "PENDING") \
                if entry else t["status"]
        elif entry_live:
            status = "PARTIAL"
        elif q.open > 0:
            status = "OPEN"
        else:
            status = "CLOSED"
        now = self.now().isoformat()
        fields: dict[str, Any] = {
            "status": status, "filled_quantity": q.entry_filled, "exited_quantity": q.exited,
            "average_price": str(q.entry_avg) if q.entry_filled else None,
            "realized_pnl": str(q.realized),
        }
        if q.entry_filled and not t["entry_time"]:
            fields["entry_time"] = now
        if status in ("CLOSED", "CANCELLED", "REJECTED") and not t["closed_at"]:
            fields["closed_at"] = now
        self._set_trade(trade_id, **fields)
        if status != t["status"]:
            self.journal.record(trade_id, "STATUS", status=status)

    def _flag(self, trade_id: int, flag: str, message: str) -> None:
        t = self._trade(trade_id)
        if t["flag"] in BLOCKING_FLAGS and flag not in BLOCKING_FLAGS:
            flag = t["flag"]  # never downgrade a blocking flag
        self._set_trade(trade_id, flag=flag)
        self.journal.record(trade_id, "FLAG", flag=flag, message=message)
        self.audit(flag, message, trade_id, level=logging.ERROR)

    # ================================================================ db helpers

    def _tag(self, trade_id: int | None, role: str) -> str:
        # Kite tags: max 20 alphanumeric chars. Exits for positions not opened here: "ksX".
        return f"ks{trade_id if trade_id is not None else ''}{TAG_LETTER[role]}"

    def _insert_order(self, order_id: str, trade_id: int, role: str, txn: str, order_type: str,
                      quantity: int, price: Decimal | None, trigger: Decimal | None, src: Any) -> None:
        now = self.now().isoformat()
        self.conn.execute(
            "INSERT INTO orders(order_id, trade_id, role, transaction_type, order_type, quantity, price,"
            " trigger_price, status, filled_quantity, tag, dry_run, placed_at, updated_at,"
            " instrument_token, exchange, tradingsymbol)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PUT ORDER REQ RECEIVED', 0, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, trade_id, role, txn, order_type, quantity,
             str(price) if price is not None else None, str(trigger) if trigger is not None else None,
             self._tag(trade_id, role), int(self.broker.dry_run), now, now,
             src["instrument_token"], src["exchange"], src["tradingsymbol"]),
        )

    def _replay_unmatched(self, order_id: str) -> None:
        data = self._unmatched.pop(order_id, None)
        if data is not None:
            self.on_order_update(data)

    def _set_trade(self, trade_id: int, **fields: Any) -> None:
        fields["updated_at"] = self.now().isoformat()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE trades SET {cols} WHERE id = ?", (*fields.values(), trade_id))

    def _trade(self, trade_id: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()

    def _order(self, order_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()

    def _orders(self, trade_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM orders WHERE trade_id = ? ORDER BY placed_at, rowid", (trade_id,)).fetchall()

    def _entry(self, trade_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM orders WHERE trade_id = ? AND role = 'ENTRY'", (trade_id,)).fetchone()

    def audit(self, kind: str, message: str, trade_id: int | None = None, order_id: str | None = None,
              payload: dict[str, Any] | None = None, level: int = logging.INFO) -> None:
        log.log(level, "[%s] trade=%s order=%s %s", kind, trade_id, order_id, message)
        self.conn.execute(
            "INSERT INTO audit_log(ts, kind, trade_id, order_id, message, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (self.now().isoformat(), kind, trade_id, order_id, message,
             json.dumps(payload) if payload else None),
        )

    # ================================================================ views

    def trades_view(self, since: str) -> list[dict[str, Any]]:
        """Trades for the Position Page: today's, plus anything still open from earlier."""
        rows = self.conn.execute(
            "SELECT * FROM trades WHERE dry_run = ? AND (created_at >= ?"
            " OR status IN ('PENDING', 'PARTIAL', 'OPEN', 'OVER_CLOSED')) ORDER BY id DESC",
            (int(self.broker.dry_run), since)).fetchall()
        out = []
        for t in rows:
            orders = self._orders(t["id"])
            q = self._quantities(t["id"])

            def leg(role: str) -> dict[str, Any] | None:
                legs = [o for o in orders if o["role"] == role]
                if not legs:
                    return None
                o = next((x for x in reversed(legs) if not is_terminal(x["status"])), legs[-1])
                return {"order_id": o["order_id"], "status": o["status"], "quantity": o["quantity"],
                        "filled": o["filled_quantity"], "price": o["price"], "trigger": o["trigger_price"],
                        "average_price": o["average_price"], "message": o["status_message"]}

            entry = next((o for o in orders if o["role"] == ENTRY), None)
            out.append({
                "id": t["id"], "instrument_token": t["instrument_token"], "exchange": t["exchange"],
                "tradingsymbol": t["tradingsymbol"], "side": t["side"], "status": t["status"],
                "flag": t["flag"], "limit_price": t["limit_price"], "quantity": t["quantity"],
                "filled_quantity": q.entry_filled, "exited_quantity": q.exited, "open_quantity": q.open,
                "average_price": str(q.entry_avg) if q.entry_filled else None,
                "realized_pnl": str(q.realized), "target_pct": t["target_pct"], "sl_pct": t["sl_pct"],
                "target_price": t["target_price"], "sl_trigger": t["sl_trigger"], "sl_limit": t["sl_limit"],
                "entry_time": t["entry_time"], "created_at": t["created_at"], "closed_at": t["closed_at"],
                "dry_run": bool(t["dry_run"]),
                "entry": None if entry is None else {
                    "order_id": entry["order_id"], "status": entry["status"], "quantity": entry["quantity"],
                    "filled": entry["filled_quantity"], "message": entry["status_message"]},
                "cancellable": entry is not None and not is_terminal(entry["status"])
                and entry["filled_quantity"] < entry["quantity"],
                "target": leg(TARGET), "stoploss": leg(STOPLOSS),
                "orders": [{"order_id": o["order_id"], "role": o["role"], "status": o["status"],
                            "transaction_type": o["transaction_type"], "order_type": o["order_type"],
                            "quantity": o["quantity"], "filled": o["filled_quantity"], "price": o["price"],
                            "trigger": o["trigger_price"]} for o in orders],
            })
        return out
