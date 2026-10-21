import pytest
from kiteconnect import KiteConnect

ORDER_ENDPOINTS = ("place_order", "modify_order", "cancel_order", "exit_order")


@pytest.fixture(autouse=True)
def _block_live_order_endpoints(monkeypatch):
    """Tests must never reach Kite's order endpoints. Any call fails the test."""

    def _blocked(name):
        def raiser(*args, **kwargs):
            raise AssertionError(f"test called live KiteConnect.{name}")

        return raiser

    for name in ORDER_ENDPOINTS:
        monkeypatch.setattr(KiteConnect, name, _blocked(name))
