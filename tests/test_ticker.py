import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from kite_scalp.ticker import MAX_TOKENS, TickerService
from tests.fakes import FakeTicker, direct_call

NOW = datetime(2026, 10, 22, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def svc():
    FakeTicker.instances.clear()
    got = []
    s = TickerService(got.extend, lambda: NOW, ticker_factory=FakeTicker, call_in_reactor=direct_call)
    s.got = got
    return s


async def settle():
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_connect_subscribes_desired_tokens_in_quote_mode(svc):
    svc.set_tokens({3, 1, 2})
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    assert kws.connect_calls == 1 and kws.access_token == "tok"
    assert svc.status.connected is False
    kws.fire_connect()
    assert kws.sent == [("subscribe", [1, 2, 3]), ("mode", "quote", [1, 2, 3])]
    await settle()
    assert svc.status.connected is True and svc.status.subscribed == 3


async def test_token_changes_are_diffed(svc):
    svc.set_tokens({1, 2})
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    kws.fire_connect()
    await settle()
    kws.sent.clear()
    svc.set_tokens({2, 3, 4})
    assert kws.sent == [("unsubscribe", [1]), ("subscribe", [3, 4]), ("mode", "quote", [3, 4])]


async def test_changes_while_disconnected_apply_on_connect(svc):
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    svc.set_tokens({5, 6})
    assert kws.sent == []
    kws.fire_connect()
    assert kws.sent[0] == ("subscribe", [5, 6])


async def test_ticks_reach_handler_on_event_loop(svc):
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    kws.fire_ticks([{"instrument_token": 1, "last_price": 10.0}])
    assert svc.got == []  # delivered via call_soon_threadsafe, not inline
    await settle()
    assert svc.got == [{"instrument_token": 1, "last_price": 10.0}]
    assert svc.status.last_tick_at == NOW


async def test_close_and_reconnect_status(svc):
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    kws.fire_connect()
    await settle()
    kws.fire_close(1006, "connection lost")
    kws.on_reconnect(kws, 2)
    await settle()
    assert svc.status.connected is False
    assert svc.status.reconnect_attempts == 2 and "connection lost" in svc.status.last_error
    kws.on_noreconnect(kws)
    await settle()
    assert svc.status.gave_up is True


async def test_restart_with_new_token_ignores_old_socket(svc):
    svc.set_tokens({1})
    svc.start("key", "day1")
    old = FakeTicker.instances[-1]
    old.fire_connect()
    await settle()
    svc.start("key", "day2")
    new = FakeTicker.instances[-1]
    assert old.closed and new.access_token == "day2"
    old.fire_ticks([{"instrument_token": 1, "last_price": 1.0}])
    old.fire_close()
    new.fire_connect()
    await settle()
    assert svc.got == [] and svc.status.connected is True


async def test_stop(svc):
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    svc.stop()
    assert kws.closed and not svc.running and svc.status.connected is False


def test_token_cap(svc):
    svc.set_tokens(set(range(MAX_TOKENS + 10)))
    assert svc.status.subscribed == MAX_TOKENS


async def test_futures_stream_in_full_mode_for_oi(svc):
    svc.set_tokens({1, 2, 3}, full={3})
    svc.start("key", "tok")
    kws = FakeTicker.instances[-1]
    kws.fire_connect()
    assert ("mode", "quote", [1, 2]) in kws.sent and ("mode", "full", [3]) in kws.sent
    await settle()
    kws.sent.clear()
    svc.set_tokens({1, 2, 3}, full={2, 3})                   # only token 2 changes mode
    assert kws.sent == [("mode", "full", [2])]
