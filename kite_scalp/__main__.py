"""Entry point: python -m kite_scalp"""

from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import webbrowser

import uvicorn

from .app import create_app
from .config import ConfigError, load_settings
from .logging_setup import setup_logging
from .system import AlreadyRunning, InstanceLock, KeepAwake

log = logging.getLogger(__name__)
RESTART = 3  # exit code: the launcher starts the app again


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host if host not in ("0.0.0.0", "") else "127.0.0.1", port)) != 0


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_dir, settings.timezone, settings.log_level)

    lock = InstanceLock(settings.db_path)
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        print(exc, file=sys.stderr)
        log.error("%s", exc)
        return 2
    if not _port_free(settings.host, settings.port):
        msg = f"Port {settings.port} is already in use. Close the other program or set PORT in .env."
        print(msg, file=sys.stderr)
        log.error(msg)
        return 2

    awake = KeepAwake()
    method = awake.start() if settings.keep_awake else None
    if settings.live:
        log.warning("LIVE MODE: real orders will be sent to the exchange")
    url = f"http://127.0.0.1:{settings.port}/"
    if settings.open_browser:
        threading.Timer(1.5, webbrowser.open, args=(url,)).start()
    # Under the launcher, exit code RESTART asks it to start the app again (Settings page).
    restart_requested = False
    server: uvicorn.Server | None = None

    def request_restart() -> None:
        nonlocal restart_requested
        restart_requested = True
        if server is not None:
            server.should_exit = True

    under_launcher = os.environ.get("KITE_SCALP_LAUNCHER") == "1"
    app = create_app(settings, system_info={"keep_awake": method},
                     on_restart=request_restart if under_launcher else None)
    server = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None))
    try:
        server.run()
    finally:
        awake.stop()
        lock.release()
    return RESTART if restart_requested else 0


if __name__ == "__main__":
    raise SystemExit(main())
