"""Screener. Reads prices and candles; never places orders.

Data sources and Kite limits (checked 2026-10-22 against kite.trade docs):
  * Live fields (LTP, % change, day volume, VWAP = Kite's average traded price,
    day high/low, OI) come from the ticker, which already streams the whole
    universe (watchlists + index constituents) -- far below the 3,000
    instruments per connection limit. F&O tokens use full mode for OI.
  * EMA and RSI come from intraday candles; average daily volume and the
    previous day's OI come from daily candles. Historical calls share one
    3 req/s limiter. Daily candles are fetched once per instrument per day.
    Intraday candles are re-fetched only after a new candle has closed, and
    only for instruments a screen needs, in the screen's own row order, so
    the instruments that already pass the live filters are served first.
    Rows whose candle data has not arrived are reported as waiting rather
    than shown with stale numbers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any

from . import constituents as cons
from .indicators import ema, rsi
from .kite_errors import KiteCallError

log = logging.getLogger(__name__)

INTERVALS = {"minute": 1, "3minute": 3, "5minute": 5, "10minute": 10, "15minute": 15, "30minute": 30,
             "60minute": 60}
MAX_UNIVERSE = 1000
WANT_TTL_S = 120          # stop fetching for a screen nobody has run for this long
MARKET_OPEN, MARKET_CLOSE = time(9, 15), time(15, 30)

# Filterable/sortable fields: key -> (label, source)
FIELDS: dict[str, tuple[str, str]] = {
    "ltp": ("LTP", "live"),
    "change_pct": ("% change", "live"),
    "volume": ("Day volume", "live"),
    "rvol": ("Volume vs average", "daily"),
    "vwap_pct": ("Price vs VWAP %", "live"),
    "from_high_pct": ("% below day high", "live"),
    "from_low_pct": ("% above day low", "live"),
    "ema_pct": ("Price vs EMA %", "intraday"),
    "rsi": ("RSI", "intraday"),
    "oi_change_pct": ("OI change % (F&O)", "daily"),
}
SORT_KEYS = set(FIELDS) | {"symbol", "ema", "vwap", "avg_volume", "oi"}

DEFAULT_CONFIG: dict[str, Any] = {
    "universe": {"watchlists": "all", "indices": "all"},
    "filters": {},
    "indicators": {"interval": "5minute", "ema_period": 20, "rsi_period": 14, "avg_volume_days": 20},
    "sort": [{"key": "change_pct", "dir": "desc"}],
    "refresh_s": 30,
}


class ScreenerError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _int(v: Any, name: str, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError) as exc:
        raise ScreenerError(f"{name} must be a whole number") from exc
    if not lo <= n <= hi:
        raise ScreenerError(f"{name} must be between {lo} and {hi}")
    return n


def validate_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Fill defaults and reject anything malformed."""
    raw = raw or {}
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))

    uni = raw.get("universe") or {}
    for part in ("watchlists", "indices"):
        v = uni.get(part, "all")
        if v != "all" and not (isinstance(v, list) and all(isinstance(x, (int, str)) for x in v)):
            raise ScreenerError(f"universe.{part} must be 'all' or a list")
        cfg["universe"][part] = v

    filters = {}
    for key, rng in (raw.get("filters") or {}).items():
        if key not in FIELDS:
            raise ScreenerError(f"unknown filter {key!r}")
        lo, hi = (rng or {}).get("min"), (rng or {}).get("max")
        out = {}
        for name, v in (("min", lo), ("max", hi)):
            if v not in (None, ""):
                try:
                    out[name] = float(v)
                except (TypeError, ValueError) as exc:
                    raise ScreenerError(f"{FIELDS[key][0]} {name} must be a number") from exc
        if "min" in out and "max" in out and out["min"] > out["max"]:
            raise ScreenerError(f"{FIELDS[key][0]}: min is greater than max")
        if out:
            filters[key] = out
    cfg["filters"] = filters

    ind = {**cfg["indicators"], **(raw.get("indicators") or {})}
    if ind["interval"] not in INTERVALS:
        raise ScreenerError(f"interval must be one of {', '.join(INTERVALS)}")
    cfg["indicators"] = {
        "interval": ind["interval"],
        "ema_period": _int(ind["ema_period"], "EMA period", 2, 200),
        "rsi_period": _int(ind["rsi_period"], "RSI period", 2, 50),
        "avg_volume_days": _int(ind["avg_volume_days"], "average volume days", 5, 60),
    }

    sort = raw.get("sort", cfg["sort"])
    if not isinstance(sort, list) or len(sort) > 2:
        raise ScreenerError("sort takes a primary and an optional secondary key")
    clean = []
    for s in sort:
        if s.get("key") not in SORT_KEYS or s.get("dir") not in ("asc", "desc"):
            raise ScreenerError(f"bad sort {s!r}")
        clean.append({"key": s["key"], "dir": s["dir"]})
    cfg["sort"] = clean
    cfg["refresh_s"] = _int(raw.get("refresh_s", cfg["refresh_s"]), "refresh interval (s)", 5, 600)
    return cfg


# ================================================================ universe


def universe(conn: sqlite3.Connection, cfg: dict[str, Any], index_config: cons.IndexConfig) -> list[dict[str, Any]]:
    """Watchlist instruments and index constituents, de-duplicated, capped at MAX_UNIVERSE."""
    rows: dict[int, dict[str, Any]] = {}

    def add(r: sqlite3.Row, source: str) -> None:
        tok = r["instrument_token"]
        if tok in rows:
            if source not in rows[tok]["sources"]:
                rows[tok]["sources"].append(source)
            return
        rows[tok] = {"instrument_token": tok, "exchange": r["exchange"], "tradingsymbol": r["tradingsymbol"],
                     "name": r["name"], "segment": r["segment"], "instrument_type": r["instrument_type"],
                     "tick_size": r["tick_size"], "lot_size": r["lot_size"], "sources": [source]}

    wls = cfg["universe"]["watchlists"]
    sql = ("SELECT i.*, w.name AS wl FROM watchlist_items it JOIN watchlists w ON w.id = it.watchlist_id"
           " JOIN instruments i ON i.instrument_token = it.instrument_token")
    params: list[Any] = []
    if wls != "all":
        if not wls:
            sql += " WHERE 0"
        else:
            sql += f" WHERE w.id IN ({','.join('?' * len(wls))})"
            params = [int(x) for x in wls]
    for r in conn.execute(sql, params):
        add(r, r["wl"])

    idx = cfg["universe"]["indices"]
    symbols = [s.kite_symbol for s in index_config.sources if idx == "all" or s.kite_symbol in idx]
    if symbols:
        for r in conn.execute(
            f"SELECT i.*, c.index_symbol FROM index_constituents c JOIN instruments i"
            f" ON i.exchange = 'NSE' AND i.tradingsymbol = c.symbol"
            f" WHERE c.index_symbol IN ({','.join('?' * len(symbols))})", symbols):
            add(r, r["index_symbol"])
    out = [r for r in rows.values() if r["segment"] != "INDICES"]
    return sorted(out, key=lambda r: r["tradingsymbol"])[:MAX_UNIVERSE]


# ================================================================ candles


def _market_open(now: datetime) -> bool:
    return now.weekday() < 5 and MARKET_OPEN <= now.time() <= MARKET_CLOSE


class CandleCache:
    """SQLite-backed candles plus the background fetcher that keeps them current."""

    def __init__(self, conn: sqlite3.Connection, fetch: Callable[..., Any], now: Callable[[], datetime],
                 logged_in: Callable[[], bool]) -> None:
        self.conn = conn
        self.fetch = fetch          # async (token, from, to, interval, oi) -> list of candle dicts
        self.now = now
        self.logged_in = logged_in
        self._want: list[tuple[int, str]] = []        # intraday jobs in priority order
        self._want_daily: list[int] = []
        self._want_until: datetime | None = None
        self.last_error: str | None = None
        self.fetched = 0

    # ------------------------------------------------------------ reading

    def closes(self, token: int, interval: str, limit: int = 300) -> list[float]:
        rows = self.conn.execute(
            "SELECT close FROM candles WHERE instrument_token = ? AND interval = ? ORDER BY ts DESC LIMIT ?",
            (token, interval, limit)).fetchall()
        return [r[0] for r in reversed(rows)]

    def daily_stats(self, token: int, days: int) -> dict[str, Any] | None:
        """Average volume of the last `days` completed sessions and the last session's closing OI."""
        today = self.now().date().isoformat()
        rows = self.conn.execute(
            "SELECT ts, volume, oi FROM candles WHERE instrument_token = ? AND interval = 'day'"
            " AND substr(ts, 1, 10) < ? ORDER BY ts DESC LIMIT ?", (token, today, days)).fetchall()
        if not rows:
            return None
        return {"avg_volume": sum(r["volume"] for r in rows) / len(rows), "sessions": len(rows),
                "prev_oi": rows[0]["oi"], "as_of": rows[0]["ts"][:10]}

    def _last_fetch(self, token: int, interval: str) -> datetime | None:
        r = self.conn.execute("SELECT fetched_at FROM candle_fetch WHERE instrument_token = ? AND interval = ?",
                              (token, interval)).fetchone()
        return datetime.fromisoformat(r[0]) if r else None

    def intraday_due(self, token: int, interval: str) -> bool:
        last = self._last_fetch(token, interval)
        if last is None:
            return True
        now = self.now()
        if not _market_open(now):
            # Outside market hours the last session's candles do not change: one fetch after the close.
            close_today = datetime.combine(now.date(), MARKET_CLOSE, tzinfo=now.tzinfo)
            session_end = close_today if now >= close_today else close_today - timedelta(days=1)
            return last < session_end
        return (now - last).total_seconds() >= INTERVALS[interval] * 60

    def daily_due(self, token: int) -> bool:
        last = self._last_fetch(token, "day")
        return last is None or last.date() < self.now().date()

    # ------------------------------------------------------------ demand

    def want(self, intraday: list[int], interval: str | None, daily: list[int]) -> None:
        """Record what the latest screener run needs, in priority order."""
        self._want = [(t, interval) for t in intraday] if interval else []
        self._want_daily = list(daily)
        self._want_until = self.now() + timedelta(seconds=WANT_TTL_S)

    def pending(self) -> tuple[int, int]:
        return (sum(1 for t, i in self._want if self.intraday_due(t, i)),
                sum(1 for t in self._want_daily if self.daily_due(t)))

    def next_job(self) -> tuple[int, str] | None:
        if self._want_until is None or self.now() > self._want_until or not self.logged_in():
            return None
        for t, i in self._want:
            if self.intraday_due(t, i):
                return t, i
        for t in self._want_daily:
            if self.daily_due(t):
                return t, "day"
        return None

    # ------------------------------------------------------------ fetching

    async def run_job(self, token: int, interval: str, is_fno: bool = False) -> int:
        now = self.now()
        if interval == "day":
            start = now - timedelta(days=90)
        else:
            last = self.conn.execute(
                "SELECT MAX(ts) FROM candles WHERE instrument_token = ? AND interval = ?",
                (token, interval)).fetchone()[0]
            lookback = 5 if INTERVALS[interval] <= 15 else 30   # enough candles to warm up EMA/RSI
            start = datetime.fromisoformat(last) if last else now - timedelta(days=lookback)
        candles = await self.fetch(token, start, now, interval, is_fno and interval == "day")
        self._store(token, interval, candles)
        self.conn.execute("INSERT OR REPLACE INTO candle_fetch(instrument_token, interval, fetched_at)"
                          " VALUES (?, ?, ?)", (token, interval, now.isoformat()))
        self.fetched += 1
        return len(candles)

    def _store(self, token: int, interval: str, candles: list[dict[str, Any]]) -> None:
        rows = []
        for c in candles:
            ts = c["date"]
            ts = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            rows.append((token, interval, ts, float(c["open"]), float(c["high"]), float(c["low"]),
                         float(c["close"]), int(c.get("volume") or 0), c.get("oi")))
        self.conn.executemany(
            "INSERT OR REPLACE INTO candles(instrument_token, interval, ts, open, high, low, close, volume, oi)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    async def work(self, is_fno: Callable[[int], bool], idle_s: float = 1.0) -> None:
        """Background loop: fetch one due job at a time (the gateway enforces 3 req/s)."""
        while True:
            job = self.next_job()
            if job is None:
                await asyncio.sleep(idle_s)
                continue
            try:
                await self.run_job(job[0], job[1], is_fno(job[0]))
                self.last_error = None
            except KiteCallError as err:
                self.last_error = f"{err.kind.value}: {err.message}"
                log.warning("candles for %s %s not fetched: %s", job[0], job[1], self.last_error)
                await asyncio.sleep(5)


# ================================================================ evaluation


def _pct(a: float | None, b: float | None) -> float | None:
    if a is None or not b:
        return None
    return (a - b) / b * 100


def evaluate(cfg: dict[str, Any], uni: list[dict[str, Any]], prices: dict[int, dict[str, Any]],
             cache: CandleCache) -> dict[str, Any]:
    ind = cfg["indicators"]
    interval = ind["interval"]
    need_intraday = any(k in cfg["filters"] for k in ("ema_pct", "rsi")) or \
        any(s["key"] in ("ema_pct", "rsi", "ema") for s in cfg["sort"])
    rows = []
    for u in uni:
        tok = u["instrument_token"]
        p = prices.get(tok) or {}
        ltp = p.get("ltp")
        daily = cache.daily_stats(tok, ind["avg_volume_days"])
        closes = cache.closes(tok, interval)
        if closes and ltp is not None:
            closes = closes[:-1] + [ltp]  # the forming candle closes at the live price
        e = ema(closes, ind["ema_period"]) if closes else None
        r = rsi(closes, ind["rsi_period"]) if closes else None
        is_fno = u["exchange"] == "NFO"
        prev_oi = daily["prev_oi"] if daily else None
        rows.append({
            **u, "ltp": ltp, "change_pct": p.get("change"), "volume": p.get("volume"),
            "avg_volume": round(daily["avg_volume"]) if daily else None,
            "rvol": (p["volume"] / daily["avg_volume"]) if daily and p.get("volume") is not None
            and daily["avg_volume"] else None,
            "vwap": p.get("vwap") or None, "vwap_pct": _pct(ltp, p.get("vwap") or None),
            "high": p.get("high"), "low": p.get("low"),
            "from_high_pct": (p["high"] - ltp) / p["high"] * 100 if ltp is not None and p.get("high") else None,
            "from_low_pct": (ltp - p["low"]) / p["low"] * 100 if ltp is not None and p.get("low") else None,
            "ema": e, "ema_pct": _pct(ltp, e), "rsi": r,
            "oi": p.get("oi") if is_fno else None,
            "oi_change_pct": _pct(p.get("oi"), prev_oi) if is_fno else None,
            "candles": len(closes),
        })

    # Filters: a row passes only if every active filter's value is known and in range.
    waiting = 0
    passed = []
    for row in rows:
        ok, unknown = True, False
        for key, rng in cfg["filters"].items():
            v = row.get(key)
            if v is None:
                if key == "oi_change_pct" and row["exchange"] != "NFO":
                    ok = False  # OI only exists for F&O
                else:
                    unknown = True
                continue
            if ("min" in rng and v < rng["min"]) or ("max" in rng and v > rng["max"]):
                ok = False
        if ok and unknown:
            waiting += 1
        elif ok:
            passed.append(row)

    passed = sort_rows(passed, cfg["sort"])

    # Candle demand: instruments that pass the live filters first, in result order.
    live_ok = [r for r in rows if all(
        (r.get(k) is not None and not ((("min" in g) and r[k] < g["min"]) or (("max" in g) and r[k] > g["max"])))
        for k, g in cfg["filters"].items() if FIELDS[k][1] == "live")]
    order = [r["instrument_token"] for r in sort_rows(live_ok, cfg["sort"])]
    cache.want(order if need_intraday else [], interval if need_intraday else None,
               [r["instrument_token"] for r in rows])
    pend_i, pend_d = cache.pending()
    return {"rows": passed, "universe": len(rows), "matched": len(passed), "waiting": waiting,
            "pending_intraday": pend_i, "pending_daily": pend_d, "candle_error": cache.last_error}


def sort_rows(rows: list[dict[str, Any]], sort: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Stable multi-key sort; missing values always go last."""
    out = list(rows)
    for s in reversed(sort or [{"key": "tradingsymbol", "dir": "asc"}]):
        key = "tradingsymbol" if s["key"] == "symbol" else s["key"]
        have = [r for r in out if r.get(key) is not None]
        none = [r for r in out if r.get(key) is None]
        have.sort(key=lambda r: r[key], reverse=s["dir"] == "desc")
        out = have + none
    return out


# ================================================================ saved screens


def list_screens(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [{"id": r["id"], "name": r["name"], "config": json.loads(r["config"]), "updated_at": r["updated_at"]}
            for r in conn.execute("SELECT * FROM screens ORDER BY name COLLATE NOCASE")]


def save_screen(conn: sqlite3.Connection, name: str, config: dict[str, Any], now: datetime,
                screen_id: int | None = None) -> int:
    name = " ".join((name or "").split())
    if not name or len(name) > 50:
        raise ScreenerError("screen name must be 1-50 characters")
    cfg = json.dumps(validate_config(config))
    clash = conn.execute("SELECT id FROM screens WHERE name = ? COLLATE NOCASE AND id IS NOT ?",
                         (name, screen_id)).fetchone()
    if clash:
        raise ScreenerError(f"a screen named {name!r} already exists", 409)
    ts = now.isoformat()
    if screen_id is None:
        return int(conn.execute("INSERT INTO screens(name, config, created_at, updated_at) VALUES (?, ?, ?, ?)",
                                (name, cfg, ts, ts)).lastrowid)
    cur = conn.execute("UPDATE screens SET name = ?, config = ?, updated_at = ? WHERE id = ?",
                       (name, cfg, ts, screen_id))
    if cur.rowcount == 0:
        raise ScreenerError("screen not found", 404)
    return screen_id


def delete_screen(conn: sqlite3.Connection, screen_id: int) -> None:
    if conn.execute("DELETE FROM screens WHERE id = ?", (screen_id,)).rowcount == 0:
        raise ScreenerError("screen not found", 404)
