"""Daily instrument master cache (NSE equities + indices, NFO derivatives)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from .pricing import DEFAULT_TICK

EXCHANGES = ("NSE", "NFO")


@dataclass(frozen=True)
class Instrument:
    instrument_token: int
    exchange: str
    tradingsymbol: str
    name: str | None
    segment: str | None
    instrument_type: str | None
    expiry: str | None
    strike: Decimal | None
    tick_size: Decimal
    lot_size: int

    @property
    def key(self) -> str:
        """Kite quote key, e.g. NSE:INFY."""
        return f"{self.exchange}:{self.tradingsymbol}"

    @property
    def is_index(self) -> bool:
        return self.segment == "INDICES"

    def to_dict(self) -> dict[str, object]:
        return {
            "instrument_token": self.instrument_token,
            "exchange": self.exchange,
            "tradingsymbol": self.tradingsymbol,
            "key": self.key,
            "name": self.name,
            "segment": self.segment,
            "instrument_type": self.instrument_type,
            "expiry": self.expiry,
            "strike": str(self.strike) if self.strike is not None else None,
            "tick_size": str(self.tick_size),
            "lot_size": self.lot_size,
        }


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _row(raw: dict[str, Any], fetched_on: date) -> tuple[object, ...]:
    expiry = raw.get("expiry")
    strike = _dec(raw.get("strike"))
    tick = _dec(raw.get("tick_size"))
    if tick is None or tick <= 0:
        # Kite reports 0 for indices, which are not tradable. Never used for orders.
        tick = DEFAULT_TICK
    return (
        int(raw["instrument_token"]),
        raw["exchange"],
        raw["tradingsymbol"],
        raw.get("name") or None,
        raw.get("segment") or None,
        raw.get("instrument_type") or None,
        expiry.isoformat() if hasattr(expiry, "isoformat") else (expiry or None),
        str(strike) if strike is not None else None,
        format(tick.normalize(), "f"),  # never exponent form (10 -> "10", not "1E+1")
        max(int(raw.get("lot_size") or 1), 1),
        fetched_on.isoformat(),
    )


def store_instruments(
    conn: sqlite3.Connection, exchange: str, rows: list[dict[str, Any]], fetched_on: date
) -> int:
    """Replace all cached instruments of `exchange` with `rows` in one transaction."""
    prepared = [_row(r, fetched_on) for r in rows if r.get("exchange") == exchange]
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM instruments WHERE exchange = ?", (exchange,))
        conn.executemany(
            "INSERT OR REPLACE INTO instruments(instrument_token, exchange, tradingsymbol, name,"
            " segment, instrument_type, expiry, strike, tick_size, lot_size, fetched_on)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            prepared,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(prepared)


def fetched_on(conn: sqlite3.Connection, exchange: str) -> date | None:
    row = conn.execute(
        "SELECT MIN(fetched_on) FROM instruments WHERE exchange = ?", (exchange,)
    ).fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT exchange, COUNT(*) FROM instruments GROUP BY exchange")
    return {r[0]: r[1] for r in rows}


def _from_row(row: sqlite3.Row) -> Instrument:
    return Instrument(
        instrument_token=row["instrument_token"],
        exchange=row["exchange"],
        tradingsymbol=row["tradingsymbol"],
        name=row["name"],
        segment=row["segment"],
        instrument_type=row["instrument_type"],
        expiry=row["expiry"],
        strike=_dec(row["strike"]),
        tick_size=Decimal(row["tick_size"]),
        lot_size=row["lot_size"],
    )


def get(conn: sqlite3.Connection, exchange: str, tradingsymbol: str) -> Instrument | None:
    row = conn.execute(
        "SELECT * FROM instruments WHERE exchange = ? AND tradingsymbol = ?",
        (exchange, tradingsymbol),
    ).fetchone()
    return _from_row(row) if row else None


def search(
    conn: sqlite3.Connection, query: str, exchange: str | None = None, limit: int = 20
) -> list[Instrument]:
    """Prefix match on symbol, then substring match on name. Indices and nearer expiries first."""
    q = query.strip().upper()
    if not q:
        return []
    sql = (
        "SELECT * FROM instruments WHERE (tradingsymbol LIKE ? ESCAPE '\\' OR UPPER(name) LIKE ? ESCAPE '\\')"
    )
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    params: list[object] = [f"{escaped}%", f"%{escaped}%"]
    if exchange:
        sql += " AND exchange = ?"
        params.append(exchange)
    sql += (
        " ORDER BY (tradingsymbol LIKE ? ESCAPE '\\') DESC, (segment = 'INDICES') DESC,"
        " (expiry IS NULL) DESC, expiry, tradingsymbol LIMIT ?"
    )
    params += [f"{escaped}%", limit]
    return [_from_row(r) for r in conn.execute(sql, params)]
