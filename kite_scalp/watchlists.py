"""Watchlist CRUD. Watchlists only hold instruments; they never trigger orders."""

from __future__ import annotations

import sqlite3
from datetime import datetime

MAX_NAME_LEN = 50


class WatchlistError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise WatchlistError("watchlist name cannot be empty")
    if len(name) > MAX_NAME_LEN:
        raise WatchlistError(f"watchlist name must be at most {MAX_NAME_LEN} characters")
    return name


def _ensure_unique(conn: sqlite3.Connection, name: str, exclude_id: int | None = None) -> None:
    row = conn.execute(
        "SELECT id FROM watchlists WHERE name = ? COLLATE NOCASE AND id IS NOT ?",
        (name, exclude_id),
    ).fetchone()
    if row:
        raise WatchlistError(f"a watchlist named {name!r} already exists", 409)


def _require(conn: sqlite3.Connection, watchlist_id: int) -> None:
    if not conn.execute("SELECT 1 FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone():
        raise WatchlistError("watchlist not found", 404)


def create(conn: sqlite3.Connection, name: str, now: datetime) -> int:
    name = _clean_name(name)
    _ensure_unique(conn, name)
    cur = conn.execute("INSERT INTO watchlists(name, created_at) VALUES (?, ?)",
                       (name, now.isoformat()))
    return int(cur.lastrowid)


def rename(conn: sqlite3.Connection, watchlist_id: int, name: str) -> None:
    _require(conn, watchlist_id)
    name = _clean_name(name)
    _ensure_unique(conn, name, exclude_id=watchlist_id)
    conn.execute("UPDATE watchlists SET name = ? WHERE id = ?", (name, watchlist_id))


def delete(conn: sqlite3.Connection, watchlist_id: int) -> None:
    _require(conn, watchlist_id)
    conn.execute("DELETE FROM watchlists WHERE id = ?", (watchlist_id,))  # items cascade


def add_item(conn: sqlite3.Connection, watchlist_id: int, exchange: str, tradingsymbol: str) -> int:
    _require(conn, watchlist_id)
    inst = conn.execute(
        "SELECT instrument_token, exchange, tradingsymbol FROM instruments"
        " WHERE exchange = ? AND tradingsymbol = ?",
        (exchange.strip().upper(), tradingsymbol.strip().upper()),
    ).fetchone()
    if inst is None:
        raise WatchlistError(f"unknown instrument {exchange}:{tradingsymbol}", 404)
    if conn.execute(
        "SELECT 1 FROM watchlist_items WHERE watchlist_id = ? AND instrument_token = ?",
        (watchlist_id, inst["instrument_token"]),
    ).fetchone():
        raise WatchlistError(f"{inst['exchange']}:{inst['tradingsymbol']} is already in this watchlist", 409)
    next_order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM watchlist_items WHERE watchlist_id = ?",
        (watchlist_id,),
    ).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO watchlist_items(watchlist_id, instrument_token, exchange, tradingsymbol, sort_order)"
        " VALUES (?, ?, ?, ?, ?)",
        (watchlist_id, inst["instrument_token"], inst["exchange"], inst["tradingsymbol"], next_order),
    )
    return int(cur.lastrowid)


def remove_item(conn: sqlite3.Connection, watchlist_id: int, item_id: int) -> None:
    cur = conn.execute("DELETE FROM watchlist_items WHERE id = ? AND watchlist_id = ?",
                       (item_id, watchlist_id))
    if cur.rowcount == 0:
        raise WatchlistError("item not found in this watchlist", 404)


def list_all(conn: sqlite3.Connection) -> list[dict[str, object]]:
    lists = conn.execute("SELECT id, name, created_at FROM watchlists ORDER BY id").fetchall()
    items = conn.execute(
        "SELECT w.id, w.watchlist_id, w.instrument_token, w.exchange, w.tradingsymbol,"
        " i.name, i.segment, i.tick_size, i.lot_size"
        " FROM watchlist_items w LEFT JOIN instruments i ON i.instrument_token = w.instrument_token"
        " ORDER BY w.watchlist_id, w.sort_order, w.id"
    ).fetchall()
    by_list: dict[int, list[dict[str, object]]] = {wl["id"]: [] for wl in lists}
    for it in items:
        by_list[it["watchlist_id"]].append({
            "id": it["id"],
            "instrument_token": it["instrument_token"],
            "exchange": it["exchange"],
            "tradingsymbol": it["tradingsymbol"],
            "key": f"{it['exchange']}:{it['tradingsymbol']}",
            "name": it["name"],
            "segment": it["segment"],
            "tick_size": it["tick_size"],
            "lot_size": it["lot_size"],
        })
    return [{"id": wl["id"], "name": wl["name"], "items": by_list[wl["id"]]} for wl in lists]


def all_tokens(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT DISTINCT instrument_token FROM watchlist_items")}
