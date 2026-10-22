"""Kite access token persistence. A token is valid until 06:00 IST after login."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

EXPIRY_TIME = time(6, 0)
KITE_TZ = ZoneInfo("Asia/Kolkata")  # Kite's expiry is defined in IST regardless of TIMEZONE


def token_expiry(login_at: datetime) -> datetime:
    """The first 06:00 IST strictly after `login_at`."""
    local = login_at.astimezone(KITE_TZ)
    six = datetime.combine(local.date(), EXPIRY_TIME, tzinfo=KITE_TZ)
    return six if local < six else six + timedelta(days=1)


@dataclass(frozen=True)
class Session:
    user_id: str
    access_token: str
    login_time: datetime
    expires_at: datetime

    def valid_at(self, now: datetime) -> bool:
        return now < self.expires_at


class SessionStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def save(self, user_id: str, access_token: str, login_at: datetime) -> Session:
        session = Session(user_id, access_token, login_at, token_expiry(login_at))
        self.conn.execute(
            "INSERT OR REPLACE INTO kite_session(id, user_id, access_token, login_time, expires_at)"
            " VALUES (1, ?, ?, ?, ?)",
            (user_id, access_token, login_at.isoformat(), session.expires_at.isoformat()),
        )
        return session

    def load(self) -> Session | None:
        row = self.conn.execute("SELECT * FROM kite_session WHERE id = 1").fetchone()
        if row is None:
            return None
        return Session(
            row["user_id"],
            row["access_token"],
            datetime.fromisoformat(row["login_time"]),
            datetime.fromisoformat(row["expires_at"]),
        )

    def load_valid(self, now: datetime) -> Session | None:
        session = self.load()
        if session is None or not session.valid_at(now):
            return None
        return session

    def clear(self) -> None:
        self.conn.execute("DELETE FROM kite_session")
