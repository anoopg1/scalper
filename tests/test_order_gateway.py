"""Order gateway: orders leave only from the registered static IP, through an SSH tunnel."""

import asyncio
import socket
import struct
import threading
from datetime import datetime, timedelta
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

import pytest
import requests

from kite_scalp import order_gateway as og
from kite_scalp.broker import BrokerError, LiveBroker
from kite_scalp.config import ConfigError, load_settings
from kite_scalp.kite_client import KiteGateway
from kite_scalp.kite_errors import ErrorKind
from kite_scalp.throttle import RateLimiter
from tests.fakes import FakeKite

IST = ZoneInfo("Asia/Kolkata")
STATIC = "13.200.10.20"


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 9, 10, 0, tzinfo=IST)

    def __call__(self):
        return self.t


class FakeProc:
    def __init__(self, cmd):
        self.cmd, self.code, self.stderr = cmd, None, None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15


@pytest.fixture(autouse=True)
def no_warmup_wait(monkeypatch):
    monkeypatch.setattr(og, "TUNNEL_WARMUP_S", (0, 0))


def cfg(**kw):
    base = dict(host="13.200.10.20", user="ubuntu", key_path="", expected_ip=STATIC)
    return og.GatewayConfig(**{**base, **kw})


# ---------------------------------------------------------------- configuration

def test_settings_require_the_registered_ip(tmp_path):
    with pytest.raises(ConfigError, match="ORDER_GATEWAY_IP"):
        load_settings(env_file=tmp_path / "x", environ={"ORDER_GATEWAY_HOST": "13.200.10.20"})
    with pytest.raises(ConfigError, match="plain host"):
        load_settings(env_file=tmp_path / "x", environ={"ORDER_GATEWAY_HOST": "x; rm -rf /",
                                                        "ORDER_GATEWAY_IP": STATIC})
    s = load_settings(env_file=tmp_path / "x", environ={"ORDER_GATEWAY_HOST": "13.200.10.20",
                                                        "ORDER_GATEWAY_IP": STATIC, "ORDER_GATEWAY_KEY": "~/.ssh/kg"})
    cmd = s.gateway.ssh_command()
    assert cmd[:4] == ["ssh", "-N", "-D", "127.0.0.1:1080"] and cmd[-1] == "ubuntu@13.200.10.20"
    assert "BatchMode=yes" in cmd and "ExitOnForwardFailure=yes" in cmd
    assert not load_settings(env_file=tmp_path / "x", environ={}).gateway.enabled


# ---------------------------------------------------------------- health and supervision

async def test_ok_only_when_traffic_leaves_from_registered_ip():
    clock, procs = Clock(), []
    g = og.OrderGateway(cfg(), clock, spawn=lambda c: procs.append(FakeProc(c)) or procs[-1], check_ip=lambda p: STATIC)
    with pytest.raises(og.GatewayDown):
        g.require()                                        # nothing checked yet
    assert (await g.check())["ok"] and g.state["ip"] == STATIC
    g.require()
    assert procs[0].cmd[-1] == "ubuntu@13.200.10.20" and g.proxies["https"] == "socks5h://127.0.0.1:1080"

    g._check_ip = lambda p: "223.181.10.39"                 # e.g. the tunnel silently fell back
    assert not (await g.check())["ok"]
    with pytest.raises(og.GatewayDown, match="not the registered"):
        g.require()


async def test_check_goes_stale():
    clock = Clock()
    g = og.OrderGateway(cfg(), clock, spawn=FakeProc, check_ip=lambda p: STATIC)
    await g.check()
    clock.t += timedelta(seconds=og.HEALTHY_FOR_S + 1)
    with pytest.raises(og.GatewayDown):
        g.require()


async def test_unreachable_and_tunnel_restart():
    clock, procs = Clock(), []

    def boom(p):
        raise requests.ConnectionError("proxy refused")
    g = og.OrderGateway(cfg(), clock, spawn=lambda c: procs.append(FakeProc(c)) or procs[-1], check_ip=boom)
    s = await g.check()
    assert not s["ok"] and "cannot reach" in s["error"]
    procs[0].code = 255                                    # ssh died (network change, server reboot)
    await g.check()
    assert len(procs) == 2                                 # restarted
    g.stop()
    assert procs[1].code == -15


async def test_existing_proxy_needs_no_tunnel():
    spawned = []
    g = og.OrderGateway(cfg(host="", proxy_url="socks5h://127.0.0.1:9999"), Clock(), spawn=spawned.append,
                        check_ip=lambda p: STATIC)
    assert (await g.check())["ok"] and spawned == [] and g.proxies["https"] == "socks5h://127.0.0.1:9999"


# ---------------------------------------------------------------- live broker

def live(order_gateway):
    g = KiteGateway("k", "s", now=Clock(), kite_factory=FakeKite)
    g.set_access_token("tok")
    order_client = FakeKite(api_key="k", proxies=order_gateway.proxies)
    b = LiveBroker(g, Clock(), limiter=RateLimiter(1000, 1.0), order_client=order_client, order_gateway=order_gateway)
    return b, g._kite, order_client


async def place(b):
    return await b.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="BUY",
                               quantity=1, order_type="LIMIT", price=D("100"), tag="ks1E")


async def test_orders_refused_while_gateway_unconfirmed():
    g = og.OrderGateway(cfg(), Clock(), spawn=FakeProc, check_ip=lambda p: "223.181.10.39")
    await g.check()
    b, main, orders = live(g)
    with pytest.raises(BrokerError) as e:
        await place(b)
    assert e.value.kind is ErrorKind.GATEWAY and "not sent" in str(e.value)
    assert [n for n, _ in orders.calls] == [] and [n for n, _ in main.calls] == []


async def test_orders_use_the_gateway_client_with_the_current_token():
    g = og.OrderGateway(cfg(), Clock(), spawn=FakeProc, check_ip=lambda p: STATIC)
    await g.check()
    b, main, orders = live(g)
    assert await place(b) == "KITE0001"
    assert [n for n, _ in orders.calls] == ["place_order"] and "place_order" not in [n for n, _ in main.calls]
    assert orders.access_token == "tok"                    # token copied from the logged-in client
    await b.positions()
    assert [n for n, _ in main.calls] == ["positions"]     # reads go direct


# ---------------------------------------------------------------- a real SOCKS5 hop

class _Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"13.200.10.20"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _socks5_server(seen):
    """Minimal SOCKS5 (no auth, CONNECT) relay, like the one `ssh -D` provides."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()

    def relay(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            b.close()

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(262)                                     # greeting
            c.sendall(b"\x05\x00")
            hdr = c.recv(4)
            if hdr[3] == 3:
                n = c.recv(1)[0]
                host = c.recv(n).decode()
            else:
                host = socket.inet_ntoa(c.recv(4))
            port = struct.unpack(">H", c.recv(2))[0]
            seen.append((host, port))
            up = socket.create_connection((host, port))
            c.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + struct.pack(">H", 0))
            threading.Thread(target=relay, args=(c, up), daemon=True).start()
            threading.Thread(target=relay, args=(up, c), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return srv


def test_requests_really_travel_through_the_socks_proxy():
    http = HTTPServer(("127.0.0.1", 0), _Hello)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    seen = []
    socks = _socks5_server(seen)
    proxy = f"socks5h://127.0.0.1:{socks.getsockname()[1]}"
    original = og.IP_CHECK_URL
    try:
        og.IP_CHECK_URL = f"http://localhost:{http.server_port}/"
        assert og.public_ip_via(proxy) == STATIC
        assert seen == [("localhost", http.server_port)]    # socks5h: the name was resolved at the proxy
    finally:
        og.IP_CHECK_URL = original
        http.shutdown()
        socks.close()


async def test_first_check_waits_for_a_new_tunnel_to_connect():
    calls = []

    def slow_ssh(p):                                       # ssh needs a moment before the proxy answers
        calls.append(p)
        if len(calls) < 3:
            raise requests.ConnectionError("proxy not up yet")
        return STATIC
    g = og.OrderGateway(cfg(), Clock(), spawn=FakeProc, check_ip=slow_ssh)
    assert (await g.check())["ok"] and len(calls) == 3   # no false "DOWN" at startup
    assert (await g.check())["ok"] and len(calls) == 4   # an already-running tunnel is checked once


async def test_orders_refused_at_once_when_the_tunnel_dies():
    clock, procs = Clock(), []
    g = og.OrderGateway(cfg(), clock, spawn=lambda c: procs.append(FakeProc(c)) or procs[-1],
                        check_ip=lambda p: STATIC)
    await g.check()
    g.require()                                            # fresh check, tunnel up
    procs[0].code = 255                                    # ssh exits seconds after a good check
    with pytest.raises(og.GatewayDown, match="not running"):
        g.require()


def test_ip_check_sees_ipv6_exits():
    # api.kite.trade has an IPv6 address; an IPv4-only check would miss an IPv6 exit
    assert og.IP_CHECK_URL == "https://api64.ipify.org"
