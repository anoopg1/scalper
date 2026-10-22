from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import constituents as cons
from kite_scalp import instruments as inst
from kite_scalp.config import PROJECT_ROOT
from kite_scalp.db import open_db
from tests.fakes import NIFTY50_CSV, FakeKite

NOW = datetime(2026, 10, 22, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def test_shipped_config_is_valid():
    cfg = cons.load_index_config(PROJECT_ROOT / "config" / "indices.toml")
    symbols = [s.kite_symbol for s in cfg.sources]
    assert symbols[:2] == ["NIFTY 50", "NIFTY AUTO"]
    assert len(symbols) == 18
    assert all(s.csv_url.startswith("https://niftyindices.com/IndexConstituent/") for s in cfg.sources)


@pytest.mark.parametrize("body, msg", [
    ('[[index]]\nname = "X"\ncsv_url = "https://a/b.csv"\n', "missing kite_symbol"),
    ('[[index]]\nname = "X"\nkite_symbol = "X"\ncsv_url = "http://a/b.csv"\n', "https"),
    ('[[index]]\nname="A"\nkite_symbol="X"\ncsv_url="https://a"\n'
     '[[index]]\nname="B"\nkite_symbol="X"\ncsv_url="https://b"\n', "duplicate"),
    ('refresh_days = 0\n', "refresh_days"),
    ('not toml [', "cannot read"),
])
def test_bad_config_is_rejected(tmp_path, body, msg):
    f = tmp_path / "i.toml"
    f.write_text(body)
    with pytest.raises(cons.ConstituentsError, match=msg):
        cons.load_index_config(f)


def test_parse_csv_with_bom():
    rows = cons.parse_constituents_csv(NIFTY50_CSV)
    assert [r.symbol for r in rows] == ["INFY", "RELIANCE", "NOTINKITE"]
    assert rows[0].company == "Infosys Ltd." and rows[0].industry == "Information Technology"


@pytest.mark.parametrize("text", [
    "<!DOCTYPE html><html><body>Not found</body></html>",
    "Company Name,Symbol\nX,Y\n",
    "Company Name,Industry,Symbol,Series,ISIN Code\n",
])
def test_parse_rejects_html_and_bad_csv(text):
    with pytest.raises(cons.ConstituentsError):
        cons.parse_constituents_csv(text)


def test_store_view_and_tokens():
    conn = open_db(":memory:")
    for ex in inst.EXCHANGES:
        inst.store_instruments(conn, ex, FakeKite().instrument_rows[ex], date(2026, 10, 22))
    cfg = cons.IndexConfig((cons.IndexSource("NIFTY 50", "NIFTY 50", "https://x/n50.csv"),), 7)
    cons.store(conn, "NIFTY 50", cons.parse_constituents_csv(NIFTY50_CSV), NOW)

    (view,) = cons.indices_view(conn, cfg)
    assert view["instrument_token"] == 256265 and view["fetched_at"] == NOW.isoformat()
    by_sym = {c["symbol"]: c for c in view["constituents"]}
    assert by_sym["INFY"]["instrument_token"] == 408065
    assert by_sym["NOTINKITE"]["instrument_token"] is None
    assert cons.subscribed_tokens(conn, cfg) == {256265, 408065, 738561}


def test_failed_refresh_keeps_previous_list():
    conn = open_db(":memory:")
    cfg = cons.IndexConfig((cons.IndexSource("NIFTY 50", "NIFTY 50", "https://x/n50.csv"),), 7)
    cons.store(conn, "NIFTY 50", cons.parse_constituents_csv(NIFTY50_CSV), NOW)
    cons.record_error(conn, "NIFTY 50", "HTTPError: 503", NOW)
    (view,) = cons.indices_view(conn, cfg)
    assert len(view["constituents"]) == 3 and view["error"] == "HTTPError: 503"
    assert cons.last_fetched(conn, "NIFTY 50") == NOW
    cons.store(conn, "NIFTY 50", cons.parse_constituents_csv(NIFTY50_CSV), NOW)
    assert cons.indices_view(conn, cfg)[0]["error"] is None
