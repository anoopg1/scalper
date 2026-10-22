"""Kill switch and auto square-off, against the DRY_RUN simulator."""

from datetime import datetime, time
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from kite_scalp.broker import BrokerError
from kite_scalp.engine import EngineError
from kite_scalp.squareoff import SquareOff, SquareOffBusy
from tests.test_engine import Rig, event

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def __init__(self, hh=10, mm=0, day=22):
        self.t = datetime(2026, 10, day, hh, mm, tzinfo=IST)

    def __call__(self):
        return self.t


@pytest.fixture
def rig():
    r = Rig()
    r.clock = Clock()
    r.broker.now = r.engine.now = r.clock
    r.sq = SquareOff(r.conn, r.broker, r.engine, r.clock, time(15, 10), wait_timeout_s=0.5, poll_s=0.01)
    return r


async def open_trade(rig, side="LONG", qty=100, fill=None, symbol="INFY", token=408065):
    tid = await rig.engine.place_entry(event(side=side, qty=qty, tradingsymbol=symbol, instrument_token=token))
    await rig.settle()
    if fill:
        entry = rig.orders(tid, "ENTRY")[0]["order_id"]
        await rig.fill(entry, fill, "100")
    return tid


def flat(positions):
    return all(p["quantity"] == 0 for p in positions)


async def test_kill_switch_cancels_everything_and_exits_at_market(rig):
    pending = await open_trade(rig)                         # unfilled entry
    full = await open_trade(rig, fill=100)                  # open with both legs
    partial = await open_trade(rig, side="SHORT", qty=50, fill=20, symbol="TCS", token=2953217)
    run_id = await rig.sq.run("KILL")
    await rig.settle()

    run = rig.sq.runs()[0]
    assert run["id"] == run_id and run["status"] == "DONE", run
    book = await rig.broker.orders()
    assert all(o["status"] in ("COMPLETE", "CANCELLED", "REJECTED") for o in book)
    assert flat(await rig.broker.positions())
    exits = [o for o in book if o["order_type"] == "MARKET"]
    assert {(o["tradingsymbol"], o["transaction_type"], o["quantity"]) for o in exits} == \
        {("INFY", "SELL", 100), ("TCS", "BUY", 20)}
    assert all(o["market_protection"] == -1 and o["product"] == "MIS" for o in exits)
    assert rig.trade(pending)["status"] == "CANCELLED"
    assert rig.trade(full)["status"] == "CLOSED" and rig.trade(full)["open_quantity"] == 0
    assert rig.trade(partial)["status"] == "CLOSED" and rig.trade(partial)["filled_quantity"] == 20
    kinds = [a["action"] for a in run["actions"]]
    # pending entry; 2 legs of the filled trade; partial trade: unfilled remainder + 2 legs
    assert kinds.count("cancel") == 6 and kinds.count("exit") == 2
    assert all(a["status"] in ("cancelled", "filled") for a in run["actions"])


async def test_kill_switch_blocks_entries_until_resume(rig):
    await rig.sq.run("KILL")
    with pytest.raises(EngineError, match="blocked"):
        await rig.engine.place_entry(event())
    assert "kill switch" in rig.sq.entry_block()
    rig.sq.resume()
    assert rig.sq.entry_block() is None
    await rig.engine.place_entry(event())


async def test_halt_survives_restart(rig):
    await rig.sq.run("KILL")
    again = Rig(rig.conn)
    sq2 = SquareOff(again.conn, again.broker, again.engine, rig.clock, time(15, 10))
    assert again.engine.halted and "kill switch" in sq2.entry_block()


async def test_manual_mis_order_and_position_are_included(rig):
    manual_open = await rig.broker.place_order(exchange="NSE", tradingsymbol="SBIN", instrument_token=779521,
                                               transaction_type="BUY", quantity=10, order_type="LIMIT", price=D("800"))
    manual_pos = await rig.broker.place_order(exchange="NSE", tradingsymbol="ITC", instrument_token=424961,
                                              transaction_type="SELL", quantity=7, order_type="LIMIT", price=D("400"))
    rig.broker.sim_fill(manual_pos, 7, D("400"))
    await rig.sq.run("KILL")
    book = {o["order_id"]: o for o in await rig.broker.orders()}
    assert book[manual_open]["status"] == "CANCELLED"
    exits = [o for o in book.values() if o["order_type"] == "MARKET"]
    assert [(o["tradingsymbol"], o["transaction_type"], o["quantity"], o["tag"]) for o in exits] == \
        [("ITC", "BUY", 7, "ksX")]
    assert flat(await rig.broker.positions()) and rig.sq.runs()[0]["status"] == "DONE"


async def test_app_trade_plus_manual_shares_in_same_stock(rig):
    tid = await open_trade(rig, fill=100)
    extra = await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                         transaction_type="BUY", quantity=5, order_type="LIMIT", price=D("100"))
    rig.broker.sim_fill(extra, 5, D("100"))
    await rig.sq.run("KILL")
    exits = sorted((o["quantity"], o["tag"]) for o in await rig.broker.orders() if o["order_type"] == "MARKET")
    assert exits == [(5, "ksX"), (100, f"ks{tid}X")]
    assert rig.trade(tid)["status"] == "CLOSED" and flat(await rig.broker.positions())


async def test_over_closed_trade_is_bought_back(rig):
    tid = await open_trade(rig, fill=100)
    rig.broker.sim_fill(rig.live("TARGET", tid)["order_id"], 100, D("100.50"))
    rig.broker.sim_fill(rig.live("STOPLOSS", tid)["order_id"], 100, D("99.68"))
    await rig.settle()
    assert rig.trade(tid)["status"] == "OVER_CLOSED"
    await rig.sq.run("KILL")
    exits = [o for o in await rig.broker.orders() if o["order_type"] == "MARKET"]
    assert [(o["transaction_type"], o["quantity"]) for o in exits] == [("BUY", 100)]
    t = rig.trade(tid)
    assert t["open_quantity"] == 0 and t["status"] == "CLOSED"
    assert flat(await rig.broker.positions())


async def test_leg_filling_during_cancel_is_not_double_exited(rig):
    tid = await open_trade(rig, fill=100)
    sl = rig.live("STOPLOSS", tid)["order_id"]
    real_cancel = rig.broker.cancel_order

    async def racing_cancel(order_id):
        if order_id == sl:  # the stop triggers and fills just as we try to cancel it
            rig.broker.sim_fill(sl, 100, D("99.68"))
            raise BrokerError("order is COMPLETE")
        await real_cancel(order_id)
    rig.broker.cancel_order = racing_cancel
    await rig.sq.run("KILL")
    await rig.settle()
    assert [o for o in await rig.broker.orders() if o["order_type"] == "MARKET"] == []   # nothing left to exit
    assert flat(await rig.broker.positions())
    run = rig.sq.runs()[0]
    assert run["status"] == "DONE"
    assert any(a["status"] == "filled before cancel" for a in run["actions"])
    assert rig.trade(tid)["status"] == "CLOSED"


async def test_rejected_exit_reports_incomplete(rig):
    await open_trade(rig, fill=100)
    real = rig.broker.place_order

    async def reject_market(**kw):
        if kw["order_type"] == "MARKET":
            raise BrokerError("RMS: blocked")
        return await real(**kw)
    rig.broker.place_order = reject_market
    await rig.sq.run("KILL")
    run = rig.sq.runs()[0]
    assert run["status"] == "INCOMPLETE" and "INFY +100" in run["message"]
    assert any(a["status"].startswith("exit failed") for a in run["actions"])


async def test_only_one_run_at_a_time(rig):
    await open_trade(rig, fill=100)
    async with rig.sq._lock:
        with pytest.raises(SquareOffBusy):
            await rig.sq.run("KILL")


async def test_no_automatic_orders_while_halted(rig):
    tid = await open_trade(rig)                       # pending entry, no legs yet
    rig.engine.halted = "test"
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 50, "100")
    assert rig.live("TARGET", tid) is None and rig.live("STOPLOSS", tid) is None


# ---------------------------------------------------------------- auto square-off

async def test_auto_squareoff_runs_once_inside_window(rig):
    await open_trade(rig, fill=100)
    rig.clock.t = rig.clock.t.replace(hour=15, minute=9, second=59)
    assert await rig.sq.tick() is None and rig.sq.entry_block() is None
    rig.clock.t = rig.clock.t.replace(hour=15, minute=10, second=0)
    assert "15:10" in rig.sq.entry_block()
    run_id = await rig.sq.tick()
    assert run_id and rig.sq.runs()[0]["kind"] == "AUTO" and rig.sq.runs()[0]["status"] == "DONE"
    assert flat(await rig.broker.positions())
    rig.clock.t = rig.clock.t.replace(minute=15)
    assert await rig.sq.tick() is None                # once per day
    with pytest.raises(SquareOffBusy, match="tomorrow"):
        rig.sq.resume()


async def test_auto_squareoff_skipped_after_market_close(rig):
    rig.clock.t = rig.clock.t.replace(hour=16, minute=0)
    assert await rig.sq.tick() is None and rig.sq.runs() == []


async def test_auto_halt_clears_next_day(rig):
    rig.clock.t = rig.clock.t.replace(hour=15, minute=10)
    await rig.sq.tick()
    assert rig.engine.halted
    rig.clock.t = datetime(2026, 10, 23, 9, 15, tzinfo=IST)
    assert rig.sq.entry_block() is None and rig.engine.halted is None


async def test_auto_squareoff_retries_until_done(rig):
    await open_trade(rig, fill=100)
    real = rig.broker.place_order
    fail = {"on": True}

    async def flaky(**kw):
        if kw["order_type"] == "MARKET" and fail["on"]:
            raise BrokerError("temporary")
        return await real(**kw)
    rig.broker.place_order = flaky
    rig.clock.t = rig.clock.t.replace(hour=15, minute=10)
    await rig.sq.tick()
    assert rig.sq.runs()[0]["status"] == "INCOMPLETE"
    fail["on"] = False
    await rig.sq.tick()                                # not marked done, so it runs again
    assert rig.sq.runs()[0]["status"] == "DONE" and flat(await rig.broker.positions())
