from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from kite_scalp.db import open_db
from kite_scalp.session import SessionStore, token_expiry

IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize("login, expiry", [
    (datetime(2026, 10, 22, 8, 45, tzinfo=IST), datetime(2026, 10, 23, 6, 0, tzinfo=IST)),
    (datetime(2026, 10, 22, 23, 59, tzinfo=IST), datetime(2026, 10, 23, 6, 0, tzinfo=IST)),
    (datetime(2026, 10, 22, 3, 0, tzinfo=IST), datetime(2026, 10, 22, 6, 0, tzinfo=IST)),
    (datetime(2026, 10, 22, 6, 0, tzinfo=IST), datetime(2026, 10, 23, 6, 0, tzinfo=IST)),
    # Same instant given in UTC: 03:30 UTC = 09:00 IST
    (datetime(2026, 10, 22, 3, 30, tzinfo=timezone.utc), datetime(2026, 10, 23, 6, 0, tzinfo=IST)),
])
def test_token_expiry_is_next_0600_ist(login, expiry):
    assert token_expiry(login) == expiry


def test_store_roundtrip_and_expiry():
    store = SessionStore(open_db(":memory:"))
    login = datetime(2026, 10, 22, 9, 0, tzinfo=IST)
    store.save("AB1234", "tok", login)
    assert store.load_valid(login + timedelta(hours=20)).access_token == "tok"
    assert store.load_valid(datetime(2026, 10, 23, 6, 0, tzinfo=IST)) is None
    store.clear()
    assert store.load() is None


def test_store_replaces_previous_token():
    store = SessionStore(open_db(":memory:"))
    login = datetime(2026, 10, 22, 9, 0, tzinfo=IST)
    store.save("AB1234", "old", login)
    store.save("AB1234", "new", login)
    assert store.load().access_token == "new"
