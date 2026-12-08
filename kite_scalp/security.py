"""Request guards for the local web server.

The app has no password: it trusts whoever can reach it. A browser lets any web
page send requests to http://127.0.0.1, so without these guards a hostile page
(or ad) open in another tab could press Buy, Sell or the kill switch. Found in
the 2026-12-09 audit.

  * Host must be this machine (127.0.0.1 / localhost / ::1, or the configured
    HOST). Blocks DNS rebinding, where an attacker's domain is pointed at
    127.0.0.1 so their page counts as "same origin".
  * State-changing requests (anything but GET/HEAD/OPTIONS) must carry the
    X-Kite-Scalp header. Browsers only let a page add a custom header to a
    cross-site request after a CORS preflight, which this server never approves,
    so only the app's own page can send it.
  * If the browser sends an Origin, it must be this server.
"""

from __future__ import annotations

from urllib.parse import urlsplit

CSRF_HEADER = "x-kite-scalp"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def allowed_hosts(configured_host: str) -> frozenset[str]:
    extra = {configured_host.strip("[]").lower()} if configured_host not in ("", "0.0.0.0", "::") else set()
    return LOOPBACK | extra


def _hostname(host_header: str) -> str:
    """'127.0.0.1:8000' -> '127.0.0.1'; '[::1]:8000' -> '::1'."""
    h = host_header.strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def check(method: str, headers: dict[str, str], hosts: frozenset[str]) -> str | None:
    """Return why the request must be refused, or None to let it through."""
    if _hostname(headers.get("host", "")) not in hosts:
        return "unexpected Host header (only this computer may use the app)"
    origin = headers.get("origin")
    if origin and origin != "null" and (urlsplit(origin).hostname or "") not in hosts:
        return "request from another website"
    if origin == "null":
        return "request from an opaque origin"
    if method.upper() not in SAFE_METHODS and headers.get(CSRF_HEADER) != "1":
        return "missing X-Kite-Scalp header (requests must come from the app's own page)"
    return None
