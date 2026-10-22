import pytest
import requests
from kiteconnect import exceptions as kex

from kite_scalp.kite_errors import ErrorKind, classify


@pytest.mark.parametrize("exc, kind", [
    (kex.TokenException("Incorrect `api_key` or `access_token`.", 403), ErrorKind.TOKEN),
    (kex.PermissionException("Request from IP 1.2.3.4 is not allowed", 403), ErrorKind.IP_NOT_ALLOWED),
    (kex.InputException("Order not allowed from this IP address", 400), ErrorKind.IP_NOT_ALLOWED),
    (kex.PermissionException("Insufficient permission for that call.", 403), ErrorKind.PERMISSION),
    (kex.NetworkException("Too many requests", 429), ErrorKind.RATE_LIMIT),
    (kex.NetworkException("Gateway timed out", 504), ErrorKind.NETWORK),
    (kex.DataException("Couldn't parse the JSON response", 502), ErrorKind.NETWORK),
    (requests.ConnectionError("Max retries exceeded"), ErrorKind.NETWORK),
    (requests.Timeout("read timed out"), ErrorKind.NETWORK),
    (kex.InputException("Invalid `tradingsymbol`.", 400), ErrorKind.INPUT),
    (kex.OrderException("Order rejected", 500), ErrorKind.ORDER),
    (kex.GeneralException("Something", 500), ErrorKind.OTHER),
    (RuntimeError("boom"), ErrorKind.OTHER),
])
def test_classify(exc, kind):
    assert classify(exc).kind is kind


def test_ip_error_has_a_diagnostic_hint():
    err = classify(kex.PermissionException("IP not allowed", 403))
    assert "static IP" in err.hint
    assert err.to_dict()["kind"] == "IP_NOT_ALLOWED"


def test_words_containing_ip_do_not_match():
    # "ship", "tip", "equipment" must not be mistaken for the IP rejection
    assert classify(kex.InputException("Invalid tradingsymbol SHIPPING", 400)).kind is ErrorKind.INPUT
