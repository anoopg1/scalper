"""Startup reconciliation and the protection check (red banner)."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from kite_scalp.reconcile import GRACE_S, Reconciler
from tests.test_engine import Rig, event
from tests.test_squareoff import Clock


def make(conn=None):
    r = Rig(conn)
    r.clock = Clock()
    r.broker.now = r.engine.now = r.clock
    r.rec = Reconciler(r.conn, r.broker, r.engine, r.clock)
    return r


@pytest.fixture
def rig():
    return make()


async def open_trade(rig, fill=100):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    if fill:
        await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], fill, "100")
    return tid


def kinds(report):
    return sorted(i["kind"] for i in report["items"])


async def test_clean_start_allows_entries(rig):
    assert "not run" in rig.rec.entry_block()
    rep = await rig.rec.run()
    assert rep["status"] == "OK" and rep["acknowledged"] and rig.rec.entry_block() is None


async def test_consistent_open_trade_is_ok(rig):
    await open_trade(rig)
    rep = await rig.rec.run()
    assert rep["status"] == "OK", rep


async def test_fill_while_app_was_down_is_applied_and_protected(rig):
    tid = await open_trade(rig, fill=0)
    rig.broker.on_update = None                       # app goes down
    rig.broker.sim_fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, D("99.95"))
    again = make(rig.conn)                            # restart: new broker + engine, same database
    assert again.trade(tid)["status"] == "PENDING"     # stale until reconciled
    rep = await again.rec.run()
    await again.settle()
    assert rep["updated_orders"] == 1
    t = again.trade(tid)
    assert t["status"] == "OPEN" and t["average_price"] == "99.95"
    assert again.live("TARGET", tid) and again.live("STOPLOSS", tid)   # protection placed on reconcile
    assert rep["status"] == "OK", rep


async def test_order_missing_at_broker_blocks_until_acknowledged(rig):
    tid = await open_trade(rig, fill=0)
    oid = rig.orders(tid, "ENTRY")[0]["order_id"]
    rig.conn.execute("DELETE FROM sim_orders WHERE order_id = ?", (oid,))
    again = make(rig.conn)
    rep = await again.rec.run()
    assert rep["status"] == "MISMATCH" and kinds(rep) == ["ORDER_MISSING"]
    assert "mismatch" in again.rec.entry_block()
    again.rec.acknowledge()
    assert again.rec.entry_block() is None


async def test_manual_order_and_position_are_reported(rig):
    await rig.broker.place_order(exchange="NSE", tradingsymbol="SBIN", instrument_token=779521,
                                 transaction_type="BUY", quantity=10, order_type="LIMIT", price=D("800"))
    pos = await rig.broker.place_order(exchange="NSE", tradingsymbol="ITC", instrument_token=424961,
                                       transaction_type="SELL", quantity=7, order_type="LIMIT", price=D("400"))
    rig.broker.sim_fill(pos, 7, D("400"))
    rep = await rig.rec.run()
    assert kinds(rep) == ["POSITION_MISMATCH", "UNKNOWN_ORDER", "UNPROTECTED"]
    msgs = " | ".join(i["message"] for i in rep["items"])
    assert "ITC -7" in msgs and "SBIN" in msgs


async def test_reconcile_error_blocks_entries(rig):
    async def down():
        raise ConnectionError("broker unreachable")
    rig.broker.orders = down
    rep = await rig.rec.run()
    assert rep["status"] == "ERROR" and "failed" in rig.rec.entry_block()
    with pytest.raises(ValueError):
        rig.rec.acknowledge()


# ---------------------------------------------------------------- protection banner

async def test_protected_trade_is_ok(rig):
    await open_trade(rig)
    assert (await rig.rec.check_protection())["ok"]


async def test_missing_stoploss_shows_after_grace_period(rig):
    tid = await open_trade(rig)
    sl = rig.live("STOPLOSS", tid)["order_id"]
    rig.conn.execute("UPDATE orders SET status = 'CANCELLED', cancel_requested = 1 WHERE order_id = ?", (sl,))
    assert (await rig.rec.check_protection())["ok"]          # inside grace period
    rig.clock.t += timedelta(seconds=GRACE_S)
    p = await rig.rec.check_protection()
    assert not p["ok"] and "no live stop-loss" in p["issues"][0]["message"]


async def test_leg_quantity_mismatch_is_reported(rig):
    tid = await open_trade(rig)
    rig.conn.execute("UPDATE orders SET quantity = 60 WHERE order_id = ?", (rig.live("TARGET", tid)["order_id"],))
    await rig.rec.check_protection()
    rig.clock.t += timedelta(seconds=GRACE_S)
    p = await rig.rec.check_protection()
    assert "target covers 60, not 100" in p["issues"][0]["message"]


async def test_flagged_trade_is_reported(rig):
    tid = await open_trade(rig)
    rig.conn.execute("UPDATE trades SET flag = 'UNPROTECTED' WHERE id = ?", (tid,))
    await rig.rec.check_protection()
    rig.clock.t += timedelta(seconds=GRACE_S)
    assert "flagged UNPROTECTED" in (await rig.rec.check_protection())["issues"][0]["message"]


async def test_issue_clears_when_fixed(rig):
    tid = await open_trade(rig)
    sl = rig.live("STOPLOSS", tid)
    rig.conn.execute("UPDATE orders SET status = 'CANCELLED', cancel_requested = 1 WHERE order_id = ?", (sl["order_id"],))
    await rig.rec.check_protection()
    rig.clock.t += timedelta(seconds=GRACE_S)
    assert not (await rig.rec.check_protection())["ok"]
    rig.conn.execute("UPDATE orders SET status = 'TRIGGER PENDING' WHERE order_id = ?", (sl["order_id"],))
    assert (await rig.rec.check_protection())["ok"]


async def test_cannot_read_positions_means_not_confirmed(rig):
    async def down():
        raise ConnectionError("timeout")
    rig.broker.positions = down
    p = await rig.rec.check_protection()
    assert not p["ok"] and "cannot read positions" in p["issues"][0]["message"]


async def test_flat_after_kill_switch_is_ok(rig):
    from datetime import time
    from kite_scalp.squareoff import SquareOff
    await open_trade(rig)
    sq = SquareOff(rig.conn, rig.broker, rig.engine, rig.clock, time(15, 10), wait_timeout_s=0.5, poll_s=0.01)
    await sq.run("KILL")
    rig.clock.t += timedelta(seconds=GRACE_S)
    assert (await rig.rec.check_protection())["ok"]
