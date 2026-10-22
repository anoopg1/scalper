"""Entry point: python -m kite_scalp"""

from __future__ import annotations

import sys

import uvicorn

from .app import LiveModeNotApproved, create_app
from .config import ConfigError, load_settings
from .logging_setup import setup_logging


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_dir, settings.timezone, settings.log_level)
    try:
        app = create_app(settings)
    except LiveModeNotApproved as exc:
        print(exc, file=sys.stderr)
        return 2
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
