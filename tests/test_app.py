from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from kiteconnect import KiteConnect
from kiteconnect import exceptions as kex

from kite_scalp.app import create_app
from kite_scalp.config import load_settings
from tests.fakes import FakeKite

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def __init__(self):
        self.t = datetime(2026, 10, 22, 8, 50, tzinfo=IST)

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    settings = load_settings(
        env_file=tmp_path / "none",
        environ={"DB_PATH": str(tmp_path / "t.sqlite3"), "API_KEY": "k1", "API_SECRET": "s1"},
    )
    clock = Clock()
    fakes = []

    def factory(**kw):
        fakes.append(FakeKite(**kw))
        return fakes[-1]

    def client():
        app = create_app(settings, now=clock, kite_factory=factory, background_tasks=False)
        return TestClient(app, follow_redirects=False)

    return settings, clock, fakes, client


def login(c):
    r = c.get("/login/callback", params={"request_token": "req1", "status": "success",
                                          "action": "login"})
    assert r.status_code == 303


def test_health_reports_mode_without_secrets(env):
    _, _, _, client = env
    with client() as c:
        body = c.get("/api/health").json()
        assert body["dry_run"] is True and body["schema_version"] == 1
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
    with TestClient(create_app(settings, kite_factory=FakeKite, background_tasks=False)) as c:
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
        assert c.post("/api/instruments/refresh").json() == {"NSE": 3, "NFO": 1}
        s = c.get("/api/status").json()["instruments"]
        assert s["counts"] == {"NSE": 3, "NFO": 1} and s["fetched_on"]["NSE"] == "2026-10-22"
        hits = c.get("/api/instruments/search?q=RELI").json()
        assert hits[0]["key"] == "NSE:RELIANCE" and hits[0]["tick_size"] == "0.1"
        assert c.get("/api/instruments/search?q=x&exchange=MCX").status_code == 400
