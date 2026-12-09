"""Operating-system integration: keep the computer awake, refuse a second copy,
and notice when the process was suspended anyway.

Found in the 2026-12-09 audit: on 2026-12-03 the Mac slept from 09:24 to 12:22
with the app running, so no fills or stop-losses were tracked and the 15:10
square-off ran at 15:23.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any

log = logging.getLogger(__name__)


# ================================================================ keep awake


class KeepAwake:
    """Prevent idle system sleep while this process runs (the display may still turn off).

    macOS: `caffeinate -i -s -w <pid>` (ends by itself when we exit). Windows:
    SetThreadExecutionState on the main thread. Linux: systemd-inhibit if present.
    A closed MacBook lid still sleeps unless an external display is attached.
    """

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self.method: str | None = None

    def start(self) -> str | None:
        try:
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                self._proc = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])
                self.method = "caffeinate"
            elif sys.platform == "win32":
                import ctypes
                es_continuous, es_system_required = 0x80000000, 0x00000001
                if ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required):  # type: ignore[attr-defined]
                    self.method = "SetThreadExecutionState"
            elif shutil.which("systemd-inhibit"):
                self._proc = subprocess.Popen(
                    ["systemd-inhibit", "--what=idle:sleep", "--who=kite-scalp",
                     "--why=Trading app running", "--mode=block", "sleep", "infinity"])
                self.method = "systemd-inhibit"
        except Exception as exc:  # noqa: BLE001 - never stop the app over this
            log.warning("could not keep the computer awake: %s", exc)
        if self.method:
            log.info("keeping the computer awake while running (%s)", self.method)
        else:
            log.warning("no way to prevent sleep on this system; the app stops while the computer sleeps")
        return self.method

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
        if self.method == "SetThreadExecutionState":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)  # type: ignore[attr-defined]


# ================================================================ single instance


class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    """An OS file lock next to the database. Released automatically if the process dies."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path.with_suffix(".lock")
        self._fh: IO[str] | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115 - held for the process lifetime
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise AlreadyRunning(self._message()) from exc
        # Second check: OS file locks are not always enforced on shared or network folders
        # (seen on a Docker folder shared from macOS). The lock file holds the owner's PID.
        fh.seek(0)
        owner = fh.read().strip()
        if sys.platform != "win32" and owner.isdigit() and _running_kite_scalp(int(owner)):
            fh.close()
            raise AlreadyRunning(self._message())
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh

    def _message(self) -> str:
        return (f"Another copy of kite-scalp is already running with this database ({self.path.parent}). "
                "Use that copy, or stop it first: two copies would both manage the same orders.")

    def release(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


def _running_kite_scalp(pid: int) -> bool:
    """Is `pid` a live kite-scalp process other than this one? (POSIX only.)"""
    if pid == os.getpid() or pid <= 0:
        return False
    try:
        os.kill(pid, 0)                     # signal 0: existence check only
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                         # exists, owned by another user: assume it's running
    proc = Path(f"/proc/{pid}/cmdline")
    try:
        cmd = (proc.read_bytes().replace(b"\0", b" ").decode(errors="replace") if proc.exists() else
               subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True,
                              timeout=5).stdout)
    except (OSError, subprocess.SubprocessError):
        return True
    return "kite_scalp" in cmd             # a stale PID now used by another program doesn't count


# ================================================================ suspend detection


class SuspendMonitor:
    """Detect that the process was frozen (system sleep): wall-clock time jumps past the tick."""

    def __init__(self, interval_s: float = 5.0, threshold_s: float = 60.0,
                 wall: Any = time.time) -> None:
        self.interval_s = interval_s
        self.threshold_s = threshold_s
        self._wall = wall
        self._last = wall()

    def tick(self) -> tuple[float, float] | None:
        """Call every interval_s. Returns (suspended_from, resumed_at) as epoch seconds after a freeze."""
        now = self._wall()
        gap = now - self._last
        self._last = now
        if gap - self.interval_s >= self.threshold_s:
            return now - gap + self.interval_s, now
        return None
