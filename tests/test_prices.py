from datetime import datetime

import pytest

from kite_scalp.prices import PriceHub


class Client:
    def __init__(self, fail=False):
        self.msgs = []
        self.fail = fail

    async def send_json(self, data):
        if self.fail:
            raise RuntimeError("socket closed")
        self.msgs.append(data)


def test_ticks_compute_change_from_close():
    hub = PriceHub()
    hub.update_from_ticks([
        {"instrument_token": 1, "last_price": 101.0, "ohlc": {"close": 100.0},
         "exchange_timestamp": datetime(2026, 10, 22, 9, 15)},
        {"instrument_token": 2, "last_price": 50.0, "ohlc": {"close": 0}},
        {"instrument_token": 3},  # no price: ignored
    ])
    assert hub.prices[1]["change"] == pytest.approx(1.0)
    assert hub.prices[1]["ts"] == "2026-10-22T09:15:00"
    assert hub.prices[2]["change"] is None
    assert 3 not in hub.prices


def test_ltp_mode_tick_keeps_known_close():
    hub = PriceHub()
    hub.update_from_ticks([{"instrument_token": 1, "last_price": 100.0, "ohlc": {"close": 100.0}}])
    hub.update_from_ticks([{"instrument_token": 1, "last_price": 99.0}])
    assert hub.prices[1]["change"] == pytest.approx(-1.0)


def test_quotes_seed_prices():
    hub = PriceHub()
    hub.update_from_quotes({"NSE:INFY": {"instrument_token": 408065, "last_price": 1500.0,
                                         "ohlc": {"close": 1480.0}}})
    assert hub.prices[408065]["ltp"] == 1500.0
    assert hub.missing({408065, 5}) == {5}


async def test_snapshot_then_batched_updates_and_dead_clients_dropped():
    hub = PriceHub()
    hub.update_from_ticks([{"instrument_token": 1, "last_price": 10.0, "ohlc": {"close": 10.0}}])
    good, bad = Client(), Client()
    await hub.add_client(good)
    await hub.add_client(bad)
    assert good.msgs[0]["data"][1]["ltp"] == 10.0
    bad.fail = True
    await hub.flush()  # the snapshot drained nothing; the initial tick is still dirty
    hub.update_from_ticks([{"instrument_token": 2, "last_price": 20.0}])
    await hub.flush()
    assert set(good.msgs[-1]["data"]) == {2}
    assert bad not in hub._clients
    n = len(good.msgs)
    await hub.flush()  # nothing dirty -> nothing sent
    assert len(good.msgs) == n
