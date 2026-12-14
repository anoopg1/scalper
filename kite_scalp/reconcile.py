"""Startup reconciliation and the continuous protection check.

Reconciliation (startup, after login, or on demand):
  * fetch the broker's orders and positions;
  * feed every order this app knows through the engine, so fills and
    cancellations that happened while the app was down are applied;
  * report: orders we think are live that the broker does not have, live MIS
    orders placed outside this app, net positions that differ from this app's
    trades, and open positions without confirmed protection.
New entries stay blocked until the reconciliation has run and any findings
have been acknowledged by the user.

Manual exits (approved 2026-10-22): a filled MIS order this app did not place,
on the opposite side of an open trade and after its entry, is linked to that
trade as a manual exit (real order id and fill price), provided it is no
larger than the open quantity. The trade's legs then follow the usual rules.

Protection check (every few seconds): every open MIS position must be covered
by this app's live target and stop-loss for exactly the open quantity. Anything
else, held for longer than a short grace period, is reported for the red banner.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from .broker import is_terminal
from .engine import LEG_ROLES, SPLIT_SEP, STOPLOSS, TARGET, TradeEngine

log = logging.getLogger(__name__)

# A trade's legs are placed or resized a moment after its fill; don't alarm inside this window.
GRACE_S = 3.0
# Window in which a missing Kite session is reported as "protection not confirmed".
MARKET_OPEN_CHECK, MARKET_CLOSE_CHECK = time(9, 0), time(15, 35)
IST = ZoneInfo("Asia/Kolkata")


def _when(v: Any) -> datetime | None:
    """Kite timestamps arrive as naive IST datetimes or strings; the simulator uses ISO strings."""
    if not v:
        return None
    dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def _item(kind: str, severity: str, message: str, symbol: str | None = None,
          trade_id: int | None = None, order_id: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "severity": severity, "message": message, "symbol": symbol,
            "trade_id": trade_id, "order_id": order_id}


class Reconciler:
    def __init__(self, conn: sqlite3.Connection, broker: Any, engine: TradeEngine,
                 now: Callable[[], datetime], notify: Callable[[], None] = lambda: None,
                 squaring_off: Callable[[], bool] | None = None) -> None:
        self.conn = conn
        # True only while a kill switch / auto square-off is flattening positions. After it ends
        # (even if it failed, or the halt lasts the rest of the day), outside exits are linked.
        self.squaring_off = squaring_off or (lambda: engine.halted is not None)
        self.broker = broker
        self.engine = engine
        self.now = now
        self.notify = notify
        self.report: dict[str, Any] = {"status": "PENDING", "ran_at": None, "items": [],
                                       "updated_orders": 0, "acknowledged": False}
        self.protection: dict[str, Any] = {"ok": True, "checked_at": None, "issues": []}
        self._first_seen: dict[str, datetime] = {}
        self._journaled: set[str] = set()
        self._last_link_error: str | None = None

    # ================================================================ reconciliation

    async def run(self) -> dict[str, Any]:
        if not self.broker.ready:
            # LIVE before login: nothing to compare yet. Entries stay blocked; login re-runs this.
            self.report = {"status": "PENDING", "ran_at": None, "items": [], "updated_orders": 0,
                           "acknowledged": False}
            self.notify()
            return self.report
        try:
            book = {o["order_id"]: o for o in await self.broker.orders()}
            ours = {r["order_id"]: r for r in self.conn.execute(
                "SELECT * FROM orders WHERE dry_run = ?", (int(self.broker.dry_run),))}
            items: list[dict[str, Any]] = []

            # 1. Rebuild state from the broker's view of our orders.
            updated = 0
            for oid, row in ours.items():
                o = book.get(oid)
                if o is None:
                    if not is_terminal(row["status"]):
                        items.append(_item("ORDER_MISSING", "error",
                                           f"{row['role'].lower()} order {oid} ({row['transaction_type']} "
                                           f"{row['quantity']} {row['tradingsymbol']}) is live here but unknown "
                                           "to the broker", row["tradingsymbol"], row["trade_id"], oid))
                    continue
                if (o.get("status"), int(o.get("filled_quantity") or 0)) != (row["status"], row["filled_quantity"]):
                    updated += 1
                    await self.engine.handle_update(o)
            await self.engine.wait_idle()

            # Orders this app placed (its tag) but lost track of, e.g. a request that timed out
            # after Kite had accepted it. Track them so they get protection and appear here.
            for trade_id, role, o in self.engine.untracked_tagged(list(book.values())):
                await self.engine.adopt_order(trade_id, role, o)
                items.append(_item("ORDER_RECOVERED", "warning",
                                   f"{role.lower()} order {o['order_id']} ({o['transaction_type']} {o['quantity']} "
                                   f"{o['tradingsymbol']}, {o.get('status')}) was placed by this app but not "
                                   f"tracked; it is now tracked under trade #{trade_id}",
                                   o["tradingsymbol"], trade_id, str(o["order_id"])))
            await self.engine.wait_idle()
            await self.link_manual_exits(list(book.values()))

            # 2. Live MIS orders this app did not place.
            for oid, o in book.items():
                if oid not in ours and o.get("product") == "MIS" and not is_terminal(o.get("status")) \
                    and self.conn.execute("SELECT 1 FROM orders WHERE order_id = ?", (oid,)).fetchone() is None:
                    items.append(_item("UNKNOWN_ORDER", "warning",
                                       f"open order {oid} ({o['transaction_type']} {o['quantity']} "
                                       f"{o['tradingsymbol']} {o['order_type']}) was not placed by this app",
                                       o["tradingsymbol"], None, oid))

            # 3. Net positions vs this app's trades, and 4. protection.
            positions = await self.broker.positions()
            items += self._position_items(positions)
            items += self._protection_issues(positions)

            errors = any(i["severity"] in ("error", "warning") for i in items)
            self.report = {"status": "MISMATCH" if errors else "OK", "ran_at": self.now().isoformat(),
                           "items": items, "updated_orders": updated, "acknowledged": not errors}
            summary = (f"{len(items)} finding(s), {updated} order(s) updated from the broker" if items
                       else f"all consistent; {updated} order(s) updated from the broker")
            self.engine.audit("RECONCILE_" + self.report["status"], f"Startup check: {summary}",
                              level=logging.WARNING if errors else logging.INFO)
            for i in items:
                self.engine.audit(i["kind"], i["message"], i["trade_id"], i["order_id"], level=logging.WARNING)
        except Exception as exc:  # noqa: BLE001 - failure must block entries, not crash the app
            log.exception("reconciliation failed")
            self.report = {"status": "ERROR", "ran_at": self.now().isoformat(), "updated_orders": 0,
                           "items": [_item("RECONCILE_ERROR", "error", f"{type(exc).__name__}: {exc}")],
                           "acknowledged": False}
            self.engine.audit("RECONCILE_ERROR", str(exc), level=logging.ERROR)
        self.notify()
        return self.report

    async def link_manual_exits(self, book: list[dict[str, Any]] | None = None) -> int:
        """Link outside orders that closed (part of) an open trade. Returns how many were linked."""
        if self.squaring_off():
            return 0  # the broker positions are being flattened right now
        book = book if book is not None else await self.broker.orders()
        ours = {r[0].split(SPLIT_SEP)[0] for r in self.conn.execute("SELECT order_id FROM orders")}
        open_trades = {k: list(v) for k, v in self.engine.open_by_instrument().items()}
        linked = 0
        for o in sorted(book, key=lambda x: str(x.get("order_timestamp") or "")):
            if o["order_id"] in ours or o.get("product") != "MIS" or not int(o.get("filled_quantity") or 0):
                continue
            trades = open_trades.get((o["exchange"], o["tradingsymbol"]), [])
            placed = _when(o.get("order_timestamp"))
            for n, (tid, signed) in enumerate(trades):
                reduces = (signed > 0 and o["transaction_type"] == "SELL") or (signed < 0 and o["transaction_type"] == "BUY")
                t = self.conn.execute("SELECT entry_time FROM trades WHERE id = ?", (tid,)).fetchone()
                after_entry = placed is None or not t["entry_time"] or placed >= datetime.fromisoformat(t["entry_time"])
                if reduces and after_entry and int(o["quantity"]) <= abs(signed):
                    await self.engine.link_external_exit(tid, o)
                    q = int(o["filled_quantity"])
                    trades[n] = (tid, signed - q if signed > 0 else signed + q)
                    linked += 1
                    break
            else:
                linked += await self._link_across_trades(o, trades)
        return linked

    async def _link_across_trades(self, o: dict[str, Any], trades: list[tuple[int, int]]) -> int:
        """One finished outside order that closed several app trades at once, e.g. the broker's
        own 15:20 square-off of the whole position. Its fill is shared out oldest trade first."""
        if o.get("status") != "COMPLETE":
            return 0  # a still-working order could fill more; wait until it is final
        placed = _when(o.get("order_timestamp"))
        fits: list[int] = []
        for n, (tid, signed) in enumerate(trades):
            reduces = (signed > 0 and o["transaction_type"] == "SELL") or (signed < 0 and o["transaction_type"] == "BUY")
            t = self.conn.execute("SELECT entry_time FROM trades WHERE id = ?", (tid,)).fetchone()
            if reduces and (placed is None or not t["entry_time"]
                            or placed >= datetime.fromisoformat(t["entry_time"])):
                fits.append(n)
        left = int(o["filled_quantity"])
        if len(fits) < 2 or left > sum(abs(trades[n][1]) for n in fits):
            return 0  # does not match this app's trades: stays a reported mismatch
        linked = 0
        for n in sorted(fits, key=lambda n: trades[n][0]):
            if not left:
                break
            tid, signed = trades[n]
            q = min(left, abs(signed))
            await self.engine.link_external_exit(tid, o, quantity=q)
            trades[n] = (tid, signed - q if signed > 0 else signed + q)
            left -= q
            linked += 1
        return linked

    def acknowledge(self) -> None:
        if self.report["status"] in ("PENDING", "ERROR"):
            raise ValueError("run the startup check successfully first")
        self.report["acknowledged"] = True
        self.engine.audit("RECONCILE_ACK", f"User acknowledged {len(self.report['items'])} finding(s)")
        self.notify()

    def entry_block(self) -> str | None:
        r = self.report
        if r["status"] == "PENDING":
            return ("startup check with the broker has not run yet" if self.broker.ready
                    else "log in to Kite first: the startup check with the broker runs after login")
        if r["status"] == "ERROR":
            return "startup check failed; re-run it from the Position Page"
        if not r["acknowledged"]:
            return f"startup check found {len(r['items'])} mismatch(es); review and acknowledge them on the Position Page"
        return None

    def _position_items(self, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        broker_net: dict[tuple[str, str], int] = defaultdict(int)
        for p in positions:
            if p.get("product", "MIS") == "MIS":
                broker_net[(p["exchange"], p["tradingsymbol"])] += p["quantity"]
        app_net: dict[tuple[str, str], int] = {
            k: sum(q for _, q in v) for k, v in self.engine.open_by_instrument().items()}
        items = []
        for key in sorted(set(broker_net) | set(app_net)):
            b, a = broker_net.get(key, 0), app_net.get(key, 0)
            if b != a:
                items.append(_item("POSITION_MISMATCH", "error",
                                   f"broker net position {b:+d} for {key[1]}, this app's trades account for {a:+d}",
                                   key[1]))
        return items

    # ================================================================ protection

    def _protection_issues(self, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Open positions without confirmed protection (no grace period)."""
        issues: list[dict[str, Any]] = []
        explained: dict[tuple[str, str], int] = defaultdict(int)
        for (exchange, symbol), trades in self.engine.open_by_instrument().items():
            for trade_id, signed_open in trades:
                explained[(exchange, symbol)] += signed_open
                problem = self._trade_problem(trade_id, abs(signed_open))
                if problem:
                    issues.append({"kind": "UNPROTECTED", "severity": "error", "symbol": symbol,
                                   "trade_id": trade_id, "order_id": None,
                                   "message": f"trade #{trade_id} {symbol} open {signed_open:+d}: {problem}"})
        for p in positions:
            if p.get("product", "MIS") != "MIS" or not p["quantity"]:
                continue
            extra = p["quantity"] - explained.get((p["exchange"], p["tradingsymbol"]), 0)
            if extra:
                issues.append({"kind": "UNPROTECTED", "severity": "error", "symbol": p["tradingsymbol"],
                               "trade_id": None, "order_id": None,
                               "message": f"{p['tradingsymbol']} {extra:+d} is open at the broker without "
                                          "protection from this app"})
        return issues

    def _trade_problem(self, trade_id: int, open_qty: int) -> str | None:
        t = self.conn.execute("SELECT flag FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if t["flag"]:
            return f"flagged {t['flag']}"
        live = {r["role"]: r for r in self.conn.execute(
            "SELECT * FROM orders WHERE trade_id = ? AND role IN (?, ?)", (trade_id, *LEG_ROLES))
            if not is_terminal(r["status"])}
        problems = []
        for role, name in ((STOPLOSS, "stop-loss"), (TARGET, "target")):
            leg = live.get(role)
            if leg is None:
                problems.append(f"no live {name}")
            elif leg["quantity"] - leg["filled_quantity"] != open_qty:
                problems.append(f"{name} covers {leg['quantity'] - leg['filled_quantity']}, not {open_qty}")
        return ", ".join(problems) or None

    async def check_protection(self) -> dict[str, Any]:
        """Periodic check for the red banner. Issues must persist past GRACE_S to be shown."""
        if not self.broker.ready:
            # LIVE without a Kite session: positions cannot be read, so protection cannot be
            # confirmed. MIS positions only exist on market days, so say so only then.
            now = self.now()
            in_session = now.weekday() < 5 and MARKET_OPEN_CHECK <= now.time() <= MARKET_CLOSE_CHECK
            self.protection = {"ok": not in_session, "checked_at": now.isoformat(), "issues": [] if not in_session else [
                {"kind": "UNPROTECTED", "severity": "error", "symbol": None, "trade_id": None, "order_id": None,
                 "message": "not logged in to Kite: open positions and their stop-losses cannot be checked. Log in."}]}
            return self.protection
        try:
            await self.link_manual_exits()
            self._last_link_error = None
        except Exception as exc:  # noqa: BLE001 - never let this stop the protection check
            msg = f"{type(exc).__name__}: {exc}"
            if msg != self._last_link_error:  # log once per distinct failure, not every 3 s
                log.warning("manual exit linking failed: %s", msg)
                self._last_link_error = msg
        try:
            positions = await self.broker.positions()
        except Exception as exc:  # noqa: BLE001 - if we cannot look, we cannot confirm protection
            self.protection = {"ok": False, "checked_at": self.now().isoformat(),
                               "issues": [{"kind": "UNPROTECTED", "severity": "error", "symbol": None,
                                           "trade_id": None, "order_id": None,
                                           "message": f"cannot read positions from the broker: {exc}"}]}
            return self.protection
        now = self.now()
        current = self._protection_issues(positions)
        keys = {i["message"].split(":")[0] for i in current}
        self._first_seen = {k: v for k, v in self._first_seen.items() if k in keys}
        shown = []
        for i in current:
            k = i["message"].split(":")[0]
            first = self._first_seen.setdefault(k, now)
            if (now - first).total_seconds() >= GRACE_S:
                shown.append(i)
        was_ok = self.protection["ok"]
        self.protection = {"ok": not shown, "checked_at": now.isoformat(), "issues": shown}
        if was_ok and shown:
            for i in shown:
                self.engine.audit("UNPROTECTED", i["message"], i["trade_id"], level=logging.ERROR)
        for i in shown:
            key = i["message"].split(":")[0]
            if i["trade_id"] and key not in self._journaled:
                self._journaled.add(key)
                self.engine.journal.record(i["trade_id"], "PROTECTION", message=i["message"])
        if was_ok != (not shown):
            self.notify()
        return self.protection
