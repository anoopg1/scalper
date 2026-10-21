import sqlite3

import pytest

from kite_scalp.db import MIGRATIONS, migrate, open_db, schema_version

TABLES = {"kite_session", "instruments", "watchlists", "watchlist_items", "events",
          "trades", "orders", "audit_log"}


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_migrate_creates_schema_and_is_idempotent():
    conn = open_db(":memory:")
    assert schema_version(conn) == len(MIGRATIONS)
    assert TABLES <= tables(conn)
    assert migrate(conn) == len(MIGRATIONS)


def test_state_survives_reopen(tmp_path):
    path = tmp_path / "s.sqlite3"
    conn = open_db(path)
    conn.execute("INSERT INTO watchlists(name, created_at) VALUES ('Morning', 'now')")
    conn.close()
    conn = open_db(path)
    assert conn.execute("SELECT name FROM watchlists").fetchone()["name"] == "Morning"


def test_deleting_watchlist_cascades_items():
    conn = open_db(":memory:")
    conn.execute("INSERT INTO watchlists(id, name, created_at) VALUES (1, 'W', 'now')")
    conn.execute("INSERT INTO watchlist_items(watchlist_id, instrument_token, exchange,"
                 " tradingsymbol) VALUES (1, 738561, 'NSE', 'RELIANCE')")
    conn.execute("DELETE FROM watchlists WHERE id = 1")
    assert conn.execute("SELECT COUNT(*) FROM watchlist_items").fetchone()[0] == 0


def test_side_constraint():
    conn = open_db(":memory:")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO events(instrument_token, exchange, tradingsymbol, side, limit_price,"
            " sizing_mode, target_pct, sl_pct, tick_size, lot_size, created_at, updated_at)"
            " VALUES (1, 'NSE', 'X', 'UP', '100', 'MANUAL', '0.5', '0.3', '0.05', 1, 'n', 'n')"
        )


def test_newer_schema_is_refused():
    conn = open_db(":memory:")
    conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    with pytest.raises(RuntimeError):
        migrate(conn)
