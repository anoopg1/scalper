"""Settings page: .env editing, validation, write-only secret, typed LIVE confirmation, restart."""

import pytest

from kite_scalp import settings_store as ss
from kite_scalp.app import create_app
from kite_scalp.config import load_settings
from tests.fakes import FakeKite, FakeTicker, direct_call, local_client

ENV = """# my notes stay
API_KEY=abc
API_SECRET=supersecret
DRY_RUN=true
CUSTOM_THING=keep-me
"""


@pytest.fixture
def envfile(tmp_path):
    p = tmp_path / ".env"
    p.write_text(ENV)
    return p


def test_read_never_returns_the_secret(envfile):
    v = ss.read(envfile)
    assert v["API_SECRET_SET"] is True and "supersecret" not in repr(v)
    assert v["API_KEY"] == "abc" and v["DRY_RUN"] is True and v["AUTO_SQUAREOFF_TIME"] == "15:10"


def test_update_keeps_comments_unknown_keys_and_order(envfile):
    r = ss.update(envfile, {"AUTO_SQUAREOFF_TIME": "15:05", "API_KEY": "xyz"})
    assert sorted(r["changed"]) == ["API_KEY", "AUTO_SQUAREOFF_TIME"]
    text = envfile.read_text()
    assert text.startswith("# my notes stay\nAPI_KEY=xyz\n") and "CUSTOM_THING=keep-me" in text
    assert "AUTO_SQUAREOFF_TIME=15:05" in text and "API_SECRET=supersecret" in text


def test_blank_secret_keeps_current(envfile):
    assert ss.update(envfile, {"API_SECRET": ""})["changed"] == []
    assert "API_SECRET=supersecret" in envfile.read_text()
    assert ss.update(envfile, {"API_SECRET": "new"})["changed"] == ["API_SECRET (hidden)"]


@pytest.mark.parametrize("change, msg", [
    ({"AUTO_SQUAREOFF_TIME": "3pm"}, "HH:MM"), ({"PORT": "abc"}, "PORT"), ({"DRY_RUN": "maybe"}, "DRY_RUN"),
    ({"TIMEZONE": "UTC"}, "cannot be changed here"), ({"API_KEY": "a\nDRY_RUN=false"}, "line breaks"),
])
def test_invalid_values_are_never_written(envfile, change, msg):
    with pytest.raises(ss.SettingsError, match=msg):
        ss.update(envfile, change)
    assert envfile.read_text() == ENV


def test_going_live_needs_the_typed_phrase(envfile):
    with pytest.raises(ss.SettingsError, match="GO LIVE"):
        ss.update(envfile, {"DRY_RUN": False})
    with pytest.raises(ss.SettingsError):
        ss.update(envfile, {"DRY_RUN": False}, confirm="yes")
    assert ss.update(envfile, {"DRY_RUN": False}, confirm="go live")["live"] is True
    assert "DRY_RUN=false" in envfile.read_text()
    assert ss.update(envfile, {"DRY_RUN": True})["live"] is False        # back to DRY RUN needs no phrase


def make(tmp_path, envfile, restart=None):
    s = load_settings(env_file=tmp_path / "none", environ={"DB_PATH": str(tmp_path / "t.db")})
    return create_app(s, kite_factory=FakeKite, ticker_factory=FakeTicker, call_in_reactor=direct_call,
                      csv_fetcher=lambda u: "", background_tasks=False, on_restart=restart, env_path=envfile)


def test_settings_api_and_restart(tmp_path, envfile):
    calls = []
    with local_client(make(tmp_path, envfile, restart=lambda: calls.append(1))) as c:
        g = c.get("/api/settings").json()
        assert g["values"]["API_KEY"] == "abc" and g["restart_supported"] and "supersecret" not in str(g)
        r = c.put("/api/settings", json={"values": {"DRY_RUN": False}})
        assert r.status_code == 400 and "GO LIVE" in r.json()["detail"]
        r = c.put("/api/settings", json={"values": {"AUTO_SQUAREOFF_TIME": "15:00"}}).json()
        assert r["restart_needed"] and r["changed"] == ["AUTO_SQUAREOFF_TIME"]
        assert c.post("/api/restart").json() == {"restarting": True}
        import time; time.sleep(0.7)
        assert calls == [1]


def test_restart_without_launcher_explains(tmp_path, envfile):
    with local_client(make(tmp_path, envfile)) as c:
        r = c.post("/api/restart")
        assert r.status_code == 409 and "Ctrl+C" in r.json()["detail"]


def test_gateway_settings(envfile, tmp_path):
    key = tmp_path / "kg"
    key.write_text("k")
    with pytest.raises(ss.SettingsError, match="SSH key file not found"):
        ss.update(envfile, {"ORDER_GATEWAY_HOST": "13.200.10.20", "ORDER_GATEWAY_IP": "13.200.10.20",
                            "ORDER_GATEWAY_KEY": str(tmp_path / "missing")})
    with pytest.raises(ss.SettingsError, match="ORDER_GATEWAY_IP"):
        ss.update(envfile, {"ORDER_GATEWAY_HOST": "13.200.10.20"})
    r = ss.update(envfile, {"ORDER_GATEWAY_HOST": "13.200.10.20", "ORDER_GATEWAY_IP": "13.200.10.20",
                            "ORDER_GATEWAY_KEY": str(key)})
    assert set(r["changed"]) == {"ORDER_GATEWAY_HOST", "ORDER_GATEWAY_IP", "ORDER_GATEWAY_KEY"}
    assert ss.read(envfile)["ORDER_GATEWAY_HOST"] == "13.200.10.20"
