"""Classify Kite API failures into kinds the UI can explain."""

from __future__ import annotations

import re
from enum import Enum

import requests
from kiteconnect import exceptions as kex


class ErrorKind(str, Enum):
    TOKEN = "TOKEN"  # access token missing/expired/invalid -> login needed
    IP_NOT_ALLOWED = "IP_NOT_ALLOWED"  # request from an unregistered IP
    PERMISSION = "PERMISSION"
    RATE_LIMIT = "RATE_LIMIT"
    NETWORK = "NETWORK"  # Kite unreachable / timeout / gateway error
    INPUT = "INPUT"
    ORDER = "ORDER"
    GATEWAY = "GATEWAY"  # the static-IP order gateway is not confirmed; nothing was sent
    OTHER = "OTHER"


HINTS = {
    ErrorKind.TOKEN: "Kite session expired or invalid. Log in again.",
    ErrorKind.GATEWAY: ("The order gateway (your static-IP server) is not confirmed, so the order was not sent. "
                        "Check Settings → Order gateway, and that the server is running."),
    ErrorKind.IP_NOT_ALLOWED: (
        "Kite rejected the request because it came from an IP address that is not "
        "registered for this API key. Check your public IP against the static IP "
        "set in the Kite developer console. On a 5G/mobile or changing IP, set up the "
        "order gateway (Settings → Order gateway; docs/ORDER_GATEWAY.md)."
    ),
    ErrorKind.RATE_LIMIT: "Kite rate limit hit. Requests are being throttled.",
    ErrorKind.NETWORK: "Cannot reach Kite. Check the network connection.",
}

# Kite's static-IP rejection, as seen on 2026-10-22:
#   "IP (2401:4900:...) is not allowed to place orders for this app. Update allowed IPs on
#    the Kite developer console. Learn more - https://support.zerodha.com/...static-ip"
_IP_PATTERN = re.compile(r"\bip\b|ip address|static ip|whitelist|allowed ips", re.IGNORECASE)
_REJECTED_IP = re.compile(r"\bIP \(([0-9A-Fa-f:.]+)\)")
IPV6_HINT = (
    "The request went out over IPv6 ({ip}). Your registered static IP is most likely IPv4: "
    "either register this IPv6 address in the Kite developer console, or turn off IPv6 on this "
    "PC/router so orders leave from the registered IPv4 address. If your IP keeps changing, "
    "set up the order gateway (Settings → Order gateway; docs/ORDER_GATEWAY.md)."
)


class KiteCallError(Exception):
    def __init__(self, kind: ErrorKind, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code

    @property
    def hint(self) -> str | None:
        if self.kind is ErrorKind.IP_NOT_ALLOWED:
            m = _REJECTED_IP.search(self.message)
            if m and ":" in m.group(1):
                return IPV6_HINT.format(ip=m.group(1))
        return HINTS.get(self.kind)

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind.value, "message": self.message, "hint": self.hint}


def classify(exc: BaseException) -> KiteCallError:
    if isinstance(exc, KiteCallError):
        return exc
    message = str(exc) or type(exc).__name__
    code = getattr(exc, "code", None)

    if isinstance(exc, requests.RequestException):
        return KiteCallError(ErrorKind.NETWORK, message)
    if isinstance(exc, kex.KiteException) and _IP_PATTERN.search(message):
        return KiteCallError(ErrorKind.IP_NOT_ALLOWED, message, code)
    if isinstance(exc, kex.TokenException):
        return KiteCallError(ErrorKind.TOKEN, message, code)
    if code == 429:
        return KiteCallError(ErrorKind.RATE_LIMIT, message, code)
    if isinstance(exc, kex.PermissionException):
        return KiteCallError(ErrorKind.PERMISSION, message, code)
    if isinstance(exc, (kex.NetworkException, kex.DataException)):
        return KiteCallError(ErrorKind.NETWORK, message, code)
    if isinstance(exc, kex.InputException):
        return KiteCallError(ErrorKind.INPUT, message, code)
    if isinstance(exc, kex.OrderException):
        return KiteCallError(ErrorKind.ORDER, message, code)
    return KiteCallError(ErrorKind.OTHER, message, code)
