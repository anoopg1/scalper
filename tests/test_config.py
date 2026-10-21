from datetime import time

import pytest

from kite_scalp.config import ConfigError, load_settings


def load(tmp_path, **env):
    return load_settings(env_file=tmp_path / "missing.env", environ=env)


def test_defaults(tmp_path):
    s = load(tmp_path)
    assert s.dry_run is True
    assert s.protection_mode == "program"
    assert s.timezone.key == "Asia/Kolkata"
    assert s.auto_squareoff_time == time(15, 10)
    assert not s.has_credentials


def test_reads_env_file_and_environ_overrides(tmp_path):
    f = tmp_path / ".env"
    f.write_text("API_KEY=k\nAPI_SECRET=s\nAUTO_SQUAREOFF_TIME=15:05\nDRY_RUN=true\n")
    s = load_settings(env_file=f, environ={"AUTO_SQUAREOFF_TIME": "15:12"})
    assert s.has_credentials
    assert s.auto_squareoff_time == time(15, 12)


@pytest.mark.parametrize("raw, expected", [("false", False), ("FALSE", False), ("0", False),
                                           ("true", True), ("1", True)])
def test_dry_run_parsing(tmp_path, raw, expected):
    assert load(tmp_path, DRY_RUN=raw).dry_run is expected


@pytest.mark.parametrize("env", [
    {"DRY_RUN": "maybe"},
    {"DRY_RUN": ""},
    {"AUTO_SQUAREOFF_TIME": "3pm"},
    {"AUTO_SQUAREOFF_TIME": "25:00"},
    {"PROTECTION_MODE": "gtt"},
    {"PROTECTION_MODE": "bo"},  # not implemented until approved
    {"TIMEZONE": "Mars/Base"},
    {"PORT": "http"},
])
def test_invalid_values_fail_loudly(tmp_path, env):
    with pytest.raises(ConfigError):
        load(tmp_path, **env)


def test_public_dict_has_no_secrets(tmp_path):
    s = load(tmp_path, API_KEY="key123", API_SECRET="secret456")
    flat = repr(s.public_dict())
    assert "key123" not in flat and "secret456" not in flat
