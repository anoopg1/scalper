"""Trade journal.

A journal record is created when Buy/Sell is clicked. Every state change is
appended to journal_events (database triggers forbid UPDATE and DELETE there).
All summary fields are derived from those events by summarize(); only notes
and tags are editable.

Event kinds and data:
  PLACED          order_id, side, quantity, limit_price, target_pct, sl_pct
  ENTRY_FILL      order_id, qty, price, filled, of
  ENTRY_CANCELLED order_id, unfilled
  ENTRY_REJECTED  order_id, message
  LEG_PLACED      order_id, role, quantity, price, trigger
  LEG_RESIZED     order_id, role, quantity
  LEG_FILL        order_id, role, txn, qty, price
  LEG_CANCELLED   order_id, role, by_app
  LEG_REJECTED    order_id, role, message
  EXIT_PLACED     order_id, reason (KILL | AUTO | MANUAL), txn, quantity
  EXIT_FILL       order_id, reason, txn, qty, price
  FLAG            flag, message
  PROTECTION      message            (protection not confirmed)
  STATUS          status
  CHARGES         total, breakdown, order_ids
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from .pricing import LEVERAGE

log = logging.getLogger(__name__)

EXIT_TYPES = ("target", "stop-loss", "manual", "auto square-off", "kill switch")
REASON_TYPE = {"KILL": "kill switch", "AUTO": "auto square-off", "MANUAL": "manual"}
ROLE_TYPE = {"TARGET": "target", "STOPLOSS": "stop-loss"}
FINAL = {"CLOSED", "CANCELLED", "REJECTED", "OVER_CLOSED"}
MAX_TAGS = 20


class JournalError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _d(v: Any) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal(0)


def plain(v: Decimal) -> str:
    """Decimal as plain text without trailing zeros: 100.0000 -> '100' (never '1E+2')."""
    return format(v.normalize(), "f")


def _money(v: Decimal | None) -> str | None:
    return None if v is None else str(v.quantize(Decimal("0.01")))


# ================================================================ summary (pure)


def summarize(record: dict[str, Any], events: list[dict[str, Any]],
              now: datetime | None = None) -> dict[str, Any]:
    """Derive every summary field of one journal record from its events."""
    side = record["side"]
    sign = 1 if side == "LONG" else -1
    exit_txn = "SELL" if sign == 1 else "BUY"
    placed_qty = limit = None
    entry_qty, entry_value = 0, Decimal(0)
    exits: list[tuple[int, Decimal, str]] = []      # (signed qty: + reduces the position, price, type)
    exit_reason: dict[str, str] = {}
    order_ids: list[str] = []
    flags: list[str] = []
    status = "PENDING"
    first_fill = last_exit = closed_at = None
    cancelled_before_fill = rejected = False
    charges = None
    breakdown = None

    def add_order(oid: Any) -> None:
        if oid and oid not in order_ids:
            order_ids.append(str(oid))

    for e in events:
        k, d, ts = e["kind"], e["data"], e["ts"]
        if k == "PLACED":
            placed_qty, limit = d["quantity"], d["limit_price"]
            add_order(d.get("order_id"))
        elif k == "ENTRY_FILL":
            entry_qty += d["qty"]
            entry_value += d["qty"] * _d(d["price"])
            first_fill = first_fill or ts
        elif k == "ENTRY_CANCELLED":
            if entry_qty == 0:
                cancelled_before_fill = True
        elif k == "ENTRY_REJECTED":
            add_order(d.get("order_id"))
            if entry_qty == 0:
                rejected = True
        elif k in ("LEG_PLACED", "EXIT_PLACED"):
            add_order(d.get("order_id"))
            if k == "EXIT_PLACED":
                exit_reason[d["order_id"]] = d["reason"]
        elif k in ("LEG_FILL", "EXIT_FILL"):
            kind = ROLE_TYPE.get(d.get("role", "")) if k == "LEG_FILL" else \
                REASON_TYPE.get(d.get("reason") or exit_reason.get(d["order_id"], ""), "manual")
            qty = d["qty"] if d.get("txn", exit_txn) == exit_txn else -d["qty"]
            exits.append((qty, _d(d["price"]), kind))
            last_exit = ts
        elif k == "FLAG":
            if d["flag"] not in flags:
                flags.append(d["flag"])
        elif k == "PROTECTION":
            if "PROTECTION_NOT_CONFIRMED" not in flags:
                flags.append("PROTECTION_NOT_CONFIRMED")
        elif k == "STATUS":
            status = d["status"]
            if status in FINAL:
                closed_at = closed_at or ts
            else:
                closed_at = None
        elif k == "CHARGES":
            charges, breakdown = _d(d["total"]), d.get("breakdown")

    leg_kinds = {kind for q, _, kind in exits if q > 0 and kind in ("target", "stop-loss")}
    if leg_kinds == {"target", "stop-loss"} and "OVER_CLOSED" in flags and "BOTH_LEGS_FILLED" not in flags:
        flags.append("BOTH_LEGS_FILLED")

    entry_avg = entry_value / entry_qty if entry_qty else None
    exited = sum(q for q, _, _ in exits)
    out_qty = sum(q for q, _, _ in exits if q > 0)
    exit_avg = (sum(q * p for q, p, _ in exits if q > 0) / out_qty) if out_qty else None
    gross = (sum(sign * (p - entry_avg) * q for q, p, _ in exits)) if entry_avg is not None and exits else (
        Decimal(0) if status in FINAL else None)
    net = (gross - charges) if gross is not None and charges is not None else gross
    capital = entry_avg * entry_qty / LEVERAGE if entry_avg is not None else None
    pnl_pct = (net / capital * 100) if net is not None and capital else None

    by_type: dict[str, int] = {}
    for q, _, kind in exits:
        if q > 0:
            by_type[kind] = by_type.get(kind, 0) + q
    if cancelled_before_fill:
        exit_type = "cancelled before fill"
    elif rejected:
        exit_type = "rejected"
    elif by_type and status in FINAL:
        exit_type = max(by_type, key=by_type.get)
    else:
        exit_type = None

    closed = status in FINAL
    end = last_exit if closed else None
    in_trade = None
    if first_fill and end:
        in_trade = int((datetime.fromisoformat(end) - datetime.fromisoformat(first_fill)).total_seconds())

    return {
        "trade_id": record["trade_id"], "dry_run": bool(record["dry_run"]),
        "created_at": record["created_at"], "exchange": record["exchange"],
        "tradingsymbol": record["tradingsymbol"], "side": side, "status": status, "closed": closed,
        "exit_type": exit_type, "exit_types": by_type,
        "quantity": placed_qty, "limit_price": limit, "filled_quantity": entry_qty,
        "exited_quantity": exited, "open_quantity": entry_qty - exited,
        "entry_price": plain(entry_avg.quantize(Decimal("0.0001"))) if entry_avg is not None else None,
        "exit_price": plain(exit_avg.quantize(Decimal("0.0001"))) if exit_avg is not None else None,
        "gross_pnl": _money(gross), "charges": _money(charges), "charges_breakdown": breakdown,
        "net_pnl": _money(net), "capital_used": _money(capital),
        "pnl_pct": str(pnl_pct.quantize(Decimal("0.01"))) if pnl_pct is not None else None,
        "opened_at": first_fill, "closed_at": closed_at, "time_in_trade_s": in_trade,
        "order_ids": order_ids, "flags": flags,
        "notes": record.get("notes", ""), "tags": json.loads(record.get("tags") or "[]"),
    }


def stats(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    """Win rate etc. over closed trades that had a fill."""
    done = [s for s in summaries if s["closed"] and s["filled_quantity"] and s["net_pnl"] is not None]
    nets = [Decimal(s["net_pnl"]) for s in done]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    by_type: dict[str, dict[str, Any]] = {}
    for s, n in zip(done, nets):
        t = by_type.setdefault(s["exit_type"] or "unknown", {"count": 0, "net_pnl": Decimal(0)})
        t["count"] += 1
        t["net_pnl"] += n
    return {
        "trades": len(summaries),
        "closed": len(done),
        "open": sum(1 for s in summaries if not s["closed"]),
        "cancelled_before_fill": sum(1 for s in summaries if s["exit_type"] == "cancelled before fill"),
        "wins": len(wins), "losses": len(losses),
        "win_rate": str((Decimal(len(wins)) / len(done) * 100).quantize(Decimal("0.1"))) if done else None,
        "avg_win": _money(sum(wins) / len(wins)) if wins else None,
        "avg_loss": _money(sum(losses) / len(losses)) if losses else None,
        "total_net_pnl": _money(sum(nets, Decimal(0))),
        "total_charges": _money(sum((Decimal(s["charges"]) for s in done if s["charges"]), Decimal(0))),
        "by_exit_type": {k: {"count": v["count"], "net_pnl": _money(v["net_pnl"])} for k, v in by_type.items()},
    }


CSV_COLUMNS = ["trade_id", "mode", "created_at", "exchange", "tradingsymbol", "side", "status", "exit_type",
               "quantity", "filled_quantity", "exited_quantity", "entry_price", "exit_price", "gross_pnl",
               "charges", "net_pnl", "capital_used", "pnl_pct", "opened_at", "closed_at", "time_in_trade_s",
               "order_ids", "flags", "tags", "notes"]


def to_csv(summaries: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for s in summaries:
        row = {**s, "mode": "DRY_RUN" if s["dry_run"] else "LIVE", "order_ids": " ".join(s["order_ids"]),
               "flags": " ".join(s["flags"]), "tags": " ".join(s["tags"])}
        w.writerow(["" if row.get(c) is None else row[c] for c in CSV_COLUMNS])
    return buf.getvalue()


# ================================================================ storage


class Journal:
    def __init__(self, conn: sqlite3.Connection, now: Callable[[], datetime]) -> None:
        self.conn = conn
        self.now = now

    def open_record(self, trade_id: int, exchange: str, tradingsymbol: str, side: str, dry_run: bool) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO journal(trade_id, created_at, exchange, tradingsymbol, side, dry_run)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (trade_id, self.now().isoformat(), exchange, tradingsymbol, side, int(dry_run)))

    def record(self, trade_id: int | None, kind: str, **data: Any) -> None:
        if trade_id is None:
            return
        if not self.conn.execute("SELECT 1 FROM journal WHERE trade_id = ?", (trade_id,)).fetchone():
            return  # trade predates the journal
        self.conn.execute("INSERT INTO journal_events(trade_id, ts, kind, data) VALUES (?, ?, ?, ?)",
                          (trade_id, self.now().isoformat(), kind, json.dumps(data, default=str)))

    def events(self, trade_id: int) -> list[dict[str, Any]]:
        return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "data": json.loads(r["data"])}
                for r in self.conn.execute(
                    "SELECT * FROM journal_events WHERE trade_id = ? ORDER BY id", (trade_id,))]

    def summary(self, trade_id: int) -> dict[str, Any]:
        rec = self.conn.execute("SELECT * FROM journal WHERE trade_id = ?", (trade_id,)).fetchone()
        if rec is None:
            raise JournalError("journal record not found", 404)
        return summarize(dict(rec), self.events(trade_id))

    def query(self, *, date_from: str | None = None, date_to: str | None = None, instrument: str | None = None,
              side: str | None = None, exit_type: str | None = None, tag: str | None = None,
              dry_run: bool | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM journal WHERE 1=1", []
        if date_from:
            sql += " AND substr(created_at, 1, 10) >= ?"
            params.append(date_from)
        if date_to:
            sql += " AND substr(created_at, 1, 10) <= ?"
            params.append(date_to)
        if instrument:
            sql += " AND tradingsymbol LIKE ?"
            params.append(f"%{instrument.strip().upper()}%")
        if side:
            sql += " AND side = ?"
            params.append(side.upper())
        if dry_run is not None:
            sql += " AND dry_run = ?"
            params.append(int(dry_run))
        out = []
        for rec in self.conn.execute(sql + " ORDER BY trade_id DESC", params).fetchall():
            s = summarize(dict(rec), self.events(rec["trade_id"]))
            if exit_type and s["exit_type"] != exit_type:
                continue
            if tag and tag.strip().lower() not in [t.lower() for t in s["tags"]]:
                continue
            out.append(s)
        return out

    def annotate(self, trade_id: int, notes: str | None = None, tags: list[str] | None = None) -> None:
        if not self.conn.execute("SELECT 1 FROM journal WHERE trade_id = ?", (trade_id,)).fetchone():
            raise JournalError("journal record not found", 404)
        if notes is not None:
            if len(notes) > 10_000:
                raise JournalError("notes are limited to 10,000 characters")
            self.conn.execute("UPDATE journal SET notes = ? WHERE trade_id = ?", (notes, trade_id))
        if tags is not None:
            clean = []
            for t in tags:
                t = " ".join(str(t).split())[:30]
                if t and t.lower() not in [c.lower() for c in clean]:
                    clean.append(t)
            if len(clean) > MAX_TAGS:
                raise JournalError(f"at most {MAX_TAGS} tags")
            self.conn.execute("UPDATE journal SET tags = ? WHERE trade_id = ?", (json.dumps(clean), trade_id))

    def all_tags(self) -> list[str]:
        tags: set[str] = set()
        for (t,) in self.conn.execute("SELECT tags FROM journal"):
            tags.update(json.loads(t))
        return sorted(tags, key=str.lower)

    # ------------------------------------------------------------ charges

    def charges_pending(self) -> list[int]:
        """Closed trades with fills and no CHARGES event yet."""
        out = []
        for (tid,) in self.conn.execute("SELECT trade_id FROM journal ORDER BY trade_id"):
            kinds = {r[0] for r in self.conn.execute(
                "SELECT kind FROM journal_events WHERE trade_id = ?", (tid,))}
            if "CHARGES" in kinds or "ENTRY_FILL" not in kinds:
                continue
            if self.summary(tid)["closed"]:
                out.append(tid)
        return out

    def contract_note_params(self, trade_id: int) -> list[dict[str, Any]]:
        """Executed orders of a trade in the shape Kite's virtual contract note expects."""
        rows = self.conn.execute(
            "SELECT * FROM orders WHERE trade_id = ? AND filled_quantity > 0 ORDER BY rowid", (trade_id,))
        return [{"order_id": r["order_id"].split("/")[0], "exchange": r["exchange"], "tradingsymbol": r["tradingsymbol"],
                 "transaction_type": r["transaction_type"], "variety": "regular", "product": "MIS",
                 "order_type": r["order_type"], "quantity": r["filled_quantity"],
                 "average_price": float(_d(r["average_price"]))} for r in rows]

    def record_charges(self, trade_id: int, note: list[dict[str, Any]]) -> None:
        total = Decimal(0)
        breakdown: dict[str, Decimal] = {}
        for item in note:
            c = item.get("charges") or {}
            total += _d(c.get("total"))
            for key in ("brokerage", "transaction_tax", "exchange_turnover_charge", "sebi_turnover_charge",
                        "stamp_duty"):
                breakdown[key] = breakdown.get(key, Decimal(0)) + _d(c.get(key))
            breakdown["gst"] = breakdown.get("gst", Decimal(0)) + _d((c.get("gst") or {}).get("total"))
        self.record(trade_id, "CHARGES", total=str(total), breakdown={k: str(v) for k, v in breakdown.items()},
                    order_ids=[i.get("order_id") for i in note])
