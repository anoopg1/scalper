import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import requests
from kiteconnect import exceptions as kex

from kite_scalp.kite_client import KiteGateway
from kite_scalp.kite_errors import ErrorKind, KiteCallError
from tests.fakes import FakeKite

NOW = datetime(2026, 10, 22, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata"))


def gateway(**kw):
    return KiteGateway("key", "secret", now=lambda: NOW, kite_factory=FakeKite, **kw)


def test_gateway_exposes_no_order_methods():
    g = gateway()
    for name in ("place_order", "modify_order", "cancel_order", "exit_order"):
        assert not hasattr(g, name)


async def test_calls_need_a_token():
    g = gateway()
    with pytest.raises(KiteCallError) as e:
        await g.profile()
    assert e.value.kind is ErrorKind.TOKEN
    assert g._kite.calls == []


async def test_generate_session_enables_calls():
    g = gateway()
    data = await g.generate_session("req1")
    assert data["access_token"] == "access-req1"
    assert g._kite.calls[0] == ("generate_session", ("req1", "secret"))
    assert (await g.profile())["user_id"] == "AB1234"
    assert g.status.reachable is True and g.status.last_ok == NOW


async def test_calls_run_off_the_event_loop_thread():
    g = gateway()
    g.set_access_token("t")
    seen = {}
    g._kite.profile = lambda: seen.setdefault("thread", threading.current_thread()) and {}
    await g.profile()
    assert seen["thread"] is not threading.main_thread()


async def test_token_error_clears_token_and_notifies():
    hits = []
    g = gateway(on_token_invalid=lambda: hits.append(1))
    g.set_access_token("t")
    g._kite.fail["margins"] = kex.TokenException("expired", 403)
    with pytest.raises(KiteCallError) as e:
        await g.margins()
    assert e.value.kind is ErrorKind.TOKEN
    assert hits == [1] and g.has_token is False
    assert g.status.reachable is True  # Kite answered, so the API is reachable


async def test_network_error_marks_unreachable():
    g = gateway()
    g.set_access_token("t")
    g._kite.fail["ltp"] = requests.ConnectionError("down")
    with pytest.raises(KiteCallError):
        await g.ltp(["NSE:INFY"])
    assert g.status.reachable is False
    assert g.status.last_error.kind is ErrorKind.NETWORK


async def test_read_calls_pass_arguments_through():
    g = gateway()
    g.set_access_token("t")
    assert set(await g.ltp(["NSE:INFY", "NSE:TCS"])) == {"NSE:INFY", "NSE:TCS"}
    await g.quote(["NSE:INFY"])
    await g.margins("equity")
    margin = await g.order_margins([{"exchange": "NSE", "tradingsymbol": "INFY", "price": 100, "quantity": 50}])
    assert margin == [{"total": 1000.0}]
    assert [c[0] for c in g._kite.calls] == ["ltp", "quote", "margins", "order_margins"]
