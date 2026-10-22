from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import instruments as inst
from kite_scalp import watchlists as wl
from kite_scalp.db import open_db
from tests.fakes import FakeKite

NOW = datetime(2026, 10, 22, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def conn():
    c = open_db(":memory:")
    for ex in inst.EXCHANGES:
        inst.store_instruments(c, ex, FakeKite().instrument_rows[ex], date(2026, 10, 22))
    return c


def test_create_rename_delete(conn):
    a = wl.create(conn, "  Morning   scalps ", NOW)
    b = wl.create(conn, "Banks", NOW)
    assert [w["name"] for w in wl.list_all(conn)] == ["Morning scalps", "Banks"]
    wl.rename(conn, a, "Opening")
    wl.delete(conn, b)
    assert [w["name"] for w in wl.list_all(conn)] == ["Opening"]


@pytest.mark.parametrize("name, status", [("", 400), ("   ", 400), ("x" * 51, 400), ("banks", 409)])
def test_bad_names(conn, name, status):
    wl.create(conn, "Banks", NOW)
    with pytest.raises(wl.WatchlistError) as e:
        wl.create(conn, name, NOW)
    assert e.value.status == status


def test_rename_to_own_name_in_other_case_is_allowed(conn):
    a = wl.create(conn, "Banks", NOW)
    wl.rename(conn, a, "BANKS")
    assert wl.list_all(conn)[0]["name"] == "BANKS"


def test_missing_watchlist_is_404(conn):
    for fn, args in [(wl.rename, (99, "x")), (wl.delete, (99,)),
                     (wl.add_item, (99, "NSE", "INFY")), (wl.remove_item, (99, 1))]:
        with pytest.raises(wl.WatchlistError) as e:
            fn(conn, *args)
        assert e.value.status == 404


def test_items(conn):
    a = wl.create(conn, "A", NOW)
    b = wl.create(conn, "B", NOW)
    i1 = wl.add_item(conn, a, "nse", "infy")
    wl.add_item(conn, a, "NFO", "NIFTY26OCTFUT")
    wl.add_item(conn, b, "NSE", "INFY")  # same instrument in another list is fine
    items = wl.list_all(conn)[0]["items"]
    assert [i["key"] for i in items] == ["NSE:INFY", "NFO:NIFTY26OCTFUT"]
    assert items[1]["lot_size"] == 75
    assert wl.all_tokens(conn) == {408065, 9000001}

    with pytest.raises(wl.WatchlistError) as e:
        wl.add_item(conn, a, "NSE", "INFY")
    assert e.value.status == 409
    with pytest.raises(wl.WatchlistError) as e:
        wl.add_item(conn, a, "NSE", "NOPE")
    assert e.value.status == 404

    with pytest.raises(wl.WatchlistError):
        wl.remove_item(conn, b, i1)  # item belongs to list a
    wl.remove_item(conn, a, i1)
    assert [i["key"] for i in wl.list_all(conn)[0]["items"]] == ["NFO:NIFTY26OCTFUT"]

    wl.delete(conn, a)
    assert wl.all_tokens(conn) == {408065}
