"""Housekeeping: private file permissions and candle pruning (backups: see cloudsync)."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

INTRADAY_KEEP_DAYS = 10   # EMA/RSI need a few sessions of intraday candles
DAILY_KEEP_DAYS = 200     # average volume needs at most 60 sessions


def prune_candles(conn: sqlite3.Connection, now: datetime) -> int:
    intraday_cut = (now - timedelta(days=INTRADAY_KEEP_DAYS)).isoformat()
    daily_cut = (now - timedelta(days=DAILY_KEEP_DAYS)).isoformat()
    n = conn.execute("DELETE FROM candles WHERE interval != 'day' AND ts < ?", (intraday_cut,)).rowcount
    n += conn.execute("DELETE FROM candles WHERE interval = 'day' AND ts < ?", (daily_cut,)).rowcount
    if n:
        log.info("pruned %d old candles", n)
    return n


def secure(path: Path) -> None:
    """Owner-only access to files holding secrets (.env: API secret; database: today's token).
    No-op on Windows, where per-user profile folders already restrict access."""
    if sys.platform == "win32" or not path.exists():
        return
    try:
        if path.stat().st_uid != os.getuid():
            return
        mode = stat.S_IRWXU if path.is_dir() else stat.S_IRUSR | stat.S_IWUSR
        if stat.S_IMODE(path.stat().st_mode) != mode:
            path.chmod(mode)
    except OSError as exc:
        log.warning("could not restrict permissions on %s: %s", path, exc)


def secure_all(project_root: Path, db_path: Path) -> None:
    for p in (project_root / ".env", db_path.parent, db_path,
              db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
        secure(p)


def daily(conn: sqlite3.Connection, db_path: Path, project_root: Path, now: datetime) -> None:
    """Permissions and pruning. Backups are made by cloudsync (local and off-computer)."""
    secure_all(project_root, db_path)
    prune_candles(conn, now)
