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

    # ---- order endpoints: only reached through broker.LiveBroker in tests (never real Kite)
    def place_order(self, **params):
        self._record("place_order", params)
        self.live_orders = getattr(self, "live_orders", {})
        oid = f"KITE{len(self.live_orders) + 1:04d}"
        self.live_orders[oid] = {
            "order_id": oid, "variety": params["variety"], "exchange": params["exchange"],
            "tradingsymbol": params["tradingsymbol"], "instrument_token": self._token(
                f"{params['exchange']}:{params['tradingsymbol']}"),
            "transaction_type": params["transaction_type"], "order_type": params["order_type"],
            "product": params["product"], "quantity": params["quantity"], "filled_quantity": 0,
            "price": params.get("price", 0), "trigger_price": params.get("trigger_price", 0),
            "average_price": 0, "status": "OPEN", "status_message": None, "tag": params.get("tag")}
        return oid

    def modify_order(self, **params):
        self._record("modify_order", params)
        self.live_orders[params["order_id"]]["quantity"] = params["quantity"]
        return params["order_id"]

    def cancel_order(self, **params):
        self._record("cancel_order", params)
        self.live_orders[params["order_id"]]["status"] = "CANCELLED"
        return params["order_id"]

    def orders(self):
        self._record("orders")
        return [dict(o) for o in getattr(self, "live_orders", {}).values()]

    def positions(self):
        self._record("positions")
        net = {}
        for o in getattr(self, "live_orders", {}).values():
            if o["filled_quantity"]:
                k = (o["exchange"], o["tradingsymbol"])
                p = net.setdefault(k, {"exchange": k[0], "tradingsymbol": k[1], "product": o["product"],
                                       "instrument_token": o["instrument_token"], "quantity": 0})
                p["quantity"] += o["filled_quantity"] * (1 if o["transaction_type"] == "BUY" else -1)
        return {"net": list(net.values()), "day": []}

    def exchange_fill(self, order_id, qty, price):
        """Simulate the exchange filling a live order; returns the Kite-style update."""
        o = self.live_orders[order_id]
        total = o["filled_quantity"] + qty
        o["average_price"] = ((o["average_price"] * o["filled_quantity"]) + price * qty) / total
        o["filled_quantity"] = total
        o["status"] = "COMPLETE" if total == o["quantity"] else "OPEN"
        return dict(o)

    def historical_data(self, instrument_token, from_date, to_date, interval, continuous=False, oi=False):
        """Synthetic candles: close rises 0.1 per candle from 100; daily volume 1000; OI 5000."""
        self._record("historical_data", instrument_token, interval, oi)
        from datetime import timedelta
        step = timedelta(days=1) if interval == "day" else timedelta(minutes=int(interval.replace("minute", "") or 1))
        out, t, n = [], from_date, 0
        while t <= to_date and n < 500:
            c = 100 + 0.1 * n
            row = {"date": t, "open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": 1000}
            if oi:
                row["oi"] = 5000
            out.append(row)
            t += step
            n += 1
        return out

    def get_virtual_contract_note(self, params):
        self._record("get_virtual_contract_note", params)
        return [{"order_id": p["order_id"], "tradingsymbol": p["tradingsymbol"],
                 "charges": {"total": 10.5, "brokerage": 5.0, "transaction_tax": 2.5,
                             "exchange_turnover_charge": 1.0, "sebi_turnover_charge": 0.01,
                             "stamp_duty": 0.99, "gst": {"total": 1.0}}} for p in params]

    def order_margins(self, params):
        self._record("order_margins", params)
        # roughly MIS 20%: price x quantity / 5
        return [{"total": p.get("price", 0) * p.get("quantity", 0) / 5} for p in params]


class FakeWs:
    MODE_QUOTE = "quote"
    MODE_FULL = "full"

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


def local_client(app, **kw):
    """A TestClient that talks to the app the way its own page does (local host + app header)."""
    from fastapi.testclient import TestClient
    return TestClient(app, base_url="http://127.0.0.1:8000", headers={"X-Kite-Scalp": "1"}, **kw)
