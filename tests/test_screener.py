"""Screener: config, universe, live and candle-based fields, filters, sorting, candle budget."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import constituents as cons
from kite_scalp import instruments as inst
from kite_scalp import screener as scr
from kite_scalp import watchlists as wl
from kite_scalp.db import open_db
from kite_scalp.kite_client import KiteGateway
from tests.fakes import NIFTY50_CSV, FakeKite

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def __init__(self):
        self.t = datetime(2026, 10, 22, 11, 0, tzinfo=IST)  # Thursday, market open

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    conn = open_db(":memory:")
    for ex in inst.EXCHANGES:
        inst.store_instruments(conn, ex, FakeKite().instrument_rows[ex], date(2026, 10, 22))
    cfg = cons.IndexConfig((cons.IndexSource("NIFTY 50", "NIFTY 50", "https://x/n50.csv"),), 7)
    clock = Clock()
    cons.store(conn, "NIFTY 50", cons.parse_constituents_csv(NIFTY50_CSV), clock())
    wid = wl.create(conn, "F&O", clock())
    wl.add_item(conn, wid, "NFO", "NIFTY26OCTFUT")
    g = KiteGateway("k", "s", now=clock, kite_factory=FakeKite)
    g.set_access_token("t")
    cache = scr.CandleCache(conn, g.historical, clock, logged_in=lambda: True)
    return conn, cfg, clock, cache, g


PRICES = {
    408065: {"ltp": 102.0, "close": 100.0, "change": 2.0, "volume": 3000, "vwap": 101.0, "high": 103.0, "low": 99.0},
    738561: {"ltp": 1190.0, "close": 1200.0, "change": -0.8333, "volume": 500, "vwap": 1195.0, "high": 1210.0, "low": 1185.0},
    9000001: {"ltp": 25100.0, "close": 25000.0, "change": 0.4, "volume": 90000, "vwap": 25050.0, "high": 25150.0,
              "low": 24950.0, "oi": 5500},
}


def run(env, **raw):
    conn, cfg_idx, _, cache, _ = env
    cfg = scr.validate_config(raw)
    return scr.evaluate(cfg, scr.universe(conn, cfg, cfg_idx), PRICES, cache)


def test_validate_defaults_and_errors():
    cfg = scr.validate_config({})
    assert cfg["indicators"] == {"interval": "5minute", "ema_period": 20, "rsi_period": 14, "avg_volume_days": 20}
    assert cfg["universe"] == {"watchlists": "all", "indices": "all"} and cfg["refresh_s"] == 30
    for bad, msg in [({"filters": {"nope": {"min": 1}}}, "unknown filter"),
                     ({"filters": {"rsi": {"min": 70, "max": 30}}}, "greater than max"),
                     ({"filters": {"ltp": {"min": "x"}}}, "must be a number"),
                     ({"indicators": {"interval": "2minute"}}, "interval"),
                     ({"indicators": {"ema_period": 1}}, "EMA period"),
                     ({"sort": [{"key": "ltp", "dir": "up"}]}, "bad sort"),
                     ({"sort": [{"key": "ltp", "dir": "asc"}] * 3}, "primary"),
                     ({"refresh_s": 1}, "refresh")]:
        with pytest.raises(scr.ScreenerError, match=msg):
            scr.validate_config(bad)
    assert scr.validate_config({"filters": {"ltp": {"min": "", "max": None}}})["filters"] == {}


def test_universe_dedupes_and_excludes_indices(env):
    conn, cfg_idx, *_ = env
    uni = scr.universe(conn, scr.validate_config({}), cfg_idx)
    assert [u["tradingsymbol"] for u in uni] == ["INFY", "NIFTY26OCTFUT", "RELIANCE"]   # NOTINKITE has no instrument
    only_wl = scr.universe(conn, scr.validate_config({"universe": {"watchlists": "all", "indices": []}}), cfg_idx)
    assert [u["tradingsymbol"] for u in only_wl] == ["NIFTY26OCTFUT"]


def test_live_fields(env):
    r = {x["tradingsymbol"]: x for x in run(env)["rows"]}
    infy = r["INFY"]
    assert infy["vwap_pct"] == pytest.approx((102 - 101) / 101 * 100)
    assert infy["from_high_pct"] == pytest.approx(1 / 103 * 100) and infy["from_low_pct"] == pytest.approx(3 / 99 * 100)
    assert infy["oi"] is None and r["NIFTY26OCTFUT"]["oi"] == 5500


def test_filters_and_waiting_for_data(env):
    out = run(env, filters={"change_pct": {"min": 0}})
    assert [x["tradingsymbol"] for x in out["rows"]] == ["INFY", "NIFTY26OCTFUT"]
    out = run(env, filters={"rvol": {"min": 1}})          # no daily candles yet
    assert out["rows"] == [] and out["waiting"] == 3
    out = run(env, filters={"oi_change_pct": {"min": -100}})
    assert out["waiting"] == 1 and out["rows"] == []      # stocks have no OI; the future waits for daily OI


def test_sort_primary_and_secondary_missing_last():
    rows = [{"tradingsymbol": "A", "x": 1, "y": 5}, {"tradingsymbol": "B", "x": 2, "y": 1},
            {"tradingsymbol": "C", "x": 1, "y": 9}, {"tradingsymbol": "D", "x": None, "y": 0}]
    out = scr.sort_rows(rows, [{"key": "x", "dir": "desc"}, {"key": "y", "dir": "asc"}])
    assert [r["tradingsymbol"] for r in out] == ["B", "A", "C", "D"]
    assert [r["tradingsymbol"] for r in scr.sort_rows(rows, [{"key": "symbol", "dir": "desc"}])] == ["D", "C", "B", "A"]


async def test_candles_feed_rvol_ema_rsi_and_oi(env):
    conn, cfg_idx, clock, cache, g = env
    for tok in (408065, 738561):
        await cache.run_job(tok, "day")
        await cache.run_job(tok, "5minute")
    await cache.run_job(9000001, "day", is_fno=True)
    stats = cache.daily_stats(408065, 20)
    assert stats["sessions"] == 20 and stats["avg_volume"] == 1000
    assert stats["as_of"] == "2026-10-21"                 # today's forming daily candle is stored but not used
    out = run(env, sort=[{"key": "rvol", "dir": "desc"}])
    r = {x["tradingsymbol"]: x for x in out["rows"]}
    assert r["INFY"]["rvol"] == pytest.approx(3.0) and r["RELIANCE"]["rvol"] == pytest.approx(0.5)
    assert r["NIFTY26OCTFUT"]["oi_change_pct"] == pytest.approx(10.0)      # 5500 vs 5000
    assert r["INFY"]["rsi"] is not None and r["INFY"]["ema"] is not None
    hist = [a for n, a in g._kite.calls if n == "historical_data"]
    assert (9000001, "day", True) in hist and (408065, "day", False) in hist   # OI only for F&O


async def test_intraday_refetch_only_after_a_new_candle(env):
    conn, _, clock, cache, _ = env
    await cache.run_job(408065, "5minute")
    assert not cache.intraday_due(408065, "5minute")
    clock.t += timedelta(minutes=4)
    assert not cache.intraday_due(408065, "5minute")
    clock.t += timedelta(minutes=1)
    assert cache.intraday_due(408065, "5minute")


async def test_outside_market_hours_one_fetch_after_close(env):
    conn, _, clock, cache, _ = env
    clock.t = datetime(2026, 10, 22, 16, 0, tzinfo=IST)
    assert cache.intraday_due(408065, "5minute")
    await cache.run_job(408065, "5minute")
    clock.t += timedelta(hours=3)
    assert not cache.intraday_due(408065, "5minute")
    assert cache.daily_due(408065)
    await cache.run_job(408065, "day")
    assert not cache.daily_due(408065)


def test_candle_demand_prioritises_rows_passing_live_filters(env):
    conn, cfg_idx, clock, cache, _ = env
    run(env, filters={"change_pct": {"min": 0}, "rsi": {"max": 70}}, sort=[{"key": "change_pct", "dir": "desc"}])
    assert [t for t, _ in cache._want] == [408065, 9000001]       # RELIANCE fails the live filter: not fetched
    assert cache.next_job() == (408065, "5minute")
    run(env, filters={"change_pct": {"min": 0}})                  # no indicator needed -> daily only
    assert cache._want == [] and cache.next_job() == (408065, "day")


def test_demand_expires_and_needs_login(env):
    conn, cfg_idx, clock, cache, _ = env
    run(env, filters={"rsi": {"max": 70}})
    assert cache.next_job() is not None
    clock.t += timedelta(seconds=scr.WANT_TTL_S + 1)
    assert cache.next_job() is None
    run(env, filters={"rsi": {"max": 70}})
    cache.logged_in = lambda: False
    assert cache.next_job() is None


def test_saved_screens(env):
    conn, _, clock, *_ = env
    sid = scr.save_screen(conn, "Gappers", {"filters": {"change_pct": {"min": 2}}}, clock())
    assert scr.list_screens(conn)[0]["config"]["filters"] == {"change_pct": {"min": 2.0}}
    with pytest.raises(scr.ScreenerError) as e:
        scr.save_screen(conn, "gappers", {}, clock())
    assert e.value.status == 409
    scr.save_screen(conn, "Gap ups", {"refresh_s": 15}, clock(), sid)
    assert scr.list_screens(conn)[0]["name"] == "Gap ups" and scr.list_screens(conn)[0]["config"]["refresh_s"] == 15
    scr.delete_screen(conn, sid)
    assert scr.list_screens(conn) == []
    with pytest.raises(scr.ScreenerError):
        scr.delete_screen(conn, sid)
