"""Regression tests for the 2026-12-03 audit: missing Kite session and timed-out order requests."""

from datetime import time, timedelta
from decimal import Decimal as D

import pytest

from kite_scalp.broker import BrokerError
from kite_scalp.kite_errors import ErrorKind
from kite_scalp.squareoff import SquareOff, SquareOffUnavailable
from tests.test_engine import event
from tests.test_reconcile import make


@pytest.fixture
def rig():
    r = make()
    r.engine.recover_wait_s = 0
    r.sq = SquareOff(r.conn, r.broker, r.engine, r.clock, time(15, 10), wait_timeout_s=0.5, poll_s=0.01)
    return r


def runs(rig):
    return rig.conn.execute("SELECT kind, status FROM squareoff_runs ORDER BY id").fetchall()


def audits(rig, kind):
    return rig.conn.execute("SELECT COUNT(*) FROM audit_log WHERE kind = ?", (kind,)).fetchone()[0]


def network_error():
    return BrokerError("Read timed out. (read timeout=7)", ErrorKind.NETWORK)


async def open_trade(rig, fill=100):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    if fill:
        await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], fill, "100")
    return tid


# ---------------------------------------------------------------- no Kite session (logs: 634 failed runs)

async def test_auto_squareoff_waits_for_login_instead_of_failing_repeatedly(rig):
    await open_trade(rig)
    rig.broker.ready = False                                 # LIVE, token expired at 06:00
    rig.clock.t = rig.clock.t.replace(hour=15, minute=10)
    for _ in range(50):                                      # the scheduler ticks every 5 s
        assert await rig.sq.tick() is None
    assert runs(rig) == []                                   # no failed runs recorded
    assert audits(rig, "AUTO_BLOCKED") == 1                  # one alert, not one per tick
    assert "not logged in" in rig.sq.auto_blocked() and rig.engine.halted
    rig.broker.ready = True                                  # user logs in at 15:20
    rig.clock.t = rig.clock.t.replace(minute=20)
    assert await rig.sq.tick() is not None
    assert [tuple(r) for r in runs(rig)] == [("AUTO", "DONE")]
    assert rig.sq.auto_blocked() is None
    assert all(p["quantity"] == 0 for p in await rig.broker.positions())


async def test_kill_switch_without_session_refuses_cleanly(rig):
    rig.broker.ready = False
    with pytest.raises(SquareOffUnavailable, match="Not logged in"):
        await rig.sq.run("KILL")
    assert runs(rig) == [] and rig.engine.halted is None     # no failed run, entries not blocked


async def test_protection_check_without_session_makes_no_kite_calls(rig):
    rig.broker.ready = False

    async def boom():
        raise AssertionError("Kite must not be called without a session")
    rig.broker.orders = rig.broker.positions = boom
    rig.clock.t = rig.clock.t.replace(hour=11)               # market hours: say so
    p = await rig.rec.check_protection()
    assert not p["ok"] and "not logged in" in p["issues"][0]["message"]
    rig.clock.t = rig.clock.t.replace(hour=22)               # night: nothing to protect
    assert (await rig.rec.check_protection())["ok"]


async def test_linking_failure_is_logged_once_per_distinct_error(rig, caplog):
    async def down():
        raise BrokerError("connection reset", ErrorKind.NETWORK)
    rig.broker.orders = down
    for _ in range(5):
        await rig.rec.check_protection()
    assert sum("manual exit linking failed" in r.message for r in caplog.records) == 1
    assert not any(r.exc_info for r in caplog.records)       # no tracebacks every 3 s


# ---------------------------------------------------------------- timed-out order requests

def accept_then_time_out(rig, when):
    """Kite accepts the order, but the reply never arrives (read timeout)."""
    real = rig.broker.place_order

    async def place(**kw):
        oid = await real(**kw)
        if when(kw):
            raise network_error()
        return oid
    rig.broker.place_order = place


async def test_entry_accepted_despite_timeout_is_tracked_not_rejected(rig):
    accept_then_time_out(rig, lambda kw: kw["tag"].endswith("E"))
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    t = rig.trade(tid)
    assert t["status"] == "PENDING" and t["entry"] is not None
    assert len(await rig.broker.orders()) == 1               # exactly one real order, now tracked
    await rig.fill(t["entry"]["order_id"], 100, "100")
    assert rig.live("TARGET", tid) and rig.live("STOPLOSS", tid)   # it gets its protection
    assert audits(rig, "ENTRY_RECOVERED") == 1


async def test_entry_timeout_without_order_is_rejected(rig):
    async def place(**kw):
        raise network_error()
    rig.broker.place_order = place
    with pytest.raises(Exception, match="Entry not placed"):
        await rig.engine.place_entry(event())
    assert rig.trade(1)["status"] == "REJECTED"


async def test_definite_refusal_is_not_looked_up(rig):
    looked = []
    real_orders = rig.broker.orders

    async def orders():
        looked.append(1)
        return await real_orders()
    rig.broker.orders = orders

    async def place(**kw):
        raise BrokerError("Insufficient funds", ErrorKind.ORDER)
    rig.broker.place_order = place
    with pytest.raises(Exception):
        await rig.engine.place_entry(event())
    assert looked == []


async def test_stoploss_accepted_despite_timeout_is_not_flagged_unprotected(rig):
    tid = await open_trade(rig, fill=0)
    accept_then_time_out(rig, lambda kw: kw["order_type"] == "SL")
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    assert rig.trade(tid)["flag"] is None
    assert rig.live("STOPLOSS", tid) is not None
    assert len([o for o in await rig.broker.orders() if o["order_type"] == "SL"]) == 1


async def test_squareoff_exit_timeout_is_recorded_and_not_sent_twice(rig):
    tid = await open_trade(rig)
    accept_then_time_out(rig, lambda kw: kw["order_type"] == "MARKET")
    await rig.sq.run("KILL")
    await rig.settle()
    exits = [o for o in await rig.broker.orders() if o["order_type"] == "MARKET"]
    assert len(exits) == 1                                   # recovered, not re-sent
    run = rig.sq.runs()[0]
    (ex,) = [a for a in run["actions"] if a["action"] == "exit"]
    assert run["status"] == "DONE" and ex["status"] == "filled" and "not re-sent" in ex["detail"]
    assert rig.trade(tid)["status"] == "CLOSED"              # the exit is attributed to the trade
    assert all(p["quantity"] == 0 for p in await rig.broker.positions())


async def test_startup_check_adopts_untracked_tagged_order(rig):
    tid = await open_trade(rig)
    sl = rig.live("STOPLOSS", tid)
    rig.conn.execute("DELETE FROM orders WHERE order_id = ?", (sl["order_id"],))   # lost track of it
    rep = await rig.rec.run()
    await rig.settle()
    assert [i["kind"] for i in rep["items"]] == ["ORDER_RECOVERED"] and rep["status"] == "MISMATCH"
    assert rig.live("STOPLOSS", tid)["order_id"] == sl["order_id"]
    rig.clock.t += timedelta(seconds=5)
    assert (await rig.rec.check_protection())["ok"]
