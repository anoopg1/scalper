"""Kill switch and auto square-off.

Both run the same sequence (scope approved 2026-10-22: everything MIS in the
account, not just this app's orders):

  1. Halt the engine, so it places or modifies nothing on its own.
  2. Cancel every open MIS order (entries, protective legs, manual orders).
  3. Wait until each of those orders is final, so a protective leg cannot fill
     after the position has been exited.
  4. Read the broker's net MIS positions and exit each at MARKET with market
     protection. Exits are attributed to this app's trades when the trades
     account for the position; any remainder (e.g. a manual position) is a
     separate exit.
  5. Wait for the exits, then re-read positions and report anything left open.

Every action and its outcome is recorded in squareoff_runs and the audit log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time as _time
from collections.abc import Callable
from datetime import datetime, time
from typing import Any

from .broker import MARKET_PROTECTION, BrokerError, is_terminal
from .engine import TradeEngine

log = logging.getLogger(__name__)

MARKET_CLOSE = time(15, 30)
HALT_KEY = "halt"
AUTO_DONE_KEY = "auto_squareoff_date"
AUTO_BLOCKED_KEY = "auto_squareoff_blocked_date"
NOT_LOGGED_IN = ("not logged in to Kite. Nothing can be cancelled or exited until you log in; "
                 "it runs as soon as you do (until 15:30).")


class SquareOffBusy(Exception):
    pass


class SquareOffUnavailable(Exception):
    """The broker cannot be reached (e.g. no Kite session), so a run would only fail."""


class SquareOff:
    def __init__(self, conn: sqlite3.Connection, broker: Any, engine: TradeEngine,
                 now: Callable[[], datetime], squareoff_time: time,
                 notify: Callable[[], None] = lambda: None,
                 wait_timeout_s: float = 10.0, poll_s: float = 0.2) -> None:
        self.conn = conn
        self.broker = broker
        self.engine = engine
        self.now = now
        self.squareoff_time = squareoff_time
        self.notify = notify
        self.wait_timeout_s = wait_timeout_s
        self.poll_s = poll_s
        self._lock = asyncio.Lock()
        self.running_id: int | None = None
        self._restore_halt()

    # ================================================================ halt state

    def halt_info(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (HALT_KEY,)).fetchone()
        return json.loads(row[0]) if row else None

    def _set_halt(self, kind: str, reason: str) -> None:
        info = {"kind": kind, "reason": reason, "since": self.now().isoformat(),
                "date": self.now().date().isoformat()}
        self.conn.execute("INSERT OR REPLACE INTO app_state(key, value) VALUES (?, ?)",
                          (HALT_KEY, json.dumps(info)))
        self.engine.halted = reason

    def _restore_halt(self) -> None:
        """A kill-switch halt lasts until Resume; an auto square-off halt only for its day."""
        info = self.halt_info()
        if info and info["kind"] == "AUTO" and info["date"] != self.now().date().isoformat():
            self.conn.execute("DELETE FROM app_state WHERE key = ?", (HALT_KEY,))
            info = None
        self.engine.halted = info["reason"] if info else None

    def resume(self) -> None:
        """Lift a kill-switch halt (the user's deliberate choice)."""
        if self.running_id is not None:
            raise SquareOffBusy("a square-off is still running")
        info = self.halt_info()
        if info and info["kind"] == "AUTO":
            raise SquareOffBusy("entries stay blocked after the auto square-off until tomorrow")
        self.conn.execute("DELETE FROM app_state WHERE key = ?", (HALT_KEY,))
        self.engine.halted = None
        self.engine.audit("RESUME", "Trading resumed by user; new entries allowed")
        self.notify()

    def entry_block(self) -> str | None:
        """Why new entries are blocked right now, if they are."""
        self._restore_halt()
        if self.engine.halted:
            return self.engine.halted
        if self.now().time() >= self.squareoff_time:
            return f"auto square-off time {self.squareoff_time:%H:%M} has passed; entries are blocked for the day"
        return None

    # ================================================================ scheduler

    def auto_due(self) -> bool:
        now = self.now()
        if not (self.squareoff_time <= now.time() < MARKET_CLOSE):
            return False
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (AUTO_DONE_KEY,)).fetchone()
        return not (row and row[0] == now.date().isoformat())

    def auto_blocked(self) -> str | None:
        """Today's auto square-off is due but cannot run (no Kite session)."""
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (AUTO_BLOCKED_KEY,)).fetchone()
        if row and row[0] == self.now().date().isoformat() and self.auto_due():
            return f"Auto square-off at {self.squareoff_time:%H:%M} could not run: {NOT_LOGGED_IN}"
        return None

    async def tick(self) -> int | None:
        """Called periodically; runs the auto square-off once per day inside its window."""
        if not self.auto_due() or self._lock.locked():
            return None
        if not self.broker.ready:
            # Waiting for a login instead of recording a failed run every few seconds.
            today = self.now().date().isoformat()
            row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (AUTO_BLOCKED_KEY,)).fetchone()
            if not (row and row[0] == today):
                self.conn.execute("INSERT OR REPLACE INTO app_state(key, value) VALUES (?, ?)",
                                  (AUTO_BLOCKED_KEY, today))
                self._set_halt("AUTO", f"auto square-off at {self.now():%H:%M} (waiting for Kite login)")
                self.engine.audit("AUTO_BLOCKED", f"Auto square-off could not run: {NOT_LOGGED_IN}",
                                  level=logging.ERROR)
                self.notify()
            return None
        run_id = await self.run("AUTO")
        status = self.conn.execute("SELECT status FROM squareoff_runs WHERE id = ?", (run_id,)).fetchone()[0]
        if status == "DONE":
            self.conn.execute("INSERT OR REPLACE INTO app_state(key, value) VALUES (?, ?)",
                              (AUTO_DONE_KEY, self.now().date().isoformat()))
        return run_id

    # ================================================================ the run

    async def run(self, kind: str) -> int:
        if self._lock.locked():
            raise SquareOffBusy("a square-off is already running")
        if not self.broker.ready:
            raise SquareOffUnavailable("Not logged in to Kite: nothing can be cancelled or exited. "
                                       "Log in and try again (or use Kite web/app).")
        async with self._lock:
            self._kind = kind
            label = "Kill switch" if kind == "KILL" else "Auto square-off"
            reason = (f"kill switch activated at {self.now():%H:%M:%S}" if kind == "KILL"
                      else f"auto square-off at {self.now():%H:%M}")
            self._set_halt(kind, reason)
            cur = self.conn.execute(
                "INSERT INTO squareoff_runs(kind, started_at, status, actions) VALUES (?, ?, 'RUNNING', '[]')",
                (kind, self.now().isoformat()))
            run_id = int(cur.lastrowid)
            self.running_id = run_id
            actions: list[dict[str, Any]] = []
            self.engine.audit(f"{kind}_START", f"{label} started: cancel all open MIS orders, exit all MIS positions")
            self.notify()
            try:
                await self._cancel_all(run_id, actions)
                await self._exit_all(run_id, actions)
                status, message = await self._final_check(actions)
            except Exception as exc:  # noqa: BLE001 - must be recorded, never swallowed silently
                log.exception("square-off %s failed", run_id)
                status, message = "FAILED", f"{type(exc).__name__}: {exc}"
            finally:
                self.running_id = None
            self._save(run_id, actions, status, message, finished=True)
            self.engine.audit(f"{kind}_{status}", f"{label} {status.lower()}: {message}",
                              level=logging.INFO if status == "DONE" else logging.ERROR)
            self.notify()
            return run_id

    async def _cancel_all(self, run_id: int, actions: list[dict[str, Any]]) -> None:
        book = await self.broker.orders()
        targets = [o for o in book if o.get("product") == "MIS" and not is_terminal(o.get("status"))]
        ours = self._our_orders()
        for o in targets:
            a = {"action": "cancel", "order_id": o["order_id"], "symbol": o["tradingsymbol"],
                 "detail": self._describe(o, ours.get(o["order_id"])), "status": "sending"}
            actions.append(a)
            self.engine.mark_cancel_requested(o["order_id"])
            try:
                await self.broker.cancel_order(o["order_id"])
                a["status"] = "cancel sent"
            except BrokerError as exc:
                a["status"] = f"cancel failed: {exc}"
            self.engine.audit("SQ_CANCEL", f"{a['detail']}: {a['status']}", ours.get(o["order_id"]), o["order_id"])
            self._save(run_id, actions, "RUNNING")
        pending = {a["order_id"] for a in actions if a["action"] == "cancel"}
        final = await self._wait_final(pending)
        for a in actions:
            if a["action"] == "cancel":
                st = final.get(a["order_id"])
                a["status"] = {"CANCELLED": "cancelled", "COMPLETE": "filled before cancel",
                               "REJECTED": "rejected"}.get(st, f"still {st or 'unknown'} after {self.wait_timeout_s:g}s")
        await self._sync_engine()
        self._save(run_id, actions, "RUNNING")

    async def _exit_all(self, run_id: int, actions: list[dict[str, Any]]) -> None:
        positions = [p for p in await self.broker.positions()
                     if p.get("product", "MIS") == "MIS" and p["quantity"]]
        app_open = self.engine.open_by_instrument()
        exit_ids: list[str] = []
        for p in positions:
            net = p["quantity"]
            key = (p["exchange"], p["tradingsymbol"])
            trades = app_open.get(key, [])
            plan: list[tuple[int | None, int]] = []
            total = sum(q for _, q in trades)
            if trades and (total == net or (all(q * net > 0 for _, q in trades) and abs(total) < abs(net))):
                plan = [(tid, q) for tid, q in trades]
                if net - total:
                    plan.append((None, net - total))  # remainder not from this app
            else:
                plan = [(None, net)]
                for tid, _ in trades:
                    self.engine.audit("MISMATCH", f"Square-off: broker position {net} for {p['tradingsymbol']} "
                                      f"is not explained by this app's trades; exiting the broker position",
                                      tid, level=logging.ERROR)
            for trade_id, qty in plan:
                txn = "SELL" if qty > 0 else "BUY"
                a = {"action": "exit", "order_id": None, "symbol": p["tradingsymbol"],
                     "detail": f"{txn} {abs(qty)} {p['tradingsymbol']} at market"
                               + (f" (trade #{trade_id})" if trade_id else " (position not opened by this app)"),
                     "status": "sending"}
                actions.append(a)
                tag = self.engine._tag(trade_id, "EXIT")
                oid = None
                try:
                    oid = await self.broker.place_order(
                        exchange=p["exchange"], tradingsymbol=p["tradingsymbol"],
                        instrument_token=p.get("instrument_token"), transaction_type=txn,
                        quantity=abs(qty), order_type="MARKET", market_protection=MARKET_PROTECTION,
                        tag=tag)
                    a["status"] = "exit sent"
                except BrokerError as exc:
                    # A timed-out request may still have reached Kite: never place the exit twice.
                    found = await self.engine._recover_after_error(exc, tag)
                    if found is not None and found.get("tradingsymbol") == p["tradingsymbol"]:
                        oid = str(found["order_id"])
                        a["status"] = "exit sent"
                        a["detail"] += " — request timed out but Kite had accepted it (not re-sent)"
                    else:
                        a["status"] = f"exit failed: {exc}"
                if oid is not None:
                    a["order_id"] = oid
                    exit_ids.append(oid)
                    self.engine.record_exit(oid, trade_id, txn, abs(qty), {
                        "instrument_token": p.get("instrument_token"), "exchange": p["exchange"],
                        "tradingsymbol": p["tradingsymbol"]}, reason=self._kind)
                self.engine.audit("SQ_EXIT", f"{a['detail']}: {a['status']}", trade_id, a["order_id"],
                                  level=logging.INFO if a["order_id"] else logging.ERROR)
                self._save(run_id, actions, "RUNNING")
        final = await self._wait_final(set(exit_ids))
        for a in actions:
            if a["action"] == "exit" and a["order_id"]:
                st = final.get(a["order_id"])
                a["status"] = {"COMPLETE": "filled", "REJECTED": "rejected", "CANCELLED": "cancelled"}.get(
                    st, f"still {st or 'unknown'} after {self.wait_timeout_s:g}s")
        await self._sync_engine()

    async def _final_check(self, actions: list[dict[str, Any]]) -> tuple[str, str]:
        left = [p for p in await self.broker.positions() if p.get("product", "MIS") == "MIS" and p["quantity"]]
        open_orders = [o for o in await self.broker.orders()
                       if o.get("product") == "MIS" and not is_terminal(o.get("status"))]
        n_cancel = sum(1 for a in actions if a["action"] == "cancel")
        n_exit = sum(1 for a in actions if a["action"] == "exit")
        if not left and not open_orders:
            return "DONE", f"{n_cancel} order(s) cancelled, {n_exit} position exit(s); all MIS positions flat"
        parts = []
        if left:
            parts.append("still open: " + ", ".join(f"{p['tradingsymbol']} {p['quantity']:+d}" for p in left))
        if open_orders:
            parts.append("orders still open: " + ", ".join(o["order_id"] for o in open_orders))
        return "INCOMPLETE", "; ".join(parts) + ". Check Kite and close these manually."

    # ================================================================ helpers

    async def _wait_final(self, order_ids: set[str]) -> dict[str, str]:
        """Poll the order book until every order is final, or the timeout passes."""
        deadline = _time.monotonic() + self.wait_timeout_s
        status: dict[str, str] = {}
        while True:
            book = {o["order_id"]: o for o in await self.broker.orders()}
            status = {oid: book[oid]["status"] for oid in order_ids if oid in book}
            if all(is_terminal(status.get(oid)) for oid in order_ids) or _time.monotonic() >= deadline:
                return status
            await asyncio.sleep(self.poll_s)

    async def _sync_engine(self) -> None:
        """Let the engine absorb the latest order updates before reading its trades."""
        await self.engine.poll()
        await self.engine.wait_idle()
        for (tid,) in self.conn.execute("SELECT DISTINCT trade_id FROM orders WHERE trade_id IS NOT NULL").fetchall():
            self.engine.refresh(tid)

    def _our_orders(self) -> dict[str, int | None]:
        return {r[0]: r[1] for r in self.conn.execute("SELECT order_id, trade_id FROM orders")}

    def _describe(self, o: dict[str, Any], trade_id: int | None) -> str:
        role = self.conn.execute("SELECT role FROM orders WHERE order_id = ?", (o["order_id"],)).fetchone()
        who = f"{role[0].lower()} of trade #{trade_id}" if role and trade_id else "order not placed by this app"
        return f"Cancel {o['transaction_type']} {o['quantity']} {o['tradingsymbol']} {o['order_type']} ({who})"

    def _save(self, run_id: int, actions: list[dict[str, Any]], status: str, message: str | None = None,
              finished: bool = False) -> None:
        self.conn.execute(
            "UPDATE squareoff_runs SET actions = ?, status = ?, message = COALESCE(?, message),"
            " finished_at = CASE WHEN ? THEN ? ELSE finished_at END WHERE id = ?",
            (json.dumps(actions), status, message, int(finished), self.now().isoformat(), run_id))
        self.notify()

    def runs(self, limit: int = 5) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM squareoff_runs ORDER BY id DESC LIMIT ?", (limit,))
        return [{**dict(r), "actions": json.loads(r["actions"])} for r in rows]
