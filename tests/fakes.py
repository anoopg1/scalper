"""Fake KiteConnect for tests. Records calls; never touches the network."""

from datetime import date

from kiteconnect import exceptions as kex


class FakeKite:
    def __init__(self, api_key=None, **_):
        self.api_key = api_key
        self.access_token = None
        self.calls = []
        self.fail = {}  # method name -> exception to raise
        self.instrument_rows = {
            "NSE": [
                {"instrument_token": 256265, "exchange": "NSE", "tradingsymbol": "NIFTY 50",
                 "name": "NIFTY 50", "segment": "INDICES", "instrument_type": "EQ",
                 "expiry": "", "strike": 0.0, "tick_size": 0.0, "lot_size": 0},
                {"instrument_token": 738561, "exchange": "NSE", "tradingsymbol": "RELIANCE",
                 "name": "RELIANCE INDUSTRIES", "segment": "NSE", "instrument_type": "EQ",
                 "expiry": "", "strike": 0.0, "tick_size": 0.1, "lot_size": 1},
                {"instrument_token": 408065, "exchange": "NSE", "tradingsymbol": "INFY",
                 "name": "INFOSYS", "segment": "NSE", "instrument_type": "EQ",
                 "expiry": "", "strike": 0.0, "tick_size": 0.05, "lot_size": 1},
            ],
            "NFO": [
                {"instrument_token": 9000001, "exchange": "NFO", "tradingsymbol": "NIFTY26OCTFUT",
                 "name": "NIFTY", "segment": "NFO-FUT", "instrument_type": "FUT",
                 "expiry": date(2026, 10, 27), "strike": 0.0, "tick_size": 0.1, "lot_size": 75},
            ],
        }

    def _record(self, name, *args):
        self.calls.append((name, args))
        if name in self.fail:
            raise self.fail[name]

    def login_url(self):
        return f"https://kite.zerodha.com/connect/login?api_key={self.api_key}&v=3"

    def set_access_token(self, token):
        self.access_token = token

    def generate_session(self, request_token, api_secret):
        self._record("generate_session", request_token, api_secret)
        if request_token == "bad":
            raise kex.TokenException("Token is invalid or has expired.", code=403)
        self.set_access_token("access-" + request_token)
        return {"user_id": "AB1234", "user_name": "Test User", "access_token": self.access_token}

    def profile(self):
        self._record("profile")
        return {"user_id": "AB1234", "user_name": "Test User"}

    def margins(self, segment=None):
        self._record("margins", segment)
        return {"net": 100000.0, "available": {"cash": 100000.0}}

    def instruments(self, exchange=None):
        self._record("instruments", exchange)
        return self.instrument_rows.get(exchange, [])

    def ltp(self, *keys):
        self._record("ltp", *keys)
        return {k: {"instrument_token": 1, "last_price": 100.0} for k in keys}

    def quote(self, *keys):
        self._record("quote", *keys)
        return {k: {"instrument_token": 1, "last_price": 100.0, "depth": {}} for k in keys}

    def order_margins(self, params):
        self._record("order_margins", params)
        return [{"total": 1000.0} for _ in params]
