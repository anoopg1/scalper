import pytest
from kiteconnect import KiteConnect, KiteTicker

ORDER_ENDPOINTS = ("place_order", "modify_order", "cancel_order", "exit_order")


@pytest.fixture(autouse=True)
def _block_live_kite(monkeypatch):
    """Tests must never reach Kite's order endpoints or open a real ticker socket."""

    def _blocked(name):
        def raiser(*args, **kwargs):
            raise AssertionError(f"test called live {name}")

        return raiser

    for name in ORDER_ENDPOINTS:
        monkeypatch.setattr(KiteConnect, name, _blocked(f"KiteConnect.{name}"))
    monkeypatch.setattr(KiteTicker, "connect", _blocked("KiteTicker.connect"))
