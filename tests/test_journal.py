"""Trade journal: append-only events and summaries derived from them."""

import sqlite3
from datetime import time, timedelta
from decimal import Decimal as D

import pytest

from kite_scalp import journal as jr
from kite_scalp.squareoff import SquareOff
from tests.test_engine import event
from tests.test_reconcile import make

REC = {"trade_id": 1, "dry_run": 1, "created_at": "2026-10-22T09:30:00+05:30", "exchange": "NSE",
       "tradingsymbol": "INFY", "side": "LONG", "notes": "", "tags": "[]"}


def ev(ts, kind, **data):
    return {"ts": f"2026-10-22T{ts}+05:30", "kind": kind, "data": data}


# ---------------------------------------------------------------- pure sequences (required by the brief)

def test_partial_then_full_fill_then_target():
    events = [
        ev("09:30:00", "PLACED", order_id="E1", side="LONG", quantity=100, limit_price="100"),
        ev("09:30:05", "ENTRY_FILL", order_id="E1", qty=40, price="100", filled=40, of=100),
        ev("09:30:05", "LEG_PLACED", order_id="T1", role="TARGET", quantity=40, price="100.5"),
        ev("09:30:05", "LEG_PLACED", order_id="S1", role="STOPLOSS", quantity=40, price="99.65", trigger="99.7"),
        ev("09:31:00", "ENTRY_FILL", order_id="E1", qty=60, price="99.90", filled=100, of=100),
        ev("09:31:00", "LEG_RESIZED", order_id="T1", role="TARGET", quantity=100),
        ev("09:31:00", "STATUS", status="OPEN"),
        ev("09:42:30", "LEG_FILL", order_id="T1", role="TARGET", txn="SELL", qty=100, price="100.50"),
        ev("09:42:30", "LEG_CANCELLED", order_id="S1", role="STOPLOSS", by_app=True),
        ev("09:42:30", "STATUS", status="CLOSED"),
        ev("09:43:30", "CHARGES", total="30", breakdown={}),
    ]
    s = jr.summarize(REC, events)
    assert s["exit_type"] == "target" and s["closed"] and s["status"] == "CLOSED"
    assert s["filled_quantity"] == 100 and s["entry_price"] == "99.94" and s["exit_price"] == "100.5"
    assert s["gross_pnl"] == "56.00"                      # (100.50 - 99.94) x 100
    assert s["charges"] == "30.00" and s["net_pnl"] == "26.00"
    assert s["capital_used"] == "1998.80" and s["pnl_pct"] == "1.30"
    assert s["time_in_trade_s"] == 12 * 60 + 25           # first fill -> exit
    assert s["order_ids"] == ["E1", "T1", "S1"] and s["flags"] == []


def test_stop_exit():
    events = [
        ev("10:00:00", "PLACED", order_id="E1", side="LONG", quantity=100, limit_price="100"),
        ev("10:00:01", "ENTRY_FILL", order_id="E1", qty=100, price="100", filled=100, of=100),
        ev("10:05:00", "LEG_FILL", order_id="S1", role="STOPLOSS", txn="SELL", qty=100, price="99.68"),
        ev("10:05:00", "STATUS", status="CLOSED"),
    ]
    s = jr.summarize(REC, events)
    assert s["exit_type"] == "stop-loss" and s["gross_pnl"] == "-32.00"
    assert s["charges"] is None and s["net_pnl"] == "-32.00" and s["pnl_pct"] == "-1.60"


def test_cancel_before_fill():
    events = [
        ev("10:00:00", "PLACED", order_id="E1", side="LONG", quantity=100, limit_price="100"),
        ev("10:02:00", "ENTRY_CANCELLED", order_id="E1", unfilled=100),
        ev("10:02:00", "STATUS", status="CANCELLED"),
    ]
    s = jr.summarize(REC, events)
    assert s["exit_type"] == "cancelled before fill" and s["filled_quantity"] == 0
    assert s["gross_pnl"] == "0.00" and s["entry_price"] is None and s["time_in_trade_s"] is None


def test_short_kill_switch_exit():
    rec = {**REC, "side": "SHORT"}
    events = [
        ev("11:00:00", "PLACED", order_id="E1", side="SHORT", quantity=50, limit_price="200"),
        ev("11:00:02", "ENTRY_FILL", order_id="E1", qty=50, price="200", filled=50, of=50),
        ev("11:20:00", "EXIT_PLACED", order_id="X1", reason="KILL", txn="BUY", quantity=50),
        ev("11:20:01", "EXIT_FILL", order_id="X1", txn="BUY", qty=50, price="199"),
        ev("11:20:01", "STATUS", status="CLOSED"),
    ]
    s = jr.summarize(rec, events)
    assert s["exit_type"] == "kill switch" and s["gross_pnl"] == "50.00"


def test_both_legs_filled_and_buyback_flags():
    events = [
        ev("12:00:00", "PLACED", order_id="E1", side="LONG", quantity=10, limit_price="100"),
        ev("12:00:01", "ENTRY_FILL", order_id="E1", qty=10, price="100", filled=10, of=10),
        ev("12:10:00", "LEG_FILL", order_id="T1", role="TARGET", txn="SELL", qty=10, price="100.5"),
        ev("12:10:00", "LEG_FILL", order_id="S1", role="STOPLOSS", txn="SELL", qty=10, price="99.7"),
        ev("12:10:00", "FLAG", flag="OVER_CLOSED", message="..."),
        ev("12:10:00", "STATUS", status="OVER_CLOSED"),
        ev("12:11:00", "EXIT_PLACED", order_id="X1", reason="KILL", txn="BUY", quantity=10),
        ev("12:11:01", "EXIT_FILL", order_id="X1", txn="BUY", qty=10, price="99.9"),
        ev("12:11:01", "STATUS", status="CLOSED"),
    ]
    s = jr.summarize(REC, events)
    assert "OVER_CLOSED" in s["flags"] and "BOTH_LEGS_FILLED" in s["flags"]
    assert s["open_quantity"] == 0
    # cash: -1000 (buy 10 @ 100) +1005 (target) +997 (stop) -999 (buy back @ 99.9) = +3
    assert s["gross_pnl"] == "3.00"


def test_open_trade_has_no_exit_type():
    events = [ev("10:00:00", "PLACED", order_id="E1", side="LONG", quantity=100, limit_price="100"),
              ev("10:00:01", "ENTRY_FILL", order_id="E1", qty=100, price="100", filled=100, of=100),
              ev("10:00:01", "STATUS", status="OPEN")]
    s = jr.summarize(REC, events)
    assert not s["closed"] and s["exit_type"] is None and s["gross_pnl"] is None and s["open_quantity"] == 100


def test_stats():
    def summ(net, et, closed=True, filled=10):
        return {"closed": closed, "filled_quantity": filled, "net_pnl": net, "exit_type": et, "charges": "1.00"}
    rows = [summ("100.00", "target"), summ("-40.00", "stop-loss"), summ("-20.00", "stop-loss"),
            summ("0.00", "cancelled before fill", filled=0), summ(None, None, closed=False)]
    st = jr.stats(rows)
    assert (st["trades"], st["closed"], st["open"], st["wins"], st["losses"]) == (5, 3, 1, 1, 2)
    assert st["win_rate"] == "33.3" and st["avg_win"] == "100.00" and st["avg_loss"] == "-30.00"
    assert st["total_net_pnl"] == "40.00" and st["cancelled_before_fill"] == 1
    assert st["by_exit_type"]["stop-loss"] == {"count": 2, "net_pnl": "-60.00"}


# ---------------------------------------------------------------- recorded by the real engine

@pytest.fixture
def rig():
    return make()


async def test_engine_records_partial_full_and_target(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    entry = rig.orders(tid, "ENTRY")[0]["order_id"]
    await rig.fill(entry, 40, "100")
    await rig.fill(entry, 60, "99.90")
    await rig.fill(rig.live("TARGET", tid)["order_id"], 100, "100.50")
    kinds = [e["kind"] for e in rig.engine.journal.events(tid)]
    assert kinds[0] == "PLACED" and kinds.count("ENTRY_FILL") == 2 and kinds.count("LEG_PLACED") == 2
    assert kinds.count("LEG_RESIZED") == 2 and "LEG_FILL" in kinds and "LEG_CANCELLED" in kinds
    fills = [e["data"] for e in rig.engine.journal.events(tid) if e["kind"] == "ENTRY_FILL"]
    assert [(f["qty"], f["price"]) for f in fills] == [(40, "100"), (60, "99.9")]   # incremental fill prices
    s = rig.engine.journal.summary(tid)
    assert s["exit_type"] == "target" and s["entry_price"] == "99.94" and s["gross_pnl"] == "56.00"
    # target price comes from the first fill's average (100): 100.50
    assert len(s["order_ids"]) == 3


async def test_engine_records_cancel_before_fill(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.engine.cancel_entry(tid)
    await rig.settle()
    assert rig.engine.journal.summary(tid)["exit_type"] == "cancelled before fill"


async def test_engine_records_stop_exit(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    await rig.fill(rig.live("STOPLOSS", tid)["order_id"], 100, "99.68")
    s = rig.engine.journal.summary(tid)
    assert s["exit_type"] == "stop-loss" and s["gross_pnl"] == "-32.00" and s["closed"]


async def test_kill_switch_exit_is_journaled(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    sq = SquareOff(rig.conn, rig.broker, rig.engine, rig.clock, time(15, 10), wait_timeout_s=0.5, poll_s=0.01)
    await sq.run("KILL")
    await rig.settle()
    s = rig.engine.journal.summary(tid)
    assert s["exit_type"] == "kill switch" and s["closed"]


async def test_manual_exit_outside_app_is_linked(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    rig.clock.t += timedelta(minutes=5)
    # the user sells in Kite web
    oid = await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                       transaction_type="SELL", quantity=100, order_type="LIMIT", price=D("100.3"))
    rig.broker.sim_fill(oid, 100, D("100.3"))
    await rig.settle()
    await rig.rec.check_protection()
    await rig.settle()
    s = rig.engine.journal.summary(tid)
    assert s["exit_type"] == "manual" and s["closed"] and s["gross_pnl"] == "30.00" and oid in s["order_ids"]
    assert rig.live("TARGET", tid) is None and rig.live("STOPLOSS", tid) is None   # legs cancelled
    assert (await rig.rec.check_protection())["ok"]


async def test_partial_manual_exit_shrinks_legs(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    rig.clock.t += timedelta(minutes=1)
    oid = await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                       transaction_type="SELL", quantity=30, order_type="LIMIT", price=D("100.2"))
    rig.broker.sim_fill(oid, 30, D("100.2"))
    await rig.rec.check_protection()
    await rig.settle()
    assert rig.live("STOPLOSS", tid)["quantity"] == 70 and rig.live("TARGET", tid)["quantity"] == 70


async def test_events_are_append_only(rig):
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        rig.conn.execute("UPDATE journal_events SET data = '{}' WHERE trade_id = ?", (tid,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        rig.conn.execute("DELETE FROM journal_events WHERE trade_id = ?", (tid,))
    with pytest.raises(sqlite3.IntegrityError, match="only notes and tags"):
        rig.conn.execute("UPDATE journal SET tradingsymbol = 'TCS' WHERE trade_id = ?", (tid,))
    rig.engine.journal.annotate(tid, notes="breakout retest", tags=["Breakout", "breakout", " morning "])
    s = rig.engine.journal.summary(tid)
    assert s["notes"] == "breakout retest" and s["tags"] == ["Breakout", "morning"]


async def test_query_filters(rig):
    t1 = await rig.engine.place_entry(event())
    t2 = await rig.engine.place_entry(event(side="SHORT", tradingsymbol="TCS", instrument_token=2953217))
    await rig.settle()
    await rig.engine.cancel_entry(t1)
    await rig.settle()
    rig.engine.journal.annotate(t2, tags=["fade"])
    j = rig.engine.journal
    assert [s["trade_id"] for s in j.query(side="SHORT")] == [t2]
    assert [s["trade_id"] for s in j.query(instrument="inf")] == [t1]
    assert [s["trade_id"] for s in j.query(exit_type="cancelled before fill")] == [t1]
    assert [s["trade_id"] for s in j.query(tag="FADE")] == [t2]
    assert j.query(dry_run=False) == []
    assert len(j.query(date_from="2026-10-22", date_to="2026-10-22")) == 2
    assert j.query(date_from="2026-10-23") == []


def test_plain_number_format():
    assert jr.plain(D("100.0000")) == "100" and jr.plain(D("99.9000")) == "99.9" and jr.plain(D("0.0500")) == "0.05"


def test_csv_export():
    s = jr.summarize(REC, [ev("10:00:00", "PLACED", order_id="E1", side="LONG", quantity=1, limit_price="1")])
    s["notes"] = 'said "wait", then went'
    out = jr.to_csv([s]).splitlines()
    assert out[0].split(",")[:4] == ["trade_id", "mode", "created_at", "exchange"]
    assert out[1].startswith("1,DRY_RUN,") and '"said ""wait"", then went"' in out[1]


# ---- 2026-12-10 incident: the broker's own square-off closed two app trades with one order

async def two_shorts(rig):
    ids = []
    for qty, px in ((1, "100"), (35, "101")):
        tid = await rig.engine.place_entry(event(side="SHORT", qty=qty, limit=px))
        await rig.settle()
        await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], qty, px)
        rig.clock.t += timedelta(minutes=1)
        ids.append(tid)
    return ids


async def outside_buy(rig, qty, fill=None, price="100.5"):
    oid = await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                       transaction_type="BUY", quantity=qty, order_type="LIMIT", price=D(price))
    rig.broker.sim_fill(oid, qty if fill is None else fill, D(price))
    await rig.settle()
    return oid


async def test_one_outside_order_closing_several_trades_is_shared_out(rig):
    t9, t10 = await two_shorts(rig)
    rig.engine.halted = "auto square-off failed"           # halt lasts the day, square-off not running
    rig.rec.squaring_off = lambda: False
    for t in (t9, t10):                                    # Kite's RMS cancels the legs first ...
        for role in ("TARGET", "STOPLOSS"):
            await rig.broker.cancel_order(rig.live(role, t)["order_id"])
    await rig.settle()
    oid = await outside_buy(rig, 36)                       # ... then squares off the whole position
    await rig.rec.check_protection()
    await rig.settle()
    a, b = rig.engine.journal.summary(t9), rig.engine.journal.summary(t10)
    assert a["closed"] and b["closed"] and a["exit_type"] == b["exit_type"] == "manual"
    assert a["gross_pnl"] == "-0.50" and b["gross_pnl"] == "17.50"     # 1 x (100-100.5), 35 x (101-100.5)
    assert rig.trade(t9)["status"] == rig.trade(t10)["status"] == "CLOSED"
    assert all(rig.live(role, t) is None for role in ("TARGET", "STOPLOSS") for t in (t9, t10))
    assert rig.engine.open_by_instrument() == {}
    # charges are asked for with Kite's real order id and each trade's own share
    notes = [rig.engine.journal.contract_note_params(t) for t in (t9, t10)]
    assert [(n[-1]["order_id"], n[-1]["quantity"]) for n in notes] == [(oid, 1), (oid, 35)]
    assert (await rig.rec.check_protection())["ok"]
    await rig.rec.check_protection()                       # linking again changes nothing
    assert rig.engine.journal.summary(t10)["gross_pnl"] == "17.50"


async def test_outside_order_bigger_than_the_trades_is_not_shared_out(rig):
    t9, t10 = await two_shorts(rig)
    await outside_buy(rig, 40)                             # 4 more than the app's trades: not ours to explain
    await rig.rec.check_protection()
    await rig.settle()
    assert not rig.engine.journal.summary(t9)["closed"] and not rig.engine.journal.summary(t10)["closed"]


async def test_still_working_outside_order_waits_before_sharing_out(rig):
    t9, t10 = await two_shorts(rig)
    await outside_buy(rig, 36, fill=20)                    # partly filled, may fill more
    await rig.rec.check_protection()
    await rig.settle()
    assert not rig.engine.journal.summary(t10)["closed"]


async def test_no_linking_while_a_square_off_is_running(rig):
    t9, t10 = await two_shorts(rig)
    rig.rec.squaring_off = lambda: True
    await outside_buy(rig, 36)
    assert await rig.rec.link_manual_exits() == 0
