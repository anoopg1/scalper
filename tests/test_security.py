"""Cross-site request forgery and DNS-rebinding guards (2026-12-09 audit, finding 1)."""

import pytest
from starlette.websockets import WebSocketDisconnect

from kite_scalp import security
from tests.test_app import env, login  # noqa: F401  (fixtures)

EVIL = "https://evil.example"


@pytest.mark.parametrize("method, headers, ok", [
    ("GET", {"host": "127.0.0.1:8000"}, True),
    ("GET", {"host": "localhost:8000"}, True),
    ("GET", {"host": "[::1]:8000"}, True),
    ("GET", {"host": "evil.example:8000"}, False),                               # DNS rebinding
    ("POST", {"host": "127.0.0.1:8000"}, False),                                 # no app header
    ("POST", {"host": "127.0.0.1:8000", "x-kite-scalp": "1"}, True),
    ("POST", {"host": "127.0.0.1:8000", "x-kite-scalp": "1", "origin": "http://127.0.0.1:8000"}, True),
    ("POST", {"host": "127.0.0.1:8000", "x-kite-scalp": "1", "origin": EVIL}, False),
    ("GET", {"host": "127.0.0.1:8000", "origin": EVIL}, False),                  # cross-site reads too
    ("POST", {"host": "127.0.0.1:8000", "x-kite-scalp": "1", "origin": "null"}, False),
])
def test_check(method, headers, ok):
    assert (security.check(method, headers, security.allowed_hosts("127.0.0.1")) is None) is ok


def test_wildcard_bind_does_not_open_all_hosts():
    assert security.allowed_hosts("0.0.0.0") == security.LOOPBACK


def test_attacks_from_the_audit_are_refused(env):
    _, _, _, client = env
    with client() as c:
        bare = {"x-kite-scalp": ""}                                  # a hostile page cannot add the header
        assert c.post("/api/kill", headers={**bare, "origin": EVIL}).status_code == 403
        assert c.post("/api/logout", headers={**bare, "origin": EVIL}).status_code == 403
        assert c.post("/api/events/1/place", headers=bare).status_code == 403
        r = c.post("/api/watchlists", content='{"name":"planted"}',
                   headers={**bare, "content-type": "text/plain", "origin": EVIL})
        assert r.status_code == 403 and "another website" in r.json()["detail"]
        assert c.get("/api/status", headers={"host": "attacker.example:8000"}).status_code == 403
        assert c.get("/api/watchlists").json() == []                 # nothing was created
        assert c.get("/api/squareoff/runs").json() == []             # the kill switch never ran


def test_own_page_still_works(env):
    _, _, _, client = env
    with client() as c:
        assert c.get("/").status_code == 200
        assert c.post("/api/watchlists", json={"name": "Mine"}).status_code == 201


def test_websocket_from_another_site_is_refused(env):
    _, _, _, client = env
    with client() as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("ws://127.0.0.1:8000/ws", headers={"origin": EVIL}) as ws:
                ws.receive_json()
        with c.websocket_connect("ws://127.0.0.1:8000/ws", headers={"origin": "http://127.0.0.1:8000"}) as ws:
            assert ws.receive_json()["type"] == "prices"
