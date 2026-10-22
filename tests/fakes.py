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
                {"instrument_token": 9000002, "exchange": "NFO", "tradingsymbol": "NIFTY26OCT25000CE",
                 "name": "NIFTY", "segment": "NFO-OPT", "instrument_type": "CE",
                 "expiry": date(2026, 10, 27), "strike": 25000.0, "tick_size": 0.05, "lot_size": 75},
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

    available_margin = 100000.0

    def margins(self, segment=None):
        self._record("margins", segment)
        return {"net": self.available_margin, "available": {"cash": self.available_margin}}

    def instruments(self, exchange=None):
        self._record("instruments", exchange)
        return self.instrument_rows.get(exchange, [])

    def ltp(self, *keys):
        self._record("ltp", *keys)
        return {k: {"instrument_token": 1, "last_price": 100.0} for k in keys}

    def _token(self, key):
        exchange, _, symbol = key.partition(":")
        for row in self.instrument_rows.get(exchange, []):
            if row["tradingsymbol"] == symbol:
                return row["instrument_token"]
        return 1

    def quote(self, *keys):
        self._record("quote", *keys)
        return {k: {"instrument_token": self._token(k), "last_price": 100.0,
                    "ohlc": {"close": 99.0}, "depth": {}} for k in keys}

    def order_margins(self, params):
        self._record("order_margins", params)
        # roughly MIS 20%: price x quantity / 5
        return [{"total": p.get("price", 0) * p.get("quantity", 0) / 5} for p in params]


class FakeWs:
    MODE_QUOTE = "quote"

    def __init__(self):
        self.sent = []
        self.connected = True

    def subscribe(self, tokens):
        self.sent.append(("subscribe", sorted(tokens)))

    def unsubscribe(self, tokens):
        self.sent.append(("unsubscribe", sorted(tokens)))

    def set_mode(self, mode, tokens):
        self.sent.append(("mode", mode, sorted(tokens)))

    def is_connected(self):
        return self.connected


class FakeTicker(FakeWs):
    """Stands in for KiteTicker. Tests fire its callbacks as the reactor would."""

    instances = []

    def __init__(self, api_key, access_token):
        super().__init__()
        self.api_key = api_key
        self.access_token = access_token
        self.connect_calls = 0
        self.closed = False
        self.connected = False
        FakeTicker.instances.append(self)

    def connect(self, threaded=False):
        self.connect_calls += 1

    def close(self):
        self.closed = True
        self.connected = False

    # helpers that simulate reactor-thread events
    def fire_connect(self):
        self.connected = True
        self.on_connect(self, {})

    def fire_ticks(self, ticks):
        self.on_ticks(self, ticks)

    def fire_close(self, code=1006, reason="gone"):
        self.connected = False
        self.on_close(self, code, reason)


def direct_call(fn, *args):
    fn(*args)


NIFTY50_CSV = (
    "﻿Company Name,Industry,Symbol,Series,ISIN Code\n"
    "Infosys Ltd.,Information Technology,INFY,EQ,INE009A01021\n"
    "Reliance Industries Ltd.,Oil Gas & Consumable Fuels,RELIANCE,EQ,INE002A01018\n"
    "Missing Co.,Services,NOTINKITE,EQ,INE000000000\n"
)
