from fastapi.testclient import TestClient
from kiteconnect import KiteConnect

from kite_scalp.app import create_app
from kite_scalp.config import load_settings


def test_health_reports_mode_without_secrets(tmp_path):
    settings = load_settings(
        env_file=tmp_path / "none",
        environ={"DB_PATH": str(tmp_path / "t.sqlite3"), "API_KEY": "k1", "API_SECRET": "s1"},
    )
    with TestClient(create_app(settings)) as client:
        body = client.get("/api/health").json()
        assert body["dry_run"] is True
        assert body["schema_version"] == 1
        assert "s1" not in str(body)
        assert client.get("/").status_code == 200


def test_order_endpoints_are_blocked_in_tests():
    import pytest

    with pytest.raises(AssertionError, match="live KiteConnect.place_order"):
        KiteConnect(api_key="x").place_order(variety="regular")
