"""Read and update .env from the Settings page.

Only the keys below can be changed. Values are validated with the same parser
the app starts with, so a bad value can never be written. The API secret is
write-only: it is never sent back to the browser. Comments, order and unknown
keys in .env are preserved.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from .config import ConfigError, load_settings
from .maintenance import secure

GATEWAY_KEYS = ("ORDER_GATEWAY_HOST", "ORDER_GATEWAY_USER", "ORDER_GATEWAY_KEY", "ORDER_GATEWAY_SSH_PORT",
                "ORDER_GATEWAY_IP")
EDITABLE = ("API_KEY", "API_SECRET", "DRY_RUN", "AUTO_SQUAREOFF_TIME", "KEEP_AWAKE", "OPEN_BROWSER", "PORT",
            "CLOUD_DIR", *GATEWAY_KEYS)
GO_LIVE_PHRASE = "GO LIVE"
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class SettingsError(ValueError):
    pass


def read(env_path: Path) -> dict[str, Any]:
    """Current values for the Settings page (the secret only as set / not set)."""
    v = {k: val for k, val in dotenv_values(env_path).items() if val is not None} if env_path.exists() else {}
    return {
        "API_KEY": v.get("API_KEY", ""),
        "API_SECRET_SET": bool(v.get("API_SECRET", "").strip()),
        "DRY_RUN": v.get("DRY_RUN", "true").strip().lower() not in ("false", "0", "no"),
        "AUTO_SQUAREOFF_TIME": v.get("AUTO_SQUAREOFF_TIME", "15:10"),
        "KEEP_AWAKE": v.get("KEEP_AWAKE", "true").strip().lower() not in ("false", "0", "no"),
        "OPEN_BROWSER": v.get("OPEN_BROWSER", "true").strip().lower() not in ("false", "0", "no"),
        "PORT": int(v.get("PORT", "8000") or 8000),
        "CLOUD_DIR": v.get("CLOUD_DIR", ""),
        "ORDER_GATEWAY_HOST": v.get("ORDER_GATEWAY_HOST", ""),
        "ORDER_GATEWAY_USER": v.get("ORDER_GATEWAY_USER", "ubuntu"),
        "ORDER_GATEWAY_KEY": v.get("ORDER_GATEWAY_KEY", ""),
        "ORDER_GATEWAY_SSH_PORT": v.get("ORDER_GATEWAY_SSH_PORT", "22"),
        "ORDER_GATEWAY_IP": v.get("ORDER_GATEWAY_IP", ""),
    }


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip()
    if "\n" in text or "\r" in text:
        raise SettingsError("values cannot contain line breaks")
    return text


def update(env_path: Path, changes: dict[str, Any], confirm: str | None = None) -> dict[str, Any]:
    """Validate and write `changes` to .env. Returns {'changed': [...], 'live': bool}."""
    unknown = set(changes) - set(EDITABLE)
    if unknown:
        raise SettingsError(f"these settings cannot be changed here: {', '.join(sorted(unknown))}")
    clean = {k: _text(v) for k, v in changes.items()}
    if "API_SECRET" in clean and not clean["API_SECRET"]:
        del clean["API_SECRET"]            # blank means "keep the current secret"

    current = {k: v for k, v in dotenv_values(env_path).items() if v is not None} if env_path.exists() else {}
    merged = {**current, **clean}
    try:
        settings = load_settings(env_file=Path(os.devnull), environ=merged)
    except ConfigError as exc:
        raise SettingsError(str(exc)) from exc

    cloud = clean.get("CLOUD_DIR", "")
    if cloud and cloud.lower() not in ("off", "none") and not Path(os.path.expanduser(cloud)).is_dir():
        raise SettingsError(f"cloud folder not found: {cloud}")

    key = clean.get("ORDER_GATEWAY_KEY", "")
    if key and not Path(os.path.expanduser(key)).is_file():
        raise SettingsError(f"SSH key file not found: {key}")

    going_live = "DRY_RUN" in clean and settings.live and read(env_path)["DRY_RUN"]
    if going_live and (confirm or "").strip().upper() != GO_LIVE_PHRASE:
        raise SettingsError(f'Switching to LIVE sends real orders. Type "{GO_LIVE_PHRASE}" to confirm.')

    changed = [k for k, v in clean.items() if current.get(k) != v]
    if changed:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        done = set()
        for i, line in enumerate(lines):
            m = _LINE.match(line)
            if m and m.group(1) in clean and m.group(1) not in done:
                lines[i] = f"{m.group(1)}={clean[m.group(1)]}"
                done.add(m.group(1))
        lines += [f"{k}={clean[k]}" for k in clean if k not in done]
        tmp = env_path.with_name(env_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        secure(tmp)
        tmp.replace(env_path)
        secure(env_path)
    return {"changed": [k if k != "API_SECRET" else "API_SECRET (hidden)" for k in changed], "live": settings.live}
