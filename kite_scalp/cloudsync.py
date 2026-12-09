"""Keep trade history safe off this computer, and readable from any device.

Into <cloud folder>/kite-scalp/<machine>/ (a folder that iCloud Drive, OneDrive, Google
Drive or Dropbox already syncs), within a minute of any trade activity:

  backups/kite_scalp-YYYY-MM-DD.sqlite3   full database copy for restoring. The Kite login
                                          token and re-downloadable market data (instruments,
                                          candles) are removed. Integrity-checked before it
                                          replaces anything.
  history/trades.csv                      every trade ever (journal summary where available)
  history/orders.csv                      every Kite order this app placed or tracked
  history/journal_events.csv              every fill, leg and status change, timestamped
  history/daily_pnl.csv                   per-day trade count, wins, gross, charges, net
  history/audit_log.csv                   everything the app did

Retention, here and in the local data/backups: the newest 30 daily copies plus the first
copy of every month, kept forever. .env (the API secret) is never copied.

Everything runs in a worker thread on its own read-only connection, so it never pauses
trading.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import platform
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .journal import CSV_COLUMNS, Journal, summarize

log = logging.getLogger(__name__)

KEEP_DAILY = 30
CACHE_TABLES = ("instruments", "candles", "candle_fetch")      # re-downloaded automatically
SECRET_TABLES = ("kite_session",)                              # today's Kite token
HISTORY_TABLES = ("orders", "journal_events", "audit_log")


# ================================================================ where


def machine_name() -> str:
    name = platform.node().split(".")[0] or "this-computer"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "this-computer"


def detect_cloud_root(home: Path | None = None, env: dict[str, str] | None = None) -> Path | None:
    """A folder the operating system already syncs to a cloud service, if any."""
    home = home or Path.home()
    env = os.environ if env is None else env
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.append(home / "Library" / "Mobile Documents" / "com~apple~CloudDocs")       # iCloud Drive
        cs = home / "Library" / "CloudStorage"
        if cs.is_dir():
            for pattern in ("GoogleDrive-*", "OneDrive*", "Dropbox*"):
                for p in sorted(cs.glob(pattern)):
                    candidates.append(p / "My Drive" if (p / "My Drive").is_dir() else p)
        candidates.append(home / "Dropbox")
    elif sys.platform == "win32":
        for var in ("OneDrive", "OneDriveConsumer"):
            if env.get(var):
                candidates.append(Path(env[var]))
        candidates += [home / "iCloudDrive", Path("G:/My Drive"), home / "Dropbox"]
    else:
        candidates += [home / "Dropbox", home / "OneDrive", home / "GoogleDrive"]
    return next((c for c in candidates if c.is_dir()), None)


def resolve_target(setting: str, home: Path | None = None, env: dict[str, str] | None = None) -> Path | None:
    """CLOUD_DIR: '' = auto-detect, 'off' = disabled, otherwise a folder path."""
    s = (setting or "").strip()
    if s.lower() in ("off", "none", "false", "0"):
        return None
    root = Path(os.path.expanduser(s)) if s else detect_cloud_root(home, env)
    return root / "kite-scalp" / machine_name() if root else None


# ================================================================ retention


def prune(folder: Path, keep_daily: int = KEEP_DAILY) -> list[Path]:
    """Keep the newest `keep_daily` dated copies and the first copy of every month, forever."""
    files = sorted(folder.glob("kite_scalp-????-??-??.sqlite3"))
    first_of_month: dict[str, Path] = {}
    for f in files:
        first_of_month.setdefault(f.name[11:18], f)      # 'YYYY-MM'
    keep = set(files[-keep_daily:]) | set(first_of_month.values())
    removed = [f for f in files if f not in keep]
    for f in removed:
        f.unlink()
    return removed


# ================================================================ snapshot


def snapshot(db_path: Path, dest: Path, strip_for_cloud: bool) -> None:
    """Consistent copy of the live database (online backup), checked before it replaces `dest`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    out = sqlite3.connect(tmp)
    try:
        src.backup(out)
        if strip_for_cloud:
            for t in CACHE_TABLES + SECRET_TABLES:
                if out.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone():
                    out.execute(f"DELETE FROM {t}")
            out.commit()
            out.execute("VACUUM")
        if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup copy failed its integrity check")
    finally:
        out.close()
        src.close()
    os.replace(tmp, dest)


# ================================================================ readable history


def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:   # BOM: Excel opens UTF-8 correctly
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(["" if v is None else v for v in r] for r in rows)
    os.replace(tmp, path)


def export_history(conn: sqlite3.Connection, folder: Path) -> dict[str, int]:
    conn.row_factory = sqlite3.Row
    counts: dict[str, int] = {}

    # trades.csv: one row per trade. Journal summary when the trade has one, else the trade row.
    journaled = {r["trade_id"]: dict(r) for r in conn.execute("SELECT * FROM journal")}
    j = Journal(conn, datetime.now)
    rows, daily = [], defaultdict(lambda: {"trades": 0, "wins": 0, "losses": 0, "gross": Decimal(0),
                                           "charges": Decimal(0), "net": Decimal(0)})
    header = CSV_COLUMNS
    for t in conn.execute("SELECT * FROM trades ORDER BY id"):
        if t["id"] in journaled:
            s = summarize(journaled[t["id"]], j.events(t["id"]))
            s = {**s, "mode": "DRY_RUN" if s["dry_run"] else "LIVE", "order_ids": " ".join(s["order_ids"]),
                 "flags": " ".join(s["flags"]), "tags": " ".join(s["tags"])}
        else:
            # Trades from before the journal: rebuild exit type and price from their orders.
            exits = conn.execute(
                "SELECT role, filled_quantity, average_price, order_id FROM orders WHERE trade_id = ?"
                " AND role != 'ENTRY' AND filled_quantity > 0", (t["id"],)).fetchall()
            by_role: dict[str, int] = defaultdict(int)
            for e in exits:
                by_role[{"TARGET": "target", "STOPLOSS": "stop-loss"}.get(e["role"], "square-off")] += e["filled_quantity"]
            qty = sum(e["filled_quantity"] for e in exits)
            exit_price = (sum(e["filled_quantity"] * float(e["average_price"] or 0) for e in exits) / qty) if qty else None
            ids = [r[0] for r in conn.execute("SELECT order_id FROM orders WHERE trade_id = ? ORDER BY rowid", (t["id"],))]
            s = {"trade_id": t["id"], "mode": "DRY_RUN" if t["dry_run"] else "LIVE", "created_at": t["created_at"],
                 "exchange": t["exchange"], "tradingsymbol": t["tradingsymbol"], "side": t["side"],
                 "status": t["status"], "quantity": t["quantity"], "filled_quantity": t["filled_quantity"],
                 "exited_quantity": t["exited_quantity"], "entry_price": t["average_price"],
                 "exit_price": f"{exit_price:.4f}".rstrip("0").rstrip(".") if exit_price else None,
                 "exit_type": max(by_role, key=by_role.get) if by_role and t["status"] == "CLOSED"
                 else ("rejected" if t["status"] == "REJECTED" else
                       "cancelled before fill" if t["status"] == "CANCELLED" else None),
                 "gross_pnl": t["realized_pnl"], "net_pnl": t["realized_pnl"], "opened_at": t["entry_time"],
                 "closed_at": t["closed_at"], "order_ids": " ".join(ids), "flags": t["flag"] or "",
                 "notes": "(from before the journal: charges not recorded)"}
        rows.append([s.get(c) for c in header])
        if s.get("closed_at") and s.get("filled_quantity") and s.get("net_pnl") not in (None, ""):
            d = daily[(str(s["closed_at"])[:10], s["mode"])]
            net = Decimal(str(s["net_pnl"]))
            d["trades"] += 1
            if net > 0:
                d["wins"] += 1
            elif net < 0:
                d["losses"] += 1
            d["gross"] += Decimal(str(s.get("gross_pnl") or 0))
            d["charges"] += Decimal(str(s.get("charges") or 0))
            d["net"] += net
    _write_csv(folder / "trades.csv", header, rows)
    counts["trades"] = len(rows)

    _write_csv(folder / "daily_pnl.csv", ["date", "mode", "trades", "wins", "losses", "gross_pnl", "charges", "net_pnl"],
               [[k[0], k[1], v["trades"], v["wins"], v["losses"], f"{v['gross']:.2f}", f"{v['charges']:.2f}",
                 f"{v['net']:.2f}"] for k, v in sorted(daily.items())])
    counts["days"] = len(daily)

    for table in HISTORY_TABLES:
        cur = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
        cols = [c[0] for c in cur.description]
        data = [list(r) for r in cur]
        _write_csv(folder / f"{table}.csv", cols, data)
        counts[table] = len(data)
    return counts


# ================================================================ the job


def history_version(conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Changes whenever trade history changes; cheap enough to check every minute."""
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return (q("SELECT MAX(id) FROM journal_events"), q("SELECT MAX(id) FROM audit_log"),
            q("SELECT MAX(updated_at) FROM orders"), q("SELECT MAX(updated_at) FROM trades"),
            q("SELECT COUNT(*) FROM journal"), q("SELECT group_concat(tags || notes) FROM journal"))


def run(db_path: Path, local_backups: Path, cloud: Path | None, today: date) -> dict[str, Any]:
    """Blocking; call from a worker thread. Raises on failure."""
    result: dict[str, Any] = {"cloud": str(cloud) if cloud else None}
    snapshot(db_path, local_backups / f"kite_scalp-{today.isoformat()}.sqlite3", strip_for_cloud=False)
    prune(local_backups)
    if cloud is None:
        return result
    snapshot(db_path, cloud / "backups" / f"kite_scalp-{today.isoformat()}.sqlite3", strip_for_cloud=True)
    prune(cloud / "backups")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        result["exported"] = export_history(conn, cloud / "history")
    finally:
        conn.close()
    (cloud / "README.txt").write_text(
        "kite-scalp trade history, written automatically by the app.\n"
        "history/*.csv  open in Numbers, Excel or Google Sheets (complete history, rewritten each time).\n"
        "backups/       database copies for restoring (Kite token removed). To restore: stop the app,\n"
        "               copy one to data/kite_scalp.sqlite3, start the app and log in.\n", encoding="utf-8")
    return result


def status_dict(state: dict[str, Any] | None, cloud: Path | None, now: datetime) -> dict[str, Any]:
    """What the UI shows: where history goes, when it last got there, and any problem."""
    state = state or {}
    last = datetime.fromisoformat(state["ok_at"]) if state.get("ok_at") else None
    problem = None
    if cloud is None:
        problem = "Trade history is only on this computer. Set a cloud folder in Settings."
    elif state.get("error"):
        problem = f"Copying trade history to the cloud folder failed: {state['error']}"
    elif last and (now - last).total_seconds() > 26 * 3600:
        problem = f"The cloud copy of your trade history is older than a day (last {last:%d %b %H:%M})."
    return {"folder": str(cloud) if cloud else None, "last_ok": state.get("ok_at"), "problem": problem,
            "exported": state.get("exported")}


def save_state(conn: sqlite3.Connection, ok: bool, now: datetime, info: dict[str, Any] | None = None,
               error: str | None = None) -> None:
    prev = load_state(conn) or {}
    new = {**prev, "error": None if ok else error}
    if ok:
        new.update(ok_at=now.isoformat(), exported=(info or {}).get("exported"))
    conn.execute("INSERT OR REPLACE INTO app_state(key, value) VALUES ('history_sync', ?)", (json.dumps(new),))


def load_state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = 'history_sync'").fetchone()
    return json.loads(row[0]) if row else None
