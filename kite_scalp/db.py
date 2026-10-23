"""SQLite schema and connection helpers.

Prices are stored as TEXT holding a Decimal string, so nothing is lost to float
rounding. Timestamps are ISO-8601 strings with offset.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# Append new migrations; never edit an applied one.
MIGRATIONS: list[str] = [
    # 1: initial Phase 1 schema
    """
    CREATE TABLE kite_session (
        id            INTEGER PRIMARY KEY CHECK (id = 1),
        user_id       TEXT NOT NULL,
        access_token  TEXT NOT NULL,
        login_time    TEXT NOT NULL,
        expires_at    TEXT NOT NULL          -- 06:00 IST the next day
    );

    CREATE TABLE instruments (
        instrument_token  INTEGER PRIMARY KEY,
        exchange          TEXT NOT NULL,
        tradingsymbol     TEXT NOT NULL,
        name              TEXT,
        segment           TEXT,
        instrument_type   TEXT,
        expiry            TEXT,
        strike            TEXT,
        tick_size         TEXT NOT NULL,
        lot_size          INTEGER NOT NULL,
        fetched_on        TEXT NOT NULL,
        UNIQUE (exchange, tradingsymbol)
    );

    CREATE TABLE watchlists (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        created_at  TEXT NOT NULL
    );

    CREATE TABLE watchlist_items (
        id                INTEGER PRIMARY KEY,
        watchlist_id      INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
        instrument_token  INTEGER NOT NULL,
        exchange          TEXT NOT NULL,
        tradingsymbol     TEXT NOT NULL,
        sort_order        INTEGER NOT NULL DEFAULT 0,
        UNIQUE (watchlist_id, instrument_token)
    );

    -- Rows on the Event Page. Deleted by Remove; nothing else references them.
    CREATE TABLE events (
        id                INTEGER PRIMARY KEY,
        instrument_token  INTEGER NOT NULL,
        exchange          TEXT NOT NULL,
        tradingsymbol     TEXT NOT NULL,
        side              TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
        limit_price       TEXT NOT NULL,
        sizing_mode       TEXT NOT NULL CHECK (sizing_mode IN ('MANUAL', 'AUTO')),
        quantity          INTEGER,               -- units; set in MANUAL, derived in AUTO
        capital           TEXT,                  -- AUTO only
        target_pct        TEXT NOT NULL,
        sl_pct            TEXT NOT NULL,
        tick_size         TEXT NOT NULL,
        lot_size          INTEGER NOT NULL,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL
    );

    -- Rows on the Position Page: one per Buy/Sell click. Parameters are
    -- frozen copies of the event row at click time (rule 9: no modification).
    CREATE TABLE trades (
        id                INTEGER PRIMARY KEY,
        instrument_token  INTEGER NOT NULL,
        exchange          TEXT NOT NULL,
        tradingsymbol     TEXT NOT NULL,
        side              TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
        limit_price       TEXT NOT NULL,
        quantity          INTEGER NOT NULL,
        target_pct        TEXT NOT NULL,
        sl_pct            TEXT NOT NULL,
        tick_size         TEXT NOT NULL,
        lot_size          INTEGER NOT NULL,
        status            TEXT NOT NULL,
        filled_quantity   INTEGER NOT NULL DEFAULT 0,
        average_price     TEXT,
        exited_quantity   INTEGER NOT NULL DEFAULT 0,
        flag              TEXT,                  -- e.g. OVER_CLOSED, UNPROTECTED, MISMATCH
        dry_run           INTEGER NOT NULL,
        created_at        TEXT NOT NULL,
        entry_time        TEXT,                  -- first fill
        closed_at         TEXT,
        updated_at        TEXT NOT NULL
    );
    CREATE INDEX trades_status ON trades(status);

    -- Every order this program placed, mirrored from Kite order updates.
    CREATE TABLE orders (
        order_id          TEXT PRIMARY KEY,
        trade_id          INTEGER REFERENCES trades(id),
        role              TEXT NOT NULL CHECK (role IN ('ENTRY', 'TARGET', 'STOPLOSS', 'EXIT')),
        transaction_type  TEXT NOT NULL CHECK (transaction_type IN ('BUY', 'SELL')),
        order_type        TEXT NOT NULL,
        quantity          INTEGER NOT NULL,
        price             TEXT,
        trigger_price     TEXT,
        status            TEXT NOT NULL,
        filled_quantity   INTEGER NOT NULL DEFAULT 0,
        average_price     TEXT,
        status_message    TEXT,
        tag               TEXT,
        dry_run           INTEGER NOT NULL,
        placed_at         TEXT NOT NULL,
        updated_at        TEXT NOT NULL
    );
    CREATE INDEX orders_trade ON orders(trade_id);

    -- Append-only log of actions shown in the UI (kill switch, square-off, flags).
    CREATE TABLE audit_log (
        id        INTEGER PRIMARY KEY,
        ts        TEXT NOT NULL,
        kind      TEXT NOT NULL,
        trade_id  INTEGER,
        order_id  TEXT,
        message   TEXT NOT NULL,
        payload   TEXT                       -- JSON
    );
    CREATE INDEX audit_ts ON audit_log(ts);
    """,
    # 2: index constituents (source: config/indices.toml -> niftyindices.com CSVs)
    """
    CREATE TABLE index_constituents (
        index_symbol  TEXT NOT NULL,             -- Kite tradingsymbol of the index
        symbol        TEXT NOT NULL,             -- NSE symbol of the member stock
        company       TEXT,
        industry      TEXT,
        series        TEXT,
        isin          TEXT,
        sort_order    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (index_symbol, symbol)
    );

    CREATE TABLE index_fetch (
        index_symbol   TEXT PRIMARY KEY,
        fetched_at     TEXT,                     -- last successful download
        row_count      INTEGER,
        last_error     TEXT,                     -- cleared on success
        last_error_at  TEXT
    );
    """,
    # 3: exit prices frozen at first fill; DRY_RUN simulated order book
    """
    ALTER TABLE trades ADD COLUMN target_price TEXT;
    ALTER TABLE trades ADD COLUMN sl_trigger TEXT;
    ALTER TABLE trades ADD COLUMN sl_limit TEXT;
    ALTER TABLE trades ADD COLUMN realized_pnl TEXT;

    ALTER TABLE orders ADD COLUMN instrument_token INTEGER;
    ALTER TABLE orders ADD COLUMN exchange TEXT;
    ALTER TABLE orders ADD COLUMN tradingsymbol TEXT;
    -- 1 when this program asked for the cancel; a cancel we did not ask for flags the trade
    ALTER TABLE orders ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0;

    -- Simulated broker state so DRY_RUN survives a restart. One JSON row per order.
    CREATE TABLE sim_orders (
        order_id  TEXT PRIMARY KEY,
        data      TEXT NOT NULL
    );
    """,
    # 4: kill switch / auto square-off
    """
    -- Small persistent flags, e.g. the trading halt and the last auto square-off date.
    CREATE TABLE app_state (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );

    CREATE TABLE squareoff_runs (
        id           INTEGER PRIMARY KEY,
        kind         TEXT NOT NULL CHECK (kind IN ('KILL', 'AUTO')),
        started_at   TEXT NOT NULL,
        finished_at  TEXT,
        status       TEXT NOT NULL,          -- RUNNING, DONE, INCOMPLETE, FAILED
        actions      TEXT NOT NULL,          -- JSON list of per-order actions and their status
        message      TEXT
    );
    """,
    # 5: trade journal (append-only events; notes and tags are the only editable fields)
    """
    CREATE TABLE journal (
        trade_id       INTEGER PRIMARY KEY REFERENCES trades(id),
        created_at     TEXT NOT NULL,
        exchange       TEXT NOT NULL,
        tradingsymbol  TEXT NOT NULL,
        side           TEXT NOT NULL,
        dry_run        INTEGER NOT NULL,
        notes          TEXT NOT NULL DEFAULT '',
        tags           TEXT NOT NULL DEFAULT '[]'      -- JSON list
    );

    CREATE TABLE journal_events (
        id        INTEGER PRIMARY KEY,
        trade_id  INTEGER NOT NULL REFERENCES journal(trade_id),
        ts        TEXT NOT NULL,
        kind      TEXT NOT NULL,
        data      TEXT NOT NULL                        -- JSON
    );
    CREATE INDEX journal_events_trade ON journal_events(trade_id, id);

    CREATE TRIGGER journal_events_no_update BEFORE UPDATE ON journal_events
    BEGIN SELECT RAISE(ABORT, 'journal events are append-only'); END;
    CREATE TRIGGER journal_events_no_delete BEFORE DELETE ON journal_events
    BEGIN SELECT RAISE(ABORT, 'journal events are append-only'); END;
    CREATE TRIGGER journal_fixed_fields BEFORE UPDATE OF trade_id, created_at, exchange, tradingsymbol, side, dry_run
    ON journal BEGIN SELECT RAISE(ABORT, 'only notes and tags can be edited'); END;
    """,
    # 6: screener (cached historical candles, saved screens)
    """
    CREATE TABLE candles (
        instrument_token  INTEGER NOT NULL,
        interval          TEXT NOT NULL,
        ts                TEXT NOT NULL,             -- candle start, ISO with offset
        open              REAL NOT NULL,
        high              REAL NOT NULL,
        low               REAL NOT NULL,
        close             REAL NOT NULL,
        volume            INTEGER NOT NULL,
        oi                INTEGER,
        PRIMARY KEY (instrument_token, interval, ts)
    );

    CREATE TABLE candle_fetch (
        instrument_token  INTEGER NOT NULL,
        interval          TEXT NOT NULL,
        fetched_at        TEXT NOT NULL,
        PRIMARY KEY (instrument_token, interval)
    );

    CREATE TABLE screens (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        config      TEXT NOT NULL,                   -- JSON
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    );
    """,
]


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # autocommit; use explicit BEGIN
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")  # state must survive a crash
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Returns the resulting schema version."""
    current = schema_version(conn)
    if current > len(MIGRATIONS):
        raise RuntimeError(
            f"Database schema v{current} is newer than this program (v{len(MIGRATIONS)})"
        )
    for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        try:
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return schema_version(conn)


def open_db(path: Path | str) -> sqlite3.Connection:
    conn = connect(path)
    migrate(conn)
    return conn
