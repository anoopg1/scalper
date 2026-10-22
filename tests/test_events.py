from datetime import date, datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import events as evs
from kite_scalp import instruments as inst
from kite_scalp.db import open_db
from tests.fakes import FakeKite

NOW = datetime(2026, 10, 22, 9, 20, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def conn():
    c = open_db(":memory:")
    for ex in inst.EXCHANGES:
        inst.store_instruments(c, ex, FakeKite().instrument_rows[ex], date(2026, 10, 22))
    return c


def body(**kw):
    b = {"exchange": "NSE", "tradingsymbol": "RELIANCE", "side": "LONG", "limit_price": "1209.0",
         "sizing_mode": "AUTO", "capital": "10000"}
    b.update(kw)
    return b


def test_auto_sizing_uses_5x_and_instrument_tick(conn):
    ev = evs.get(conn, evs.create(conn, body(), NOW))
    assert ev["quantity"] == 41                       # floor(50000 / 1209) = 41
    assert ev["exposure"] == "49569.0" and ev["capital_used"] == "9913.8"
    # RELIANCE ticks at 0.10: target 1215.045 -> 1215.1, trigger 1205.373 -> 1205.3, limit 1204.6
    assert (ev["target_price"], ev["sl_trigger"], ev["sl_limit"]) == ("1215.1", "1205.3", "1204.6")
    assert ev["target_pct"] == "0.5" and ev["sl_pct"] == "0.3"


def test_auto_quantity_follows_limit_price_changes(conn):
    eid = evs.create(conn, body(), NOW)
    evs.modify(conn, eid, {"limit_price": "1000.0"}, NOW)
    assert evs.get(conn, eid)["quantity"] == 50


def test_manual_futures_in_whole_lots(conn):
    ev = evs.get(conn, evs.create(conn, body(exchange="NFO", tradingsymbol="NIFTY26OCTFUT",
                                             limit_price="25000.0", sizing_mode="MANUAL", quantity=150), NOW))
    assert ev["quantity"] == 150 and ev["lots"] == 2
    with pytest.raises(evs.EventError, match="multiple of lot size 75"):
        evs.create(conn, body(exchange="NFO", tradingsymbol="NIFTY26OCTFUT", limit_price="25000.0",
                              sizing_mode="MANUAL", quantity=100), NOW)


def test_auto_futures_floor_to_lots(conn):
    ev = evs.validate(conn, body(exchange="NFO", tradingsymbol="NIFTY26OCTFUT", limit_price="25000.0",
                                 capital="800000"))
    assert ev["computed"]["quantity"] == 150          # 4,000,000 / 25,000 = 160 -> 2 lots


@pytest.mark.parametrize("kw, msg", [
    ({"tradingsymbol": "NIFTY26OCT25000CE", "exchange": "NFO"}, "Options are disabled"),
    ({"tradingsymbol": "NIFTY 50"}, "cannot be traded"),
    ({"tradingsymbol": "NOPE"}, "unknown instrument"),
    ({"limit_price": "1209.05"}, "multiple of the tick size 0.1"),
    ({"limit_price": "0"}, "> 0"),
    ({"side": "UP"}, "LONG or SHORT"),
    ({"sizing_mode": "MANUAL", "quantity": 0}, "quantity must be > 0"),
    ({"sizing_mode": "MANUAL", "quantity": "abc"}, "whole number"),
    ({"capital": "-5"}, "capital"),
    ({"target_pct": "0"}, "target %"),
    ({"sl_pct": "11"}, "stop-loss %"),
])
def test_validation(conn, kw, msg):
    with pytest.raises(evs.EventError, match=msg):
        evs.create(conn, body(**kw), NOW)


def test_capital_too_small_is_saved_but_flagged(conn):
    ev = evs.get(conn, evs.create(conn, body(capital="100"), NOW))
    assert ev["quantity"] == 0 and "less than one lot" in ev["problem"]


def test_modify_only_allowed_fields(conn):
    eid = evs.create(conn, body(), NOW)
    evs.modify(conn, eid, {"limit_price": "1200.0", "target_pct": "0.8", "sl_pct": "0.4"}, NOW)
    ev = evs.get(conn, eid)
    assert (ev["limit_price"], ev["target_pct"], ev["sl_pct"]) == ("1200.0", "0.8", "0.4")
    with pytest.raises(evs.EventError, match="only limit price"):
        evs.modify(conn, eid, {"quantity": 5}, NOW)
    with pytest.raises(evs.EventError, match="tick"):
        evs.modify(conn, eid, {"limit_price": "1200.01"}, NOW)


def test_remove_touches_only_the_row(conn):
    conn.execute("INSERT INTO watchlists(id, name, created_at) VALUES (1, 'W', 'n')")
    conn.execute("INSERT INTO watchlist_items(watchlist_id, instrument_token, exchange, tradingsymbol)"
                 " VALUES (1, 738561, 'NSE', 'RELIANCE')")
    eid = evs.create(conn, body(), NOW)
    evs.delete(conn, eid)
    assert evs.list_all(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM watchlist_items").fetchone()[0] == 1
    with pytest.raises(evs.EventError):
        evs.delete(conn, eid)


def test_margin_params_are_mis_limit(conn):
    ev = evs.get(conn, evs.create(conn, body(side="SHORT"), NOW))
    (p,) = evs.margin_params(ev)
    assert (p["product"], p["order_type"], p["transaction_type"], p["quantity"], p["price"]) == \
        ("MIS", "LIMIT", "SELL", 41, 1209.0)
