"""LiveBroker against a fake Kite client. Real Kite order endpoints are blocked in conftest."""

from datetime import datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
from kiteconnect import exceptions as kex

from kite_scalp.broker import BrokerError, LiveBroker
from kite_scalp.kite_client import KiteGateway
from kite_scalp.kite_errors import ErrorKind
from kite_scalp.throttle import RateLimiter
from tests.fakes import FakeKite

NOW = datetime(2026, 10, 23, 9, 30, tzinfo=ZoneInfo("Asia/Kolkata"))


@pytest.fixture
def live():
    g = KiteGateway("key", "secret", now=lambda: NOW, kite_factory=FakeKite)
    g.set_access_token("tok")
    b = LiveBroker(g, lambda: NOW, limiter=RateLimiter(1000, 1.0))
    b.fake = g._kite
    return b


def placed(b):
    return [args[0] for name, args in b.fake.calls if name == "place_order"]


async def test_limit_order_params(live):
    oid = await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                 transaction_type="BUY", quantity=10, order_type="LIMIT", price=D("100.05"), tag="ks1E")
    (p,) = placed(live)
    assert oid == "KITE0001"
    assert p == {"variety": "regular", "exchange": "NSE", "tradingsymbol": "INFY", "transaction_type": "BUY",
                 "quantity": 10, "product": "MIS", "order_type": "LIMIT", "validity": "DAY", "tag": "ks1E",
                 "price": 100.05}


async def test_stop_limit_and_market_params(live):
    await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="SELL",
                           quantity=10, order_type="SL", price=D("99.55"), trigger_price=D("99.60"), tag="ks1S")
    await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="SELL",
                           quantity=10, order_type="MARKET", market_protection=-1, tag="ks1X")
    sl, mkt = placed(live)
    assert (sl["order_type"], sl["price"], sl["trigger_price"], sl["product"]) == ("SL", 99.55, 99.6, "MIS")
    assert "market_protection" not in sl
    assert (mkt["order_type"], mkt["market_protection"], mkt["product"]) == ("MARKET", -1, "MIS")
    assert "price" not in mkt


async def test_market_order_without_protection_is_refused(live):
    with pytest.raises(BrokerError, match="market_protection"):
        await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1,
                               transaction_type="SELL", quantity=1, order_type="MARKET")
    assert placed(live) == []


async def test_modify_resends_type_and_prices(live):
    oid = await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1, transaction_type="SELL",
                                 quantity=40, order_type="SL", price=D("99.55"), trigger_price=D("99.60"))
    await live.modify_order(oid, quantity=100)
    (args,) = [a[0] for n, a in live.fake.calls if n == "modify_order"]
    assert args == {"variety": "regular", "order_id": oid, "quantity": 100, "order_type": "SL",
                    "price": 99.55, "trigger_price": 99.6}


async def test_cancel_uses_variety_from_order_book(live):
    live.fake.live_orders = {"AMO1": {"order_id": "AMO1", "variety": "amo", "order_type": "LIMIT", "price": 1,
                                      "trigger_price": 0, "status": "AMO REQ RECEIVED", "product": "MIS"}}
    await live.cancel_order("AMO1")
    (args,) = [a[0] for n, a in live.fake.calls if n == "cancel_order"]
    assert args == {"variety": "amo", "order_id": "AMO1"}


async def test_static_ip_rejection_is_classified_and_shown(live):
    def reject(**params):
        raise kex.PermissionException("Order placement not allowed from IP 49.37.1.2", 403)
    live.fake.place_order = reject
    with pytest.raises(BrokerError) as e:
        await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=1,
                               transaction_type="BUY", quantity=1, order_type="LIMIT", price=D("100"))
    assert e.value.kind is ErrorKind.IP_NOT_ALLOWED and "static IP" in str(e.value)
    assert live.gateway.status.last_error.kind is ErrorKind.IP_NOT_ALLOWED


async def test_not_logged_in(live):
    live.gateway.set_access_token(None)
    with pytest.raises(BrokerError) as e:
        await live.cancel_order("X")
    assert e.value.kind is ErrorKind.TOKEN


async def test_positions_and_updates(live):
    oid = await live.place_order(exchange="NSE", tradingsymbol="INFY", instrument_token=408065,
                                 transaction_type="BUY", quantity=10, order_type="LIMIT", price=D("100"))
    upd = live.fake.exchange_fill(oid, 10, 100.0)
    got = []
    live.on_update = got.append
    live.deliver_update(upd)
    live.deliver_update({"status": "noise"})        # no order_id: ignored
    assert got == [upd]
    assert await live.positions() == [{"exchange": "NSE", "tradingsymbol": "INFY", "instrument_token": 408065,
                                       "product": "MIS", "quantity": 10}]


def test_live_broker_has_no_simulation_helpers(live):
    assert not hasattr(live, "sim_fill")
