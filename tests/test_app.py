from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from kiteconnect import KiteConnect
from kiteconnect import exceptions as kex

from kite_scalp.app import create_app
from kite_scalp.config import load_settings
from kite_scalp.db import MIGRATIONS
from tests.fakes import NIFTY50_CSV, FakeKite, FakeTicker, direct_call, local_client

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def __init__(self):
        self.t = datetime(2026, 10, 22, 8, 50, tzinfo=IST)

    def __call__(self):
        return self.t


INDICES_TOML = """
refresh_days = 7
[[index]]
name = "NIFTY 50"
kite_symbol = "NIFTY 50"
csv_url = "https://niftyindices.com/IndexConstituent/ind_nifty50list.csv"
[[index]]
name = "NIFTY AUTO"
kite_symbol = "NIFTY AUTO"
csv_url = "https://niftyindices.com/IndexConstituent/ind_niftyautolist.csv"
"""


def fake_fetch(url):
    if url.endswith("ind_nifty50list.csv"):
        return NIFTY50_CSV
    return "<!DOCTYPE html><html>not found</html>"


@pytest.fixture
def env(tmp_path):
    (tmp_path / "indices.toml").write_text(INDICES_TOML)
    settings = load_settings(
        env_file=tmp_path / "none",
        environ={"DB_PATH": str(tmp_path / "t.sqlite3"), "API_KEY": "k1", "API_SECRET": "s1",
                 "INDICES_CONFIG": str(tmp_path / "indices.toml")},
    )
    clock = Clock()
    fakes = []
    FakeTicker.instances.clear()

    def factory(**kw):
        fakes.append(FakeKite(**kw))
        return fakes[-1]

    def client():
        app = create_app(settings, now=clock, kite_factory=factory, ticker_factory=FakeTicker,
                         call_in_reactor=direct_call, csv_fetcher=fake_fetch,
                         background_tasks=False)
        return local_client(app, follow_redirects=False)

    return settings, clock, fakes, client


def login(c):
    r = c.get("/login/callback", params={"request_token": "req1", "status": "success",
                                          "action": "login"})
    assert r.status_code == 303


def test_health_reports_mode_without_secrets(env):
    _, _, _, client = env
    with client() as c:
        body = c.get("/api/health").json()
        assert body["dry_run"] is True and body["schema_version"] == len(MIGRATIONS)
        assert "s1" not in str(body)
        assert c.get("/").status_code == 200


def test_order_endpoints_are_blocked_in_tests():
    with pytest.raises(AssertionError, match="live KiteConnect.place_order"):
        KiteConnect(api_key="x").place_order(variety="regular")


def test_login_redirects_to_kite(env):
    _, _, _, client = env
    with client() as c:
        r = c.get("/login")
        assert r.status_code == 307
        assert r.headers["location"].startswith("https://kite.zerodha.com/connect/login?api_key=k1")


def test_login_needs_credentials(tmp_path):
    settings = load_settings(env_file=tmp_path / "none", environ={"DB_PATH": str(tmp_path / "x")})
    app = create_app(settings, kite_factory=FakeKite, ticker_factory=FakeTicker,
                     call_in_reactor=direct_call, csv_fetcher=fake_fetch, background_tasks=False)
    with local_client(app) as c:
        assert c.get("/login").status_code == 400
        assert c.get("/api/status").json()["has_credentials"] is False


def test_callback_stores_token_and_status_shows_logged_in(env):
    _, _, fakes, client = env
    with client() as c:
        assert c.get("/api/status").json()["login_needed"] is True
        login(c)
        s = c.get("/api/status").json()
        assert s["login_needed"] is False
        assert s["user_id"] == "AB1234" and s["user_name"] == "Test User"
        assert s["token_expires_at"] == "2026-10-23T06:00:00+05:30"
        assert fakes[0].calls[0] == ("generate_session", ("req1", "s1"))


def test_callback_rejects_failed_login(env):
    _, _, _, client = env
    with client() as c:
        assert c.get("/login/callback", params={"status": "cancelled"}).status_code == 400
        r = c.get("/login/callback", params={"request_token": "bad", "status": "success"})
        assert r.status_code == 400 and "Login failed" in r.text
        assert c.get("/api/status").json()["login_needed"] is True


def test_pasted_request_token_logs_in(env):
    _, _, _, client = env
    with client() as c:
        s = c.post("/api/login", json={"request_token": " req2 "}).json()
        assert s["login_needed"] is False


def test_token_survives_restart_until_0600(env):
    _, clock, fakes, client = env
    with client() as c:
        login(c)
    clock.t += timedelta(hours=10)
    with client() as c:
        assert c.get("/api/status").json()["login_needed"] is False
        assert fakes[-1].access_token == "access-req1"
        clock.t = datetime(2026, 10, 23, 6, 0, tzinfo=IST)
        assert c.get("/api/status").json()["login_needed"] is True
        assert c.get("/api/profile").status_code == 401


def test_token_rejected_by_kite_means_login_needed(env):
    _, _, fakes, client = env
    with client() as c:
        login(c)
        fakes[0].fail["profile"] = kex.TokenException("Incorrect access_token", 403)
        r = c.get("/api/profile")
        assert r.status_code == 401 and r.json()["error"]["kind"] == "TOKEN"
        assert c.get("/api/status").json()["login_needed"] is True


def test_read_only_endpoints(env):
    _, _, fakes, client = env
    with client() as c:
        login(c)
        assert c.get("/api/profile").json()["user_id"] == "AB1234"
        assert c.get("/api/margins?segment=equity").json()["net"] == 100000.0
        assert c.get("/api/margins?segment=fx").status_code == 400
        ltp = c.get("/api/ltp", params=[("i", "NSE:INFY"), ("i", "nse:tcs,NSE:NIFTY 50")]).json()
        assert set(ltp) == {"NSE:INFY", "NSE:TCS", "NSE:NIFTY 50"}
        assert "NSE:INFY" in c.get("/api/quote?i=NSE:INFY").json()
        assert c.get("/api/ltp").status_code == 400
        assert c.get("/api/ltp?i=INFY").status_code == 400
        assert not any(name in ("place_order", "modify_order", "cancel_order")
                       for name, _ in fakes[0].calls)


def test_ip_rejection_is_reported_with_hint(env):
    _, _, fakes, client = env
    with client() as c:
        login(c)
        fakes[0].fail["margins"] = kex.PermissionException("Request from IP 1.2.3.4 not allowed", 403)
        r = c.get("/api/margins")
        assert r.status_code == 403
        assert r.json()["error"]["kind"] == "IP_NOT_ALLOWED"
        assert "static IP" in r.json()["error"]["hint"]
        assert c.get("/api/status").json()["api"]["last_error"]["kind"] == "IP_NOT_ALLOWED"


def test_network_failure_shows_api_unreachable(env):
    import requests

    _, _, fakes, client = env
    with client() as c:
        login(c)
        fakes[0].fail["ltp"] = requests.ConnectionError("down")
        assert c.get("/api/ltp?i=NSE:INFY").status_code == 503
        assert c.get("/api/status").json()["api"]["reachable"] is False


def test_instrument_refresh_and_search(env):
    _, _, fakes, client = env
    with client() as c:
        assert c.post("/api/instruments/refresh").status_code == 401
        login(c)
        assert c.post("/api/instruments/refresh").json() == {"NSE": 3, "NFO": 2}
        s = c.get("/api/status").json()["instruments"]
        assert s["counts"] == {"NSE": 3, "NFO": 2} and s["fetched_on"]["NSE"] == "2026-10-22"
        hits = c.get("/api/instruments/search?q=RELI").json()
        assert hits[0]["key"] == "NSE:RELIANCE" and hits[0]["tick_size"] == "0.1"
        assert c.get("/api/instruments/search?q=x&exchange=MCX").status_code == 400


# ---------------------------------------------------------------- Stage 3


def test_ticker_follows_login_and_logout(env):
    _, _, _, client = env
    with client() as c:
        assert FakeTicker.instances == []  # no token, no socket
        login(c)
        kws = FakeTicker.instances[-1]
        assert kws.access_token == "access-req1" and kws.connect_calls == 1
        assert c.get("/api/status").json()["websocket"]["connected"] is False
        c.post("/api/logout")
        assert kws.closed


def test_persisted_token_starts_ticker_on_startup(env):
    _, _, _, client = env
    with client() as c:
        login(c)
    FakeTicker.instances.clear()
    with client():
        assert FakeTicker.instances[-1].access_token == "access-req1"


def test_watchlist_crud_endpoints(env):
    _, _, _, client = env
    with client() as c:
        login(c)
        c.post("/api/instruments/refresh")
        wid = c.post("/api/watchlists", json={"name": "Morning"}).json()["id"]
        assert c.post("/api/watchlists", json={"name": "morning"}).status_code == 409
        assert c.post("/api/watchlists", json={"name": " "}).status_code == 400
        assert c.patch(f"/api/watchlists/{wid}", json={"name": "Open"}).status_code == 200
        item = c.post(f"/api/watchlists/{wid}/items",
                      json={"exchange": "NFO", "tradingsymbol": "NIFTY26OCTFUT"}).json()["id"]
        assert c.post(f"/api/watchlists/{wid}/items",
                      json={"exchange": "NSE", "tradingsymbol": "ZZZ"}).status_code == 404
        (w,) = c.get("/api/watchlists").json()
        assert w["name"] == "Open" and w["items"][0]["key"] == "NFO:NIFTY26OCTFUT"
        assert c.delete(f"/api/watchlists/{wid}/items/{item}").status_code == 204
        assert c.delete(f"/api/watchlists/{wid}").status_code == 204
        assert c.get("/api/watchlists").json() == []
        assert c.delete(f"/api/watchlists/{wid}").status_code == 404


def test_watchlist_changes_update_ticker_subscriptions(env):
    _, _, _, client = env
    with client() as c:
        login(c)
        c.post("/api/instruments/refresh")
        kws = FakeTicker.instances[-1]
        kws.fire_connect()
        wid = c.post("/api/watchlists", json={"name": "W"}).json()["id"]
        kws.sent.clear()
        item = c.post(f"/api/watchlists/{wid}/items",
                      json={"exchange": "NFO", "tradingsymbol": "NIFTY26OCTFUT"}).json()["id"]
        assert ("subscribe", [9000001]) in kws.sent
        c.delete(f"/api/watchlists/{wid}/items/{item}")
        assert ("unsubscribe", [9000001]) in kws.sent


def test_indices_refresh_and_view(env):
    _, _, _, client = env
    with client() as c:
        login(c)
        c.post("/api/instruments/refresh")
        result = c.post("/api/indices/refresh").json()
        assert result["NIFTY 50"] == 3
        assert "not a constituent CSV" in result["NIFTY AUTO"]["error"]
        n50, auto = c.get("/api/indices").json()
        assert n50["instrument_token"] == 256265
        assert [m["symbol"] for m in n50["constituents"]] == ["INFY", "NOTINKITE", "RELIANCE"]
        assert n50["constituents"][1]["instrument_token"] is None
        assert auto["constituents"] == [] and "not a constituent CSV" in auto["error"]


def test_raw_csv_is_kept_for_audit(env):
    settings, _, _, client = env
    with client() as c:
        c.post("/api/indices/refresh")
    saved = settings.db_path.parent / "constituents" / "ind_nifty50list.csv"
    assert saved.read_text(encoding="utf-8") == NIFTY50_CSV


def test_browser_websocket_gets_snapshot_and_ticks(env):
    _, _, _, client = env
    with client() as c:
        login(c)
        state = c.app.state.s
        state.prices.update_from_ticks([{"instrument_token": 408065, "last_price": 1500.0,
                                         "ohlc": {"close": 1485.0}}])
        with c.websocket_connect("ws://127.0.0.1:8000/ws") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "prices"
            assert snap["data"]["408065"]["ltp"] == 1500.0
            assert snap["data"]["408065"]["change"] == pytest.approx(1.0101, rel=1e-3)


async def test_seed_prices_uses_rest_quote_for_missing_tokens(env):
    _, _, fakes, client = env
    with client() as c:
        login(c)
        c.post("/api/instruments/refresh")
        c.post("/api/indices/refresh")
        state = c.app.state.s
        c.portal.call(state.seed_prices)
        quoted = [args for name, args in fakes[0].calls if name == "quote"]
        assert quoted and {"NSE:NIFTY 50", "NSE:INFY", "NSE:RELIANCE"} <= set(quoted[-1])
        assert state.prices.missing({256265, 408065, 738561}) == set()


# ---------------------------------------------------------------- Stage 4


def _ready(c):
    login(c)
    c.post("/api/instruments/refresh")


NEW_EVENT = {"exchange": "NSE", "tradingsymbol": "RELIANCE", "side": "LONG", "limit_price": "1209.0",
             "sizing_mode": "AUTO", "capital": "10000"}


def test_event_preview_create_modify_remove(env):
    _, _, _, client = env
    with client() as c:
        _ready(c)
        prev = c.post("/api/events/preview", json=NEW_EVENT).json()
        assert prev["quantity"] == 41 and prev["tick_size"] == "0.1"
        assert c.post("/api/events/preview", json={**NEW_EVENT, "limit_price": "1209.05"}).status_code == 400
        assert c.get("/api/events").json() == []
        ev = c.post("/api/events", json=NEW_EVENT).json()
        assert ev["side"] == "LONG" and ev["quantity"] == 41
        ev = c.patch(f"/api/events/{ev['id']}", json={"limit_price": "1000.0", "sl_pct": "0.4"}).json()
        assert ev["quantity"] == 50 and ev["sl_pct"] == "0.4"
        assert c.patch(f"/api/events/{ev['id']}", json={"capital": "1"}).status_code == 400
        assert c.delete(f"/api/events/{ev['id']}").status_code == 204
        assert c.get("/api/events").json() == []


def test_margin_endpoint_and_insufficient_margin_blocks_order(env):
    _, _, fakes, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        m = c.get(f"/api/events/{ev['id']}/margin").json()
        assert m["sufficient"] is True and float(m["required"]) == pytest.approx(41 * 1209 / 5)
        fakes[0].available_margin = 5000.0
        r = c.post(f"/api/events/{ev['id']}/place")
        assert r.status_code == 409 and "Insufficient margin" in r.json()["detail"]
        assert c.get("/api/trades").json() == [] and len(c.get("/api/events").json()) == 1


def test_buy_moves_row_to_positions_and_full_flow(env):
    _, _, _, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        tid = c.post(f"/api/events/{ev['id']}/place").json()["trade_id"]
        assert c.get("/api/events").json() == []           # row moved off the Event Page
        state = c.app.state.s
        c.portal.call(state.engine.wait_idle)
        (t,) = c.get("/api/trades").json()
        assert t["id"] == tid and t["status"] == "PENDING" and t["cancellable"] and t["dry_run"]

        # simulate a partial fill, then the rest, then the target
        entry = t["entry"]["order_id"]
        assert c.post("/api/sim/fill", json={"order_id": entry, "quantity": 20}).status_code == 200
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        assert t["status"] == "PARTIAL" and t["target"]["quantity"] == 20 and t["stoploss"]["quantity"] == 20
        c.post("/api/sim/fill", json={"order_id": entry, "quantity": 21})
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        assert t["status"] == "OPEN" and t["target"]["quantity"] == 41
        c.post("/api/sim/fill", json={"order_id": t["target"]["order_id"], "quantity": 41})
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        assert t["status"] == "CLOSED" and t["stoploss"]["status"] == "CANCELLED"
        assert float(t["realized_pnl"]) == pytest.approx(41 * (1215.1 - 1209.0))
        kinds = [a["kind"] for a in c.get("/api/audit").json()]
        assert "ENTRY_PLACED" in kinds and "LEG_PLACED" in kinds and "LEG_CANCEL" in kinds


def test_cancel_unfilled_entry_via_api(env):
    _, _, _, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        tid = c.post(f"/api/events/{ev['id']}/place").json()["trade_id"]
        c.portal.call(c.app.state.s.engine.wait_idle)
        assert c.post(f"/api/trades/{tid}/cancel").status_code == 200
        c.portal.call(c.app.state.s.engine.wait_idle)
        assert c.get("/api/trades").json()[0]["status"] == "CANCELLED"
        assert c.post(f"/api/trades/{tid}/cancel").status_code == 409


def test_place_requires_login(env):
    _, _, _, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        c.post("/api/logout")
        assert c.post(f"/api/events/{ev['id']}/place").status_code == 401
        assert c.get("/api/trades").json() == []


def test_sim_fill_validation(env):
    _, _, _, client = env
    with client() as c:
        assert c.post("/api/sim/fill", json={"order_id": "nope", "quantity": 1}).status_code == 404


# ---------------------------------------------------------------- Stage 5


def test_kill_switch_endpoint_and_resume(env):
    _, _, _, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        c.post(f"/api/events/{ev['id']}/place")
        state = c.app.state.s
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        c.post("/api/sim/fill", json={"order_id": t["entry"]["order_id"], "quantity": 41})
        c.portal.call(state.engine.wait_idle)

        run = c.post("/api/kill").json()
        assert run["kind"] == "KILL" and run["status"] == "DONE"
        assert any(a["action"] == "exit" and a["status"] == "filled" for a in run["actions"])
        assert c.get("/api/trades").json()[0]["status"] == "CLOSED"
        s = c.get("/api/status").json()["trading"]
        assert "kill switch" in s["entry_block"] and s["halt"]["kind"] == "KILL"

        ev2 = c.post("/api/events", json=NEW_EVENT).json()
        r = c.post(f"/api/events/{ev2['id']}/place")
        assert r.status_code == 409 and "blocked" in r.json()["detail"]
        assert c.post("/api/resume").json()["entry_block"] is None
        assert c.post(f"/api/events/{ev2['id']}/place").status_code == 201
        assert c.get("/api/squareoff/runs").json()[0]["kind"] == "KILL"


def test_entries_blocked_after_squareoff_time(env):
    _, clock, _, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        clock.t = clock.t.replace(hour=15, minute=10)
        r = c.post(f"/api/events/{ev['id']}/place")
        assert r.status_code == 409 and "15:10" in r.json()["detail"]
        assert "15:10" in c.get("/api/status").json()["trading"]["entry_block"]


# ---------------------------------------------------------------- Stage 6


def test_startup_reconcile_report_and_ack(env):
    _, _, _, client = env
    with client() as c:
        rep = c.get("/api/reconcile").json()
        assert rep["status"] == "OK" and rep["acknowledged"]
        s = c.get("/api/status").json()
        assert s["reconcile"]["status"] == "OK" and s["protection"]["ok"] is True
        assert c.post("/api/reconcile").json()["status"] == "OK"
        assert c.post("/api/reconcile/ack").status_code == 200
        assert c.get("/api/protection").json()["ok"] is True


def test_mismatch_at_startup_blocks_entries_until_ack(env):
    settings, _, _, client = env
    with client() as c:
        _ready(c)
        state = c.app.state.s
        oid = c.portal.call(lambda: state.broker.place_order(
            exchange="NSE", tradingsymbol="INFY", instrument_token=408065, transaction_type="BUY",
            quantity=3, order_type="LIMIT", price=__import__("decimal").Decimal("100")))
        assert oid
    with client() as c:                                   # restart: the manual order is found
        rep = c.get("/api/reconcile").json()
        assert rep["status"] == "MISMATCH" and rep["items"][0]["kind"] == "UNKNOWN_ORDER"
        ev = c.post("/api/events", json=NEW_EVENT).json()
        r = c.post(f"/api/events/{ev['id']}/place")
        assert r.status_code == 409 and "startup check" in r.json()["detail"]
        c.post("/api/reconcile/ack")
        assert c.post(f"/api/events/{ev['id']}/place").status_code == 201


# ---------------------------------------------------------------- live mode (fake Kite only)


@pytest.fixture
def live_env(tmp_path):
    (tmp_path / "indices.toml").write_text(INDICES_TOML)
    settings = load_settings(
        env_file=tmp_path / "none",
        environ={"DB_PATH": str(tmp_path / "t.sqlite3"), "API_KEY": "k1", "API_SECRET": "s1",
                 "INDICES_CONFIG": str(tmp_path / "indices.toml"), "DRY_RUN": "false"})
    fakes = []
    FakeTicker.instances.clear()

    def factory(**kw):
        fakes.append(FakeKite(**kw))
        return fakes[-1]

    app = create_app(settings, now=Clock(), kite_factory=factory, ticker_factory=FakeTicker,
                     call_in_reactor=direct_call, csv_fetcher=fake_fetch, background_tasks=False)
    return local_client(app, follow_redirects=False), fakes


def test_live_mode_end_to_end_with_fake_kite(live_env):
    client, fakes = live_env
    with client as c:
        s = c.get("/api/status").json()
        assert s["mode"] == "LIVE"
        assert s["reconcile"]["status"] == "PENDING"        # no session yet: waits for login
        assert "log in to Kite first" in s["trading"]["entry_block"]
        login(c)                                             # login re-runs the startup check
        assert c.get("/api/reconcile").json()["status"] == "OK"
        c.post("/api/instruments/refresh")
        ev = c.post("/api/events", json=NEW_EVENT).json()
        assert c.post(f"/api/events/{ev['id']}/place").status_code == 201
        kite = fakes[0]
        (entry,) = [a[0] for n, a in kite.calls if n == "place_order"]
        assert (entry["product"], entry["order_type"], entry["variety"], entry["quantity"]) == ("MIS", "LIMIT", "regular", 41)

        # the exchange fills the entry; Kite pushes the update over the ticker socket
        kws = FakeTicker.instances[-1]
        upd = kite.exchange_fill("KITE0001", 41, 1209.0)
        kws.on_order_update(kws, upd)
        state = c.app.state.s
        c.portal.call(state.engine.wait_idle)
        legs = [a[0] for n, a in kite.calls if n == "place_order"][1:]
        assert {(p["order_type"], p["transaction_type"], p["quantity"]) for p in legs} == \
            {("LIMIT", "SELL", 41), ("SL", "SELL", 41)}
        assert c.post("/api/sim/fill", json={"order_id": "KITE0001", "quantity": 1}).status_code == 403
        t = c.get("/api/trades").json()[0]
        assert t["status"] == "OPEN" and t["dry_run"] is False


# ---------------------------------------------------------------- Journal


def test_journal_api_charges_and_csv(env):
    _, _, fakes, client = env
    with client() as c:
        _ready(c)
        ev = c.post("/api/events", json=NEW_EVENT).json()
        tid = c.post(f"/api/events/{ev['id']}/place").json()["trade_id"]
        state = c.app.state.s
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        c.post("/api/sim/fill", json={"order_id": t["entry"]["order_id"], "quantity": 41})
        c.portal.call(state.engine.wait_idle)
        t = c.get("/api/trades").json()[0]
        c.post("/api/sim/fill", json={"order_id": t["target"]["order_id"], "quantity": 41})
        c.portal.call(state.engine.wait_idle)

        assert c.post("/api/journal/charges").json()["updated"] == {str(tid): "21.00"}   # 2 orders x 10.50
        (note_call,) = [a[0] for n, a in fakes[0].calls if n == "get_virtual_contract_note"]
        assert [(p["transaction_type"], p["quantity"], p["product"]) for p in note_call] == \
            [("BUY", 41, "MIS"), ("SELL", 41, "MIS")]
        j = c.get("/api/journal?mode=dry").json()
        (s,) = j["trades"]
        assert s["exit_type"] == "target" and s["charges"] == "21.00"
        assert D(s["net_pnl"]) == D(s["gross_pnl"]) - 21
        assert j["stats"]["closed"] == 1 and j["stats"]["wins"] == 1
        assert c.get("/api/journal?mode=live").json()["trades"] == []
        assert c.post("/api/journal/charges").json()["updated"] == {}                     # only once

        d = c.get(f"/api/journal/{tid}").json()
        assert d["events"][0]["kind"] == "PLACED" and any(e["kind"] == "CHARGES" for e in d["events"])
        assert c.patch(f"/api/journal/{tid}", json={"notes": "clean", "tags": ["orb"]}).json()["tags"] == ["orb"]
        assert c.get("/api/journal?tag=orb").json()["trades"][0]["notes"] == "clean"

        r = c.get("/api/journal.csv?mode=dry")
        assert r.headers["content-type"].startswith("text/csv") and "attachment" in r.headers["content-disposition"]
        assert r.text.splitlines()[1].startswith(f"{tid},DRY_RUN,")
        assert c.get("/api/journal/999").status_code == 404


# ---------------------------------------------------------------- Screener


def test_screener_api_and_saved_screens(env):
    _, _, fakes, client = env
    with client() as c:
        _ready(c)
        c.post("/api/indices/refresh")
        state = c.app.state.s
        state.prices.update_from_ticks([
            {"instrument_token": 408065, "last_price": 102.0, "volume_traded": 3000, "average_traded_price": 101.0,
             "ohlc": {"open": 100, "high": 103, "low": 99, "close": 100}},
            {"instrument_token": 738561, "last_price": 1190.0, "volume_traded": 500, "average_traded_price": 1195.0,
             "ohlc": {"open": 1200, "high": 1210, "low": 1185, "close": 1200}}])
        meta = c.get("/api/screener/meta").json()
        assert "rsi" in meta["fields"] and meta["indices"][0]["kite_symbol"] == "NIFTY 50"
        r = c.post("/api/screener/run", json={"filters": {"change_pct": {"min": 0}},
                                              "sort": [{"key": "change_pct", "dir": "desc"}]}).json()
        assert [x["tradingsymbol"] for x in r["rows"]] == ["INFY"] and r["universe"] == 2
        assert r["rows"][0]["tick_size"] == "0.05"                  # enough to open the Event form
        assert c.post("/api/screener/run", json={"refresh_s": 0}).status_code == 400
        sid = c.post("/api/screens", json={"name": "Up movers", "config": r["config"]}).json()["id"]
        assert c.get("/api/screens").json()[0]["name"] == "Up movers"
        assert c.put(f"/api/screens/{sid}", json={"name": "Movers", "config": {}}).status_code == 200
        assert c.delete(f"/api/screens/{sid}").status_code == 204
        assert not any(n in ("place_order", "modify_order", "cancel_order") for n, _ in fakes[0].calls)


def test_live_kill_switch_without_login_is_refused(live_env):
    client, _ = live_env
    with client as c:
        r = c.post("/api/kill")
        assert r.status_code == 409 and "Not logged in" in r.json()["detail"]
        s = c.get("/api/status").json()
        assert s["trading"]["halt"] is None and s["trading"]["auto_blocked"] is None


# ---------------------------------------------------------------- trade history copies


def test_history_copy_runs_when_history_changes(tmp_path):
    from kite_scalp.app import create_app
    cloud = tmp_path / "icloud"
    cloud.mkdir()
    s = load_settings(env_file=tmp_path / "none", environ={"DB_PATH": str(tmp_path / "data" / "t.db"),
                                                           "CLOUD_DIR": str(cloud)})
    app = create_app(s, kite_factory=FakeKite, ticker_factory=FakeTicker, call_in_reactor=direct_call,
                     csv_fetcher=fake_fetch, background_tasks=False)
    with local_client(app) as c:
        st = c.app.state.s
        h = c.post("/api/history/sync").json()
        assert h["problem"] is None and h["last_ok"]
        target = st.history_target
        assert (target / "history" / "trades.csv").exists() and (target / "backups").is_dir()
        assert (tmp_path / "data" / "backups").is_dir()
        first = h["last_ok"]
        clock_calls = c.portal.call(st.sync_history)                    # nothing changed: no new copy
        assert clock_calls["last_ok"] == first
        c.post("/api/watchlists", json={"name": "W"})                    # not trade history: still skipped
        assert c.portal.call(st.sync_history)["last_ok"] == first
        assert c.get("/api/status").json()["history"]["folder"] == str(target)


def test_no_cloud_folder_is_warned(tmp_path):
    from kite_scalp.app import create_app
    s = load_settings(env_file=tmp_path / "none", environ={"DB_PATH": str(tmp_path / "t.db"), "CLOUD_DIR": "off"})
    app = create_app(s, kite_factory=FakeKite, ticker_factory=FakeTicker, call_in_reactor=direct_call,
                     csv_fetcher=fake_fetch, background_tasks=False)
    with local_client(app) as c:
        assert "only on this computer" in c.get("/api/status").json()["history"]["problem"]


def test_live_app_routes_orders_through_the_gateway(tmp_path, monkeypatch):
    from kite_scalp import order_gateway as og
    from kite_scalp.app import create_app
    monkeypatch.setattr(og, "public_ip_via", lambda proxy: "13.200.10.20")
    clients = []

    def factory(**kw):
        clients.append(FakeKite(**kw))
        return clients[-1]
    s = load_settings(env_file=tmp_path / "none", environ={
        "DB_PATH": str(tmp_path / "t.db"), "API_KEY": "k1", "API_SECRET": "s1", "DRY_RUN": "false",
        "ORDER_PROXY": "socks5h://127.0.0.1:1080", "ORDER_GATEWAY_IP": "13.200.10.20", "CLOUD_DIR": "off"})
    app = create_app(s, now=Clock(), kite_factory=factory, ticker_factory=FakeTicker, call_in_reactor=direct_call,
                     csv_fetcher=fake_fetch, background_tasks=False)
    with local_client(app, follow_redirects=False) as c:
        state = c.app.state.s
        assert state.broker.kite is not state.gateway.client_for_orders()
        assert c.get("/api/status").json()["order_gateway"]["ok"] is False      # not checked yet
        r = c.post("/api/gateway/test").json()
        assert r["ok"] and r["ip"] == "13.200.10.20"
        assert c.get("/api/status").json()["order_gateway"]["expected_ip"] == "13.200.10.20"
