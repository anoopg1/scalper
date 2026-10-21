"""Console + rotating file logging with timestamps in the configured time zone."""

from __future__ import annotations

import logging
import logging.handlers
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class ZoneFormatter(logging.Formatter):
    def __init__(self, tz: ZoneInfo) -> None:
        super().__init__(FORMAT)
        self.tz = tz

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        dt = datetime.fromtimestamp(record.created, self.tz)
        return f"{dt:%Y-%m-%d %H:%M:%S}.{int(record.msecs):03d}{dt:%z}"


def setup_logging(log_dir: Path, tz: ZoneInfo, level: str = "INFO") -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = ZoneFormatter(tz)

    file_handler = logging.handlers.TimedRotatingFileHandler(
        log_dir / "kite_scalp.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers[:] = [file_handler, console]
    root.setLevel(level)
