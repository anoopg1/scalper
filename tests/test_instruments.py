from datetime import date
from decimal import Decimal

from kite_scalp import instruments as inst
from kite_scalp.db import open_db
from tests.fakes import FakeKite

TODAY = date(2026, 10, 22)


def loaded():
    conn = open_db(":memory:")
    fake = FakeKite()
    for ex in inst.EXCHANGES:
        inst.store_instruments(conn, ex, fake.instrument_rows[ex], TODAY)
    return conn, fake


def test_store_and_get_preserves_tick_and_lot():
    conn, _ = loaded()
    rel = inst.get(conn, "NSE", "RELIANCE")
    assert rel.tick_size == Decimal("0.1") and rel.lot_size == 1 and rel.key == "NSE:RELIANCE"
    fut = inst.get(conn, "NFO", "NIFTY26OCTFUT")
    assert fut.lot_size == 75 and fut.expiry == "2026-10-27"
    assert inst.get(conn, "NSE", "NIFTY 50").is_index
    assert inst.counts(conn) == {"NSE": 3, "NFO": 2}
    assert inst.fetched_on(conn, "NSE") == TODAY


def test_refresh_replaces_rows_of_that_exchange_only():
    conn, fake = loaded()
    inst.store_instruments(conn, "NSE", fake.instrument_rows["NSE"][:1], date(2026, 10, 23))
    assert inst.counts(conn) == {"NSE": 1, "NFO": 2}
    assert inst.get(conn, "NSE", "RELIANCE") is None


def test_index_with_zero_tick_is_stored_with_default():
    # Kite reports tick_size 0 for indices; they are not tradable so any tick is fine
    conn, _ = loaded()
    assert inst.get(conn, "NSE", "NIFTY 50").tick_size == Decimal("0.05")


def test_search_prefix_first_and_exchange_filter():
    conn, _ = loaded()
    assert [i.tradingsymbol for i in inst.search(conn, "nifty")] == ["NIFTY 50", "NIFTY26OCT25000CE", "NIFTY26OCTFUT"]
    assert [i.tradingsymbol for i in inst.search(conn, "nifty", "NFO")] == ["NIFTY26OCT25000CE", "NIFTY26OCTFUT"]
    assert [i.tradingsymbol for i in inst.search(conn, "infosys")] == ["INFY"]
    assert inst.search(conn, "  ") == []
    assert inst.search(conn, "%") == []
