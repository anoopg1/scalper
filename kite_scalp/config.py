"""Settings loaded from .env (and the process environment)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PROTECTION_MODES = ("program", "bo")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    api_key: str
    api_secret: str
    timezone: ZoneInfo
    auto_squareoff_time: time
    protection_mode: str
    dry_run: bool
    host: str
    port: int
    db_path: Path
    indices_config: Path
    log_dir: Path
    log_level: str
    keep_awake: bool = True
    open_browser: bool = True
    cloud_dir: str = ""          # '' = auto-detect a synced cloud folder, 'off' = none
    gateway: Any = None          # order_gateway.GatewayConfig

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    @property
    def live(self) -> bool:
        return not self.dry_run

    def public_dict(self) -> dict[str, object]:
        """Settings safe to show in the UI. Never includes secrets."""
        return {
            "timezone": self.timezone.key,
            "auto_squareoff_time": self.auto_squareoff_time.strftime("%H:%M"),
            "protection_mode": self.protection_mode,
            "dry_run": self.dry_run,
            "has_credentials": self.has_credentials,
        }


def _parse_bool(raw: str, name: str) -> bool:
    v = raw.strip().lower()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _parse_hhmm(raw: str, name: str) -> time:
    try:
        hh, mm = raw.strip().split(":")
        return time(int(hh), int(mm))
    except ValueError as exc:
        raise ConfigError(f"{name} must be HH:MM, got {raw!r}") from exc


def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_settings(env_file: Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    """Load settings. Process environment overrides .env values."""
    env_file = env_file if env_file is not None else PROJECT_ROOT / ".env"
    values: dict[str, str] = {
        k: v for k, v in dotenv_values(env_file).items() if v is not None
    } if env_file.exists() else {}
    values.update(os.environ if environ is None else environ)

    def get(name: str, default: str) -> str:
        return values.get(name, default)

    tz_name = get("TIMEZONE", "Asia/Kolkata")
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"TIMEZONE {tz_name!r} is not a known time zone") from exc

    mode = get("PROTECTION_MODE", "program").strip().lower()
    if mode not in PROTECTION_MODES:
        raise ConfigError(f"PROTECTION_MODE must be one of {PROTECTION_MODES}, got {mode!r}")
    if mode == "bo":
        raise ConfigError("PROTECTION_MODE=bo is not implemented. Use program.")

    try:
        port = int(get("PORT", "8000"))
    except ValueError as exc:
        raise ConfigError("PORT must be an integer") from exc

    return Settings(
        api_key=get("API_KEY", "").strip(),
        api_secret=get("API_SECRET", "").strip(),
        timezone=tz,
        auto_squareoff_time=_parse_hhmm(get("AUTO_SQUAREOFF_TIME", "15:10"), "AUTO_SQUAREOFF_TIME"),
        protection_mode=mode,
        dry_run=_parse_bool(get("DRY_RUN", "true"), "DRY_RUN"),
        host=get("HOST", "127.0.0.1"),
        port=port,
        db_path=_resolve(get("DB_PATH", "data/kite_scalp.sqlite3")),
        indices_config=_resolve(get("INDICES_CONFIG", "config/indices.toml")),
        log_dir=_resolve(get("LOG_DIR", "logs")),
        log_level=get("LOG_LEVEL", "INFO").upper(),
        keep_awake=_parse_bool(get("KEEP_AWAKE", "true"), "KEEP_AWAKE"),
        open_browser=_parse_bool(get("OPEN_BROWSER", "true"), "OPEN_BROWSER"),
        cloud_dir=get("CLOUD_DIR", "").strip(),
        gateway=_gateway(get),
    )


def _gateway(get: Any) -> Any:
    from .order_gateway import GatewayConfig

    def port(name: str, default: str) -> int:
        try:
            n = int(get(name, default) or default)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a number") from exc
        if not 1 <= n <= 65535:
            raise ConfigError(f"{name} must be between 1 and 65535")
        return n

    cfg = GatewayConfig(
        host=get("ORDER_GATEWAY_HOST", "").strip(), user=get("ORDER_GATEWAY_USER", "ubuntu").strip() or "ubuntu",
        key_path=get("ORDER_GATEWAY_KEY", "").strip(), ssh_port=port("ORDER_GATEWAY_SSH_PORT", "22"),
        expected_ip=get("ORDER_GATEWAY_IP", "").strip(), local_port=port("ORDER_GATEWAY_LOCAL_PORT", "1080"),
        proxy_url=get("ORDER_PROXY", "").strip())
    if cfg.enabled and not cfg.expected_ip:
        raise ConfigError("ORDER_GATEWAY_IP (the static IP registered with Kite) is required with an order gateway")
    if cfg.host and any(c in cfg.host for c in " @;|&$`"):
        raise ConfigError("ORDER_GATEWAY_HOST must be a plain host name or IP address")
    return cfg
