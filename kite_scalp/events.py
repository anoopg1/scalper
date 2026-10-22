"""Event Page rows: planned entries that have not been placed yet.

Rows can be modified (limit price, target %, SL %) until Buy/Sell is clicked;
after that the trade is frozen (rule 9). Remove deletes only the row (rule 11).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal
from typing import Any

from . import instruments as inst
from .pricing import (
    DEFAULT_SL_PCT,
    DEFAULT_TARGET_PCT,
    LEVERAGE,
    PricingError,
    Side,
    auto_quantity,
    exit_prices,
    is_on_tick,
    to_decimal,
    validate_manual_quantity,
)

# Phase 1 trades NSE equities and NFO futures. Options are disabled (decision 2026-10-22).
TRADABLE = {("NSE", "EQ"), ("NFO", "FUT")}
MAX_PCT = Decimal(10)
MAX_CAPITAL = Decimal(100_000_000)


class EventError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def tradable_instrument(conn: sqlite3.Connection, exchange: str, tradingsymbol: str) -> inst.Instrument:
    i = inst.get(conn, exchange.strip().upper(), tradingsymbol.strip().upper())
    if i is None:
        raise EventError(f"unknown instrument {exchange}:{tradingsymbol}", 404)
    if i.instrument_type in ("CE", "PE"):
        raise EventError("Options are disabled in Phase 1")
    if i.is_index or (i.exchange, i.instrument_type) not in TRADABLE:
        raise EventError(f"{i.key} cannot be traded here (NSE stocks and NFO futures only)")
    return i


def _pct(value: Any, name: str, default: Decimal) -> Decimal:
    if value in (None, ""):
        return default
    try:
        d = to_decimal(value, name)
    except PricingError as exc:
        raise EventError(str(exc)) from exc
    if not 0 < d <= MAX_PCT:
        raise EventError(f"{name} must be between 0 and {MAX_PCT}")
    return d


def _limit(value: Any, tick: Decimal) -> Decimal:
    try:
        d = to_decimal(value, "limit price")
    except PricingError as exc:
        raise EventError(str(exc)) from exc
    if d <= 0:
        raise EventError("limit price must be > 0")
    if not is_on_tick(d, tick):
        raise EventError(f"limit price must be a multiple of the tick size {tick}")
    return d


def compute(*, side: str, limit_price: Decimal, sizing_mode: str, quantity: int | None,
            capital: Decimal | None, target_pct: Decimal, sl_pct: Decimal, tick_size: Decimal,
            lot_size: int) -> dict[str, Any]:
    """Quantity, exposure and preview exit prices (from the limit price)."""
    qty = auto_quantity(capital, limit_price, lot_size) if sizing_mode == "AUTO" else int(quantity or 0)
    problem = None
    if qty <= 0:
        problem = "Capital buys less than one lot at this price" if sizing_mode == "AUTO" else "Quantity is 0"
    prices = exit_prices(Side(side), limit_price, target_pct, sl_pct, tick_size)
    exposure = Decimal(qty) * limit_price
    return {
        "quantity": qty,
        "lots": qty // lot_size if lot_size else qty,
        "exposure": str(exposure),
        "capital_used": str(exposure / LEVERAGE),
        "target_price": str(prices.target),
        "sl_trigger": str(prices.sl_trigger),
        "sl_limit": str(prices.sl_limit),
        "problem": problem,
    }


def validate(conn: sqlite3.Connection, body: dict[str, Any]) -> dict[str, Any]:
    """Validate a full add-form body. Returns normalized fields (not yet saved)."""
    i = tradable_instrument(conn, str(body.get("exchange", "")), str(body.get("tradingsymbol", "")))
    side = str(body.get("side", "")).upper()
    if side not in (Side.LONG.value, Side.SHORT.value):
        raise EventError("side must be LONG or SHORT")
    mode = str(body.get("sizing_mode", "")).upper()
    if mode not in ("MANUAL", "AUTO"):
        raise EventError("sizing mode must be MANUAL or AUTO")
    limit = _limit(body.get("limit_price"), i.tick_size)
    quantity: int | None = None
    capital: Decimal | None = None
    if mode == "MANUAL":
        q = body.get("quantity")
        try:
            quantity = validate_manual_quantity(int(q) if q not in (None, "") else 0, i.lot_size)
        except (PricingError, ValueError, TypeError) as exc:
            raise EventError(str(exc) if isinstance(exc, PricingError) else "quantity must be a whole number") from exc
    else:
        try:
            capital = to_decimal(body.get("capital"), "capital")
        except PricingError as exc:
            raise EventError(str(exc)) from exc
        if not 0 < capital <= MAX_CAPITAL:
            raise EventError("capital must be greater than 0")
    fields = {
        "instrument_token": i.instrument_token, "exchange": i.exchange, "tradingsymbol": i.tradingsymbol,
        "side": side, "limit_price": limit, "sizing_mode": mode, "quantity": quantity, "capital": capital,
        "target_pct": _pct(body.get("target_pct"), "target %", DEFAULT_TARGET_PCT),
        "sl_pct": _pct(body.get("sl_pct"), "stop-loss %", DEFAULT_SL_PCT),
        "tick_size": i.tick_size, "lot_size": i.lot_size,
    }
    try:
        fields["computed"] = compute(**{k: fields[k] for k in (
            "side", "limit_price", "sizing_mode", "quantity", "capital", "target_pct", "sl_pct",
            "tick_size", "lot_size")})
    except PricingError as exc:
        raise EventError(str(exc)) from exc
    return fields


def create(conn: sqlite3.Connection, body: dict[str, Any], now: datetime) -> int:
    f = validate(conn, body)
    ts = now.isoformat()
    cur = conn.execute(
        "INSERT INTO events(instrument_token, exchange, tradingsymbol, side, limit_price, sizing_mode,"
        " quantity, capital, target_pct, sl_pct, tick_size, lot_size, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f["instrument_token"], f["exchange"], f["tradingsymbol"], f["side"], str(f["limit_price"]),
         f["sizing_mode"], f["quantity"], str(f["capital"]) if f["capital"] is not None else None,
         str(f["target_pct"]), str(f["sl_pct"]), str(f["tick_size"]), f["lot_size"], ts, ts),
    )
    return int(cur.lastrowid)


def modify(conn: sqlite3.Connection, event_id: int, body: dict[str, Any], now: datetime) -> None:
    """Modify limit price, target % and/or SL % (the only editable fields)."""
    row = _row(conn, event_id)
    extra = set(body) - {"limit_price", "target_pct", "sl_pct"}
    if extra:
        raise EventError(f"only limit price, target % and stop-loss % can be modified (got {sorted(extra)})")
    tick = Decimal(row["tick_size"])
    limit = _limit(body["limit_price"], tick) if body.get("limit_price") not in (None, "") else Decimal(row["limit_price"])
    target = _pct(body.get("target_pct"), "target %", Decimal(row["target_pct"]))
    sl = _pct(body.get("sl_pct"), "stop-loss %", Decimal(row["sl_pct"]))
    try:
        exit_prices(Side(row["side"]), limit, target, sl, tick)
    except PricingError as exc:
        raise EventError(str(exc)) from exc
    conn.execute(
        "UPDATE events SET limit_price = ?, target_pct = ?, sl_pct = ?, updated_at = ? WHERE id = ?",
        (str(limit), str(target), str(sl), now.isoformat(), event_id),
    )


def delete(conn: sqlite3.Connection, event_id: int) -> None:
    """Remove the row only. Cancels nothing; the watchlist is untouched (rule 11)."""
    _row(conn, event_id)
    conn.execute("DELETE FROM events WHERE id = ?", (event_id,))


def _row(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise EventError("event row not found", 404)
    return row


def get(conn: sqlite3.Connection, event_id: int) -> dict[str, Any]:
    return _view(_row(conn, event_id))


def list_all(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_view(r) for r in conn.execute("SELECT * FROM events ORDER BY id")]


def _view(r: sqlite3.Row) -> dict[str, Any]:
    fields = {
        "side": r["side"], "limit_price": Decimal(r["limit_price"]), "sizing_mode": r["sizing_mode"],
        "quantity": r["quantity"], "capital": Decimal(r["capital"]) if r["capital"] else None,
        "target_pct": Decimal(r["target_pct"]), "sl_pct": Decimal(r["sl_pct"]),
        "tick_size": Decimal(r["tick_size"]), "lot_size": r["lot_size"],
    }
    try:
        computed = compute(**fields)
    except PricingError as exc:
        computed = {"quantity": 0, "problem": str(exc)}
    return {
        "id": r["id"], "instrument_token": r["instrument_token"], "exchange": r["exchange"],
        "tradingsymbol": r["tradingsymbol"], "key": f"{r['exchange']}:{r['tradingsymbol']}",
        "side": r["side"], "limit_price": r["limit_price"], "sizing_mode": r["sizing_mode"],
        "manual_quantity": r["quantity"], "capital": r["capital"], "target_pct": r["target_pct"],
        "sl_pct": r["sl_pct"], "tick_size": r["tick_size"], "lot_size": r["lot_size"],
        "created_at": r["created_at"], **computed,
    }


def margin_params(ev: dict[str, Any]) -> list[dict[str, Any]]:
    """Kite order_margins request for this row's entry (calculation only; places nothing)."""
    return [{
        "exchange": ev["exchange"], "tradingsymbol": ev["tradingsymbol"],
        "transaction_type": "BUY" if ev["side"] == Side.LONG.value else "SELL",
        "variety": "regular", "product": "MIS", "order_type": "LIMIT",
        "quantity": ev["quantity"], "price": float(ev["limit_price"]), "trigger_price": 0,
    }]
