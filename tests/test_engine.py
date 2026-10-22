"""State machine and protection logic, driven by simulated fills (DRY_RUN broker)."""

import asyncio
from datetime import datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from kite_scalp.broker import BrokerError, DryRunBroker
from kite_scalp.db import open_db
from kite_scalp.engine import EngineError, TradeEngine
from kite_scalp.throttle import RateLimiter

NOW = datetime(2026, 10, 22, 9, 30, tzinfo=ZoneInfo("Asia/Kolkata"))


def event(side="LONG", qty=100, limit="100", **kw):
    ev = {"instrument_token": 408065, "exchange": "NSE", "tradingsymbol": "INFY", "side": side,
          "limit_price": D(limit), "quantity": qty, "target_pct": D("0.5"), "sl_pct": D("0.3"),
          "tick_size": D("0.05"), "lot_size": 1}
    ev.update(kw)
    return ev


class Rig:
    def __init__(self, conn=None):
        self.conn = conn or open_db(":memory:")
        self.broker = DryRunBroker(self.conn, lambda: NOW, limiter=RateLimiter(1000, 1.0))
        self.engine = TradeEngine(self.conn, self.broker, lambda: NOW)

    async def settle(self):
        for _ in range(10):
            await asyncio.sleep(0)
            await self.engine.wait_idle()

    def trade(self, tid=1):
        return next(t for t in self.engine.trades_view("2000-01-01") if t["id"] == tid)

    def orders(self, tid=1, role=None):
        rows = self.conn.execute("SELECT * FROM orders WHERE trade_id = ? ORDER BY rowid", (tid,)).fetchall()
        return [r for r in rows if role is None or r["role"] == role]

    def live(self, role, tid=1):
        legs = [o for o in self.orders(tid, role) if o["status"] not in ("COMPLETE", "CANCELLED", "REJECTED")]
        assert len(legs) <= 1
        return legs[0] if legs else None

    async def fill(self, order_id, qty, price):
        self.broker.sim_fill(order_id, qty, D(price))
        await self.settle()

    def audit_kinds(self):
        return [r["kind"] for r in self.conn.execute("SELECT kind FROM audit_log ORDER BY id")]


@pytest.fixture
def rig():
    return Rig()


async def place(rig, **kw):
    tid = await rig.engine.place_entry(event(**kw))
    await rig.settle()
    return tid


# ---------------------------------------------------------------- entry fills

async def test_entry_is_mis_limit_and_pending(rig):
    await place(rig)
    (o,) = await rig.broker.orders()
    assert (o["product"], o["order_type"], o["transaction_type"], o["quantity"], o["price"]) == \
        ("MIS", "LIMIT", "BUY", 100, "100")
    assert o["tag"] == "ks1E"
    t = rig.trade()
    assert t["status"] == "PENDING" and t["target"] is None and t["cancellable"]


async def test_full_fill_places_both_legs_from_average_fill_price(rig):
    await place(rig)
    entry = rig.orders(role="ENTRY")[0]
    await rig.fill(entry["order_id"], 100, "99.90")  # better than the 100 limit
    t = rig.trade()
    assert t["status"] == "OPEN" and t["average_price"] == "99.90"
    # from 99.90: target 100.3995 -> 100.40 (up), trigger 99.6003 -> 99.60 (down), limit 99.55
    assert (t["target_price"], t["sl_trigger"], t["sl_limit"]) == ("100.40", "99.60", "99.55")
    tgt, sl = rig.live("TARGET"), rig.live("STOPLOSS")
    assert (tgt["transaction_type"], tgt["order_type"], tgt["quantity"], tgt["price"]) == ("SELL", "LIMIT", 100, "100.40")
    assert (sl["order_type"], sl["quantity"], sl["trigger_price"], sl["price"]) == ("SL", 100, "99.60", "99.55")
    book = {o["order_id"]: o for o in await rig.broker.orders()}
    assert book[sl["order_id"]]["status"] == "TRIGGER PENDING"
    assert all(o["product"] == "MIS" for o in book.values())
    assert not t["cancellable"]


async def test_short_legs_are_buys_with_stop_above(rig):
    await place(rig, side="SHORT")
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    tgt, sl = rig.live("TARGET"), rig.live("STOPLOSS")
    assert tgt["transaction_type"] == "BUY" and tgt["price"] == "99.50"
    assert sl["transaction_type"] == "BUY" and (sl["trigger_price"], sl["price"]) == ("100.30", "100.40")


async def test_partial_fills_resize_legs_in_place_and_keep_first_prices(rig):
    await place(rig)
    entry = rig.orders(role="ENTRY")[0]["order_id"]
    await rig.fill(entry, 40, "100")
    t = rig.trade()
    assert t["status"] == "PARTIAL" and t["filled_quantity"] == 40 and t["cancellable"]
    tgt, sl = rig.live("TARGET"), rig.live("STOPLOSS")
    assert tgt["quantity"] == 40 and sl["quantity"] == 40
    assert (t["target_price"], t["sl_trigger"]) == ("100.50", "99.70")

    await rig.fill(entry, 60, "99.90")
    t = rig.trade()
    assert t["status"] == "OPEN" and t["filled_quantity"] == 100
    # same order ids (modified, not replaced) and same prices
    assert rig.live("TARGET")["order_id"] == tgt["order_id"] and rig.live("TARGET")["quantity"] == 100
    assert rig.live("STOPLOSS")["order_id"] == sl["order_id"] and rig.live("STOPLOSS")["quantity"] == 100
    assert rig.live("TARGET")["price"] == "100.50"
    assert len(rig.orders()) == 3
    assert rig.audit_kinds().count("LEG_RESIZED") == 2


# ---------------------------------------------------------------- exits

async def test_target_fill_cancels_stoploss_and_closes(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    await rig.fill(rig.live("TARGET")["order_id"], 100, "100.50")
    t = rig.trade()
    assert t["status"] == "CLOSED" and t["open_quantity"] == 0 and t["flag"] is None
    assert D(t["realized_pnl"]) == D("50")
    assert rig.orders(role="STOPLOSS")[0]["status"] == "CANCELLED"


async def test_stoploss_fill_cancels_target(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    await rig.fill(rig.live("STOPLOSS")["order_id"], 100, "99.68")
    t = rig.trade()
    assert t["status"] == "CLOSED" and D(t["realized_pnl"]) == D("-32")
    assert rig.orders(role="TARGET")[0]["status"] == "CANCELLED"


async def test_partial_exit_shrinks_other_leg(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    tgt = rig.live("TARGET")["order_id"]
    await rig.fill(tgt, 40, "100.50")
    t = rig.trade()
    assert t["status"] == "OPEN" and t["open_quantity"] == 60
    assert rig.live("STOPLOSS")["quantity"] == 60          # shrunk
    assert rig.live("TARGET")["quantity"] == 100           # 40 filled + 60 left
    await rig.fill(tgt, 60, "100.50")
    assert rig.trade()["status"] == "CLOSED"
    assert rig.orders(role="STOPLOSS")[0]["status"] == "CANCELLED"


async def test_both_legs_filling_together_is_flagged_and_nothing_more_is_placed(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    tgt, sl = rig.live("TARGET")["order_id"], rig.live("STOPLOSS")["order_id"]
    # both fill before the program reacts to either
    rig.broker.sim_fill(tgt, 100, D("100.50"))
    rig.broker.sim_fill(sl, 100, D("99.68"))
    await rig.settle()
    t = rig.trade()
    assert t["flag"] == "OVER_CLOSED" and t["status"] == "OVER_CLOSED" and t["open_quantity"] == -100
    assert len(rig.orders()) == 3                          # no new orders
    assert "OVER_CLOSED" in rig.audit_kinds()
    assert (await rig.broker.positions())[0]["quantity"] == -100


async def test_broker_position_mismatch_blocks_actions(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    # a manual order outside this program changes the net position
    other = await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                         transaction_type="BUY", quantity=5, order_type="LIMIT", price=D("100"))
    rig.broker.sim_fill(other, 5, D("100"))
    await rig.fill(rig.live("TARGET")["order_id"], 40, "100.50")
    t = rig.trade()
    assert t["flag"] == "MISMATCH"
    assert rig.live("STOPLOSS")["quantity"] == 100         # not resized while flagged


# ---------------------------------------------------------------- cancel

async def test_cancel_unfilled_entry(rig):
    await place(rig)
    await rig.engine.cancel_entry(1)
    await rig.settle()
    t = rig.trade()
    assert t["status"] == "CANCELLED" and t["target"] is None and not t["cancellable"]
    assert rig.orders(role="ENTRY")[0]["status"] == "CANCELLED"


async def test_cancel_remainder_keeps_protection_on_filled_part(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 40, "100")
    await rig.engine.cancel_entry(1)
    await rig.settle()
    t = rig.trade()
    assert t["status"] == "OPEN" and t["filled_quantity"] == 40 and t["open_quantity"] == 40
    assert rig.live("TARGET")["quantity"] == 40 and rig.live("STOPLOSS")["quantity"] == 40


async def test_cannot_cancel_fully_filled_or_finished_entry(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    with pytest.raises(EngineError) as e:
        await rig.engine.cancel_entry(1)
    assert e.value.status == 409
    with pytest.raises(EngineError) as e:
        await rig.engine.cancel_entry(99)
    assert e.value.status == 404


# ---------------------------------------------------------------- failures

async def test_entry_rejected_by_broker(rig):
    async def boom(**kw):
        raise BrokerError("Insufficient funds")
    rig.broker.place_order = boom
    with pytest.raises(EngineError, match="Insufficient funds"):
        await rig.engine.place_entry(event())
    assert rig.trade()["status"] == "REJECTED"


async def test_rejected_leg_flags_unprotected_and_is_not_replaced(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 40, "100")
    sl = rig.live("STOPLOSS")
    rig.broker._orders[sl["order_id"]].update(status="REJECTED", status_message="RMS: margin exceeds")
    rig.broker._emit(rig.broker._orders[sl["order_id"]])
    await rig.settle()
    assert rig.trade()["flag"] == "UNPROTECTED"
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 60, "100")  # more fill: target resized, SL not re-placed
    assert rig.live("STOPLOSS") is None and rig.live("TARGET")["quantity"] == 100
    assert len(rig.orders(role="STOPLOSS")) == 1


async def test_leg_cancelled_outside_program_flags_unprotected(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    await rig.broker.cancel_order(rig.live("TARGET")["order_id"])  # e.g. cancelled in Kite web
    await rig.settle()
    assert rig.trade()["flag"] == "UNPROTECTED"


async def test_leg_placement_failure_flags_unprotected(rig):
    await place(rig)
    real = rig.broker.place_order

    async def no_sl(**kw):
        if kw["order_type"] == "SL":
            raise BrokerError("Trigger price invalid")
        return await real(**kw)
    rig.broker.place_order = no_sl
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    assert rig.trade()["flag"] == "UNPROTECTED" and rig.live("TARGET") is not None


# ---------------------------------------------------------------- update handling

async def test_stale_and_duplicate_updates_are_ignored(rig):
    await place(rig)
    entry = rig.orders(role="ENTRY")[0]["order_id"]
    await rig.fill(entry, 60, "100")
    stale = {"order_id": entry, "status": "OPEN", "filled_quantity": 20, "quantity": 100, "average_price": 100}
    await rig.engine.handle_update(stale)
    assert rig.orders(role="ENTRY")[0]["filled_quantity"] == 60
    dup = dict((await rig.broker.orders())[0])
    n = len(rig.audit_kinds())
    await rig.engine.handle_update(dup)
    await rig.engine.handle_update(dup)
    assert len(rig.audit_kinds()) == n and len(rig.orders()) == 3


async def test_terminal_status_is_final(rig):
    await place(rig)
    entry = rig.orders(role="ENTRY")[0]["order_id"]
    await rig.engine.cancel_entry(1)
    await rig.settle()
    await rig.engine.handle_update({"order_id": entry, "status": "OPEN", "filled_quantity": 0, "quantity": 100})
    assert rig.orders(role="ENTRY")[0]["status"] == "CANCELLED"


async def test_poll_catches_fills_missed_by_the_socket(rig):
    await place(rig)
    rig.broker.on_update = None                      # socket drops
    rig.broker.sim_fill(rig.orders(role="ENTRY")[0]["order_id"], 100, D("100"))
    await rig.settle()
    assert rig.trade()["status"] == "PENDING"
    rig.broker.on_update = rig.engine.on_order_update
    await rig.engine.poll()
    await rig.settle()
    assert rig.trade()["status"] == "OPEN" and rig.live("TARGET") is not None


async def test_update_arriving_before_place_returns_is_not_lost(rig):
    real = rig.broker.place_order

    async def racing(**kw):
        oid = await real(**kw)
        if not kw["tag"].endswith("E"):
            return oid  # only the entry races
        o = rig.broker._orders[oid]
        await rig.engine.handle_update({**o, "status": "COMPLETE", "filled_quantity": o["quantity"],
                                        "average_price": o["price"]})  # update beats the reply
        rig.broker.sim_fill(oid, o["quantity"], D(o["price"]))
        return oid
    rig.broker.place_order = racing
    await rig.engine.place_entry(event())
    await rig.settle()
    t = rig.trade()
    assert t["filled_quantity"] == 100 and t["status"] == "OPEN"


async def test_state_survives_restart(rig):
    await place(rig)
    await rig.fill(rig.orders(role="ENTRY")[0]["order_id"], 100, "100")
    again = Rig(rig.conn)                            # new broker + engine on the same database
    await again.fill(again.live("TARGET")["order_id"], 100, "100.50")
    assert again.trade()["status"] == "CLOSED"


# ---------------------------------------------------------------- simulator matching

async def test_simulator_fills_from_live_ticks(rig):
    rig.broker.on_ticks([{"instrument_token": 408065, "last_price": 100.4}])
    await place(rig)
    assert rig.trade()["status"] == "PENDING"          # buy limit 100 not reached
    rig.broker.on_ticks([{"instrument_token": 408065, "last_price": 99.95}])
    await rig.settle()
    t = rig.trade()
    assert t["status"] == "OPEN" and t["average_price"] == "100"   # resting limit fills at its price
    rig.broker.on_ticks([{"instrument_token": 408065, "last_price": 99.70}])  # SL trigger 99.70
    await rig.settle()
    t = rig.trade()
    assert t["status"] == "CLOSED" and rig.orders(role="TARGET")[0]["status"] == "CANCELLED"


async def test_marketable_entry_fills_at_ltp(rig):
    rig.broker.on_ticks([{"instrument_token": 408065, "last_price": 99.50}])
    await place(rig)
    assert rig.trade()["average_price"] == "99.5"


async def test_order_requests_are_throttled(rig):
    from tests.test_throttle import FakeClock
    clock = FakeClock()
    rig.broker.limiter = RateLimiter(9, 1.0, clock=clock, sleep=clock.sleep)
    for _ in range(20):
        await rig.broker.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1,
                                     transaction_type="BUY", quantity=1, order_type="LIMIT", price=D("1"))
    assert clock.t >= 2.0  # 20 requests at <= 9/s need at least two extra seconds
