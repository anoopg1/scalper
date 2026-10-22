"""Index constituent lists from the official niftyindices.com CSVs.

The list of indices and their CSV URLs lives in config/indices.toml.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests

REQUIRED_COLUMNS = ("Company Name", "Industry", "Symbol", "Series", "ISIN Code")
# niftyindices.com refuses requests without a browser-like User-Agent.
USER_AGENT = "Mozilla/5.0 (kite-scalp constituent refresh)"
FETCH_TIMEOUT_S = 20


class ConstituentsError(ValueError):
    pass


@dataclass(frozen=True)
class IndexSource:
    name: str
    kite_symbol: str
    csv_url: str


@dataclass(frozen=True)
class IndexConfig:
    sources: tuple[IndexSource, ...]
    refresh_days: int


@dataclass(frozen=True)
class Constituent:
    symbol: str
    company: str
    industry: str
    series: str
    isin: str


def load_index_config(path: Path) -> IndexConfig:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConstituentsError(f"cannot read {path}: {exc}") from exc

    refresh_days = raw.get("refresh_days", 7)
    if not isinstance(refresh_days, int) or refresh_days < 1:
        raise ConstituentsError("refresh_days must be a whole number >= 1")

    sources: list[IndexSource] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw.get("index", []), start=1):
        try:
            src = IndexSource(
                name=str(entry["name"]).strip(),
                kite_symbol=str(entry["kite_symbol"]).strip(),
                csv_url=str(entry["csv_url"]).strip(),
            )
        except KeyError as exc:
            raise ConstituentsError(f"[[index]] #{i} is missing {exc.args[0]}") from exc
        if not (src.name and src.kite_symbol and src.csv_url.startswith("https://")):
            raise ConstituentsError(f"[[index]] #{i} needs name, kite_symbol and an https csv_url")
        if src.kite_symbol in seen:
            raise ConstituentsError(f"duplicate kite_symbol {src.kite_symbol!r}")
        seen.add(src.kite_symbol)
        sources.append(src)
    return IndexConfig(tuple(sources), refresh_days)


def parse_constituents_csv(text: str) -> list[Constituent]:
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        # A wrong URL returns an HTML page with status 200, so this is the real check.
        start = text.lstrip()[:30].replace("\n", " ")
        raise ConstituentsError(f"not a constituent CSV (missing {missing}; starts {start!r})")
    reader.fieldnames = header

    rows: list[Constituent] = []
    for rec in reader:
        symbol = (rec.get("Symbol") or "").strip().upper()
        if not symbol:
            continue
        rows.append(Constituent(
            symbol=symbol,
            company=(rec.get("Company Name") or "").strip(),
            industry=(rec.get("Industry") or "").strip(),
            series=(rec.get("Series") or "").strip(),
            isin=(rec.get("ISIN Code") or "").strip(),
        ))
    if not rows:
        raise ConstituentsError("constituent CSV has no rows")
    return rows


def fetch_csv(url: str) -> str:
    """Blocking download. Run in a worker thread."""
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=FETCH_TIMEOUT_S)
    resp.raise_for_status()
    return resp.content.decode("utf-8-sig", errors="replace")


# ---------------------------------------------------------------- storage


def store(conn: sqlite3.Connection, index_symbol: str, rows: list[Constituent],
          fetched_at: datetime) -> None:
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM index_constituents WHERE index_symbol = ?", (index_symbol,))
        conn.executemany(
            "INSERT OR REPLACE INTO index_constituents(index_symbol, symbol, company, industry,"
            " series, isin, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(index_symbol, r.symbol, r.company, r.industry, r.series, r.isin, n)
             for n, r in enumerate(rows)],
        )
        conn.execute(
            "INSERT INTO index_fetch(index_symbol, fetched_at, row_count, last_error, last_error_at)"
            " VALUES (?, ?, ?, NULL, NULL) ON CONFLICT(index_symbol) DO UPDATE SET"
            " fetched_at = excluded.fetched_at, row_count = excluded.row_count,"
            " last_error = NULL, last_error_at = NULL",
            (index_symbol, fetched_at.isoformat(), len(rows)),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def record_error(conn: sqlite3.Connection, index_symbol: str, message: str, at: datetime) -> None:
    """Keep the previous constituents; just note the failure."""
    conn.execute(
        "INSERT INTO index_fetch(index_symbol, last_error, last_error_at) VALUES (?, ?, ?)"
        " ON CONFLICT(index_symbol) DO UPDATE SET last_error = excluded.last_error,"
        " last_error_at = excluded.last_error_at",
        (index_symbol, message, at.isoformat()),
    )


def last_fetched(conn: sqlite3.Connection, index_symbol: str) -> datetime | None:
    row = conn.execute(
        "SELECT fetched_at FROM index_fetch WHERE index_symbol = ?", (index_symbol,)
    ).fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def indices_view(conn: sqlite3.Connection, config: IndexConfig) -> list[dict[str, object]]:
    """Configured indices with their Kite tokens and constituents, in config order."""
    out: list[dict[str, object]] = []
    for src in config.sources:
        idx = conn.execute(
            "SELECT instrument_token FROM instruments WHERE exchange = 'NSE' AND tradingsymbol = ?",
            (src.kite_symbol,),
        ).fetchone()
        fetch = conn.execute(
            "SELECT * FROM index_fetch WHERE index_symbol = ?", (src.kite_symbol,)
        ).fetchone()
        members = conn.execute(
            "SELECT c.symbol, c.company, c.industry, i.instrument_token, i.tick_size, i.lot_size"
            " FROM index_constituents c LEFT JOIN instruments i"
            " ON i.exchange = 'NSE' AND i.tradingsymbol = c.symbol"
            " WHERE c.index_symbol = ? ORDER BY c.symbol",
            (src.kite_symbol,),
        ).fetchall()
        out.append({
            "name": src.name,
            "kite_symbol": src.kite_symbol,
            "key": f"NSE:{src.kite_symbol}",
            "instrument_token": idx[0] if idx else None,
            "source": src.csv_url,
            "fetched_at": fetch["fetched_at"] if fetch else None,
            "error": fetch["last_error"] if fetch else None,
            "constituents": [
                {
                    "symbol": m["symbol"],
                    "key": f"NSE:{m['symbol']}",
                    "company": m["company"],
                    "industry": m["industry"],
                    "instrument_token": m["instrument_token"],  # None if Kite has no match
                    "tick_size": m["tick_size"],
                    "lot_size": m["lot_size"],
                }
                for m in members
            ],
        })
    return out


def subscribed_tokens(conn: sqlite3.Connection, config: IndexConfig) -> set[int]:
    """Kite tokens of every configured index and every constituent."""
    symbols = [s.kite_symbol for s in config.sources]
    if not symbols:
        return set()
    marks = ",".join("?" * len(symbols))
    rows = conn.execute(
        f"SELECT instrument_token FROM instruments WHERE exchange = 'NSE' AND tradingsymbol IN ({marks})"
        f" UNION SELECT i.instrument_token FROM index_constituents c JOIN instruments i"
        f" ON i.exchange = 'NSE' AND i.tradingsymbol = c.symbol WHERE c.index_symbol IN ({marks})",
        symbols + symbols,
    )
    return {r[0] for r in rows}
