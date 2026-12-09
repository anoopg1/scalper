"""Trade history must never be lost: local + cloud copies, readable CSV history, warnings."""

import csv
import json
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from kite_scalp import cloudsync
from kite_scalp.db import open_db
from tests.test_engine import event
from tests.test_reconcile import make

IST = ZoneInfo("Asia/Kolkata")


def read_csv(path):
    with open(path, encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def test_retention_keeps_30_days_and_every_month_forever(tmp_path):
    for i in range(120):
        d = date(2026, 8, 1) + timedelta(days=i)
        (tmp_path / f"kite_scalp-{d.isoformat()}.sqlite3").write_text("x")
    cloudsync.prune(tmp_path)
    names = sorted(p.name for p in tmp_path.iterdir())
    firsts = [n for n in names if n.endswith("-01.sqlite3")]
    assert firsts == [f"kite_scalp-2026-{m:02d}-01.sqlite3" for m in (8, 9, 10, 11)]
    assert len(names) == 30 + 3          # newest 30 (incl. Nov 1) + Aug, Sep, Oct firsts
    assert names[-1] == "kite_scalp-2026-11-28.sqlite3"


def test_cloud_snapshot_drops_token_and_caches_keeps_trades(tmp_path):
    db = tmp_path / "live.sqlite3"
    conn = open_db(db)
    conn.execute("INSERT INTO kite_session VALUES (1, 'AB1234', 'SECRET-TOKEN', 'n', 'n')")
    conn.execute("INSERT INTO instruments VALUES (1,'NSE','X',NULL,NULL,NULL,NULL,NULL,'0.05',1,'d')")
    conn.execute("INSERT INTO trades(instrument_token, exchange, tradingsymbol, side, limit_price, quantity, target_pct,"
                 " sl_pct, tick_size, lot_size, status, dry_run, created_at, updated_at)"
                 " VALUES (1,'NSE','X','LONG','100',1,'0.5','0.3','0.05',1,'CLOSED',0,'n','n')")
    conn.close()
    cloudsync.snapshot(db, tmp_path / "cloud.sqlite3", strip_for_cloud=True)
    cloudsync.snapshot(db, tmp_path / "local.sqlite3", strip_for_cloud=False)
    cloud = sqlite3.connect(tmp_path / "cloud.sqlite3")
    assert cloud.execute("SELECT COUNT(*) FROM kite_session").fetchone()[0] == 0
    assert cloud.execute("SELECT COUNT(*) FROM instruments").fetchone()[0] == 0
    assert cloud.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    assert b"SECRET-TOKEN" not in (tmp_path / "cloud.sqlite3").read_bytes()
    local = sqlite3.connect(tmp_path / "local.sqlite3")
    assert local.execute("SELECT COUNT(*) FROM kite_session").fetchone()[0] == 1   # local restore is complete
    assert not list(tmp_path.glob("*.part"))


async def test_export_has_complete_readable_history(tmp_path):
    rig = make(conn=open_db(tmp_path / "live.sqlite3"))
    # a trade from before the journal existed (no journal record)
    rig.conn.execute("INSERT INTO trades(instrument_token, exchange, tradingsymbol, side, limit_price, quantity,"
                     " target_pct, sl_pct, tick_size, lot_size, status, dry_run, created_at, updated_at, realized_pnl,"
                     " closed_at, filled_quantity) VALUES (1,'NSE','OLD','LONG','10',1,'0.5','0.3','0.05',1,'CLOSED',0,"
                     " '2026-10-22T09:15:00+05:30','n','2.5','2026-10-22T09:20:00+05:30',1)")
    tid = await rig.engine.place_entry(event())
    await rig.settle()
    await rig.fill(rig.orders(tid, "ENTRY")[0]["order_id"], 100, "100")
    await rig.fill(rig.live("TARGET", tid)["order_id"], 100, "100.50")
    rig.engine.journal.annotate(tid, notes="clean breakout", tags=["orb"])
    rig.conn.close()

    info = cloudsync.run(tmp_path / "live.sqlite3", tmp_path / "local", tmp_path / "cloud", date(2026, 10, 22))
    h = tmp_path / "cloud" / "history"
    trades = read_csv(h / "trades.csv")
    assert [t["tradingsymbol"] for t in trades] == ["OLD", "INFY"]
    infy = trades[1]
    assert (infy["exit_type"], infy["gross_pnl"], infy["notes"], infy["tags"]) == ("target", "50.00", "clean breakout", "orb")
    assert len(read_csv(h / "orders.csv")) == 3
    assert {e["kind"] for e in read_csv(h / "journal_events.csv")} >= {"PLACED", "ENTRY_FILL", "LEG_FILL"}
    daily = read_csv(h / "daily_pnl.csv")
    assert daily[0]["date"] == "2026-10-22" and int(daily[0]["trades"]) >= 1
    assert info["exported"]["trades"] == 2
    assert (tmp_path / "local" / "kite_scalp-2026-10-22.sqlite3").exists()
    assert (tmp_path / "cloud" / "backups" / "kite_scalp-2026-10-22.sqlite3").exists()
    assert (tmp_path / "cloud" / "README.txt").exists()
    assert not list((tmp_path / "cloud").rglob(".env"))


def test_target_folder(tmp_path):
    assert cloudsync.resolve_target("off") is None
    t = cloudsync.resolve_target(str(tmp_path))
    assert t.parent == tmp_path / "kite-scalp" and t.name == cloudsync.machine_name()


def test_auto_detects_icloud_on_mac(tmp_path, monkeypatch):
    monkeypatch.setattr(cloudsync.sys, "platform", "darwin")
    icloud = tmp_path / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    assert cloudsync.detect_cloud_root(home=tmp_path, env={}) is None
    icloud.mkdir(parents=True)
    assert cloudsync.detect_cloud_root(home=tmp_path, env={}) == icloud


def test_auto_detects_onedrive_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(cloudsync.sys, "platform", "win32")
    (tmp_path / "OD").mkdir()
    assert cloudsync.detect_cloud_root(home=tmp_path, env={"OneDrive": str(tmp_path / "OD")}) == tmp_path / "OD"


def test_status_warnings(tmp_path):
    now = datetime(2026, 12, 9, 10, 0, tzinfo=IST)
    assert "only on this computer" in cloudsync.status_dict(None, None, now)["problem"]
    assert "failed" in cloudsync.status_dict({"error": "disk full"}, tmp_path, now)["problem"]
    stale = {"ok_at": (now - timedelta(days=2)).isoformat()}
    assert "older than a day" in cloudsync.status_dict(stale, tmp_path, now)["problem"]
    fresh = {"ok_at": (now - timedelta(minutes=5)).isoformat()}
    assert cloudsync.status_dict(fresh, tmp_path, now)["problem"] is None
