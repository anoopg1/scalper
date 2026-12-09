"""Keep-awake, single instance, suspend detection, backups, permissions, pruning (2026-12-09 audit)."""

import os
import sqlite3
import stat
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import maintenance
from kite_scalp.broker import BrokerError, LiveBroker
from kite_scalp.db import open_db
from kite_scalp.kite_client import KiteGateway
from kite_scalp.system import AlreadyRunning, InstanceLock, SuspendMonitor
from tests.fakes import FakeKite

IST = ZoneInfo("Asia/Kolkata")


def test_second_copy_is_refused(tmp_path):
    a, b = InstanceLock(tmp_path / "db.sqlite3"), InstanceLock(tmp_path / "db.sqlite3")
    a.acquire()
    with pytest.raises(AlreadyRunning, match="already running"):
        b.acquire()
    a.release()
    b.acquire()          # free again once the first copy stops
    b.release()


def test_different_databases_do_not_block_each_other(tmp_path):
    a, b = InstanceLock(tmp_path / "x" / "db.sqlite3"), InstanceLock(tmp_path / "y" / "db.sqlite3")
    a.acquire(); b.acquire()
    a.release(); b.release()


def test_suspend_detection():
    clock = {"t": 1000.0}
    m = SuspendMonitor(interval_s=5, threshold_s=60, wall=lambda: clock["t"])
    clock["t"] += 5.2
    assert m.tick() is None                       # normal tick
    clock["t"] += 3 * 3600                        # laptop slept for three hours
    start, end = m.tick()
    assert end - start == pytest.approx(3 * 3600 - 5)
    clock["t"] += 5
    assert m.tick() is None


def test_prune_candles(tmp_path):
    conn = open_db(tmp_path / "db.sqlite3")
    now = datetime(2026, 12, 9, 10, 0, tzinfo=IST)
    rows = [(1, "5minute", (now - timedelta(days=d)).isoformat()) for d in (1, 30)] + \
           [(1, "day", (now - timedelta(days=d)).isoformat()) for d in (30, 400)]
    conn.executemany("INSERT INTO candles VALUES (?, ?, ?, 1, 1, 1, 1, 1, NULL)", rows)
    assert maintenance.prune_candles(conn, now) == 2
    assert conn.execute("SELECT COUNT(*) FROM candles").fetchone()[0] == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_secret_files_become_owner_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text("API_SECRET=x")
    env.chmod(0o644)
    db = tmp_path / "data" / "db.sqlite3"
    db.parent.mkdir()
    db.write_text("")
    maintenance.secure_all(tmp_path, db)
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700


async def test_live_order_without_price_is_a_clean_error():
    g = KiteGateway("k", "s", now=lambda: datetime.now(IST), kite_factory=FakeKite)
    g.set_access_token("t")
    b = LiveBroker(g, lambda: datetime.now(IST))
    with pytest.raises(BrokerError, match="LIMIT needs price"):
        await b.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="BUY",
                            quantity=1, order_type="LIMIT")
    with pytest.raises(BrokerError, match="trigger_price"):
        await b.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="SELL",
                            quantity=1, order_type="SL", price=D("1"))
    assert [n for n, _ in g._kite.calls if n == "place_order"] == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PID check")
def test_lock_also_refuses_when_os_lock_is_not_enforced(tmp_path):
    """On shared/network folders the OS lock can be ignored; the PID in the lock file still stops a second copy."""
    import subprocess
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "kite_scalp"])
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lockfile = tmp_path / "db.lock"
        lockfile.write_text(str(live.pid))               # as if a copy were running, without an OS lock
        with pytest.raises(AlreadyRunning):
            InstanceLock(tmp_path / "db.sqlite3").acquire()
        lockfile.write_text(str(unrelated.pid))          # stale PID reused by another program
        a = InstanceLock(tmp_path / "db.sqlite3"); a.acquire(); a.release()
        live.kill(); live.wait()
        lockfile.write_text(str(live.pid))               # crashed copy: dead PID
        b = InstanceLock(tmp_path / "db.sqlite3"); b.acquire()
        assert lockfile.read_text() == str(os.getpid())
        b.release()
    finally:
        for p in (live, unrelated):
            p.kill()
