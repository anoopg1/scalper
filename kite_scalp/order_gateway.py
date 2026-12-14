"""Order gateway: send Kite order requests from a fixed (static) IP.

Kite accepts place/modify/cancel only from the IP registered for the API key, and
SEBI requires that IP to be yours alone. A home 5G/mobile connection has neither a
fixed nor an exclusive IP, so order requests go out through a small cloud server
that has one:

    this computer --SSH tunnel (encrypted)--> your server (static IP) --> api.kite.trade

The app starts and supervises the tunnel itself:
    ssh -N -D 127.0.0.1:<local port> user@server
which gives a local SOCKS5 proxy. Only the order client uses it; prices, login and
reads go direct, because Kite checks the IP only on order requests.

Safety: every HEALTH_INTERVAL_S the app fetches its public IP *through the tunnel*
and compares it with the IP you registered (ORDER_GATEWAY_IP). Orders are refused,
with a clear reason, unless that check has passed recently. They are never sent
from a different address.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger(__name__)

# api64 answers over IPv6 when the server would use IPv6 (as it would for api.kite.trade,
# which has an IPv6 address too), so an unregistered IPv6 exit is caught, not missed.
IP_CHECK_URL = "https://api64.ipify.org"
HEALTH_INTERVAL_S = 30
HEALTHY_FOR_S = 90           # a passed check stays valid this long
RESTART_BACKOFF_S = (2, 5, 10, 30, 60)
TUNNEL_WARMUP_S = (1.0, 1.5, 2.0, 3.0)   # retries right after (re)starting ssh


@dataclass(frozen=True)
class GatewayConfig:
    host: str = ""            # server address (IP or name)
    user: str = "ubuntu"
    key_path: str = ""        # SSH private key (no passphrase, or loaded in ssh-agent)
    ssh_port: int = 22
    expected_ip: str = ""     # the static IP registered with Kite
    local_port: int = 1080
    proxy_url: str = ""       # advanced: an existing SOCKS/HTTP proxy instead of the managed tunnel

    @property
    def enabled(self) -> bool:
        return bool(self.host or self.proxy_url)

    @property
    def proxy(self) -> str:
        return self.proxy_url or f"socks5h://127.0.0.1:{self.local_port}"

    def ssh_command(self, ssh: str = "ssh") -> list[str]:
        cmd = [ssh, "-N", "-D", f"127.0.0.1:{self.local_port}",
               "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
               "-o", "BatchMode=yes",                      # never wait for a password prompt
               "-o", "StrictHostKeyChecking=accept-new",   # trust the server on first connect, then pin it
               "-p", str(self.ssh_port)]
        if self.key_path:
            cmd += ["-i", str(Path(self.key_path).expanduser()), "-o", "IdentitiesOnly=yes"]
        return cmd + [f"{self.user}@{self.host}"]


class GatewayDown(Exception):
    pass


def public_ip_via(proxy: str, timeout: float = 8.0) -> str:
    """Blocking: the address the internet sees for requests sent through `proxy`."""
    r = requests.get(IP_CHECK_URL, proxies={"http": proxy, "https": proxy}, timeout=timeout)
    r.raise_for_status()
    return r.text.strip()


class OrderGateway:
    def __init__(self, cfg: GatewayConfig, now: Callable[[], datetime],
                 spawn: Callable[[list[str]], Any] | None = None,
                 check_ip: Callable[[str], str] | None = None) -> None:
        self.cfg = cfg
        self.now = now
        self._spawn = spawn or (lambda cmd: subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
        self._check_ip = check_ip or (lambda proxy: public_ip_via(proxy))
        self._proc: Any = None
        self._restarts = 0
        self.state: dict[str, Any] = {"enabled": cfg.enabled, "ok": False, "ip": None, "checked_at": None,
                                      "error": None if cfg.enabled else "not configured"}

    @property
    def proxies(self) -> dict[str, str]:
        return {"http": self.cfg.proxy, "https": self.cfg.proxy}

    # ------------------------------------------------------------ tunnel

    def _tunnel_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure_tunnel(self) -> bool:
        """Start ssh if it is not running. True when a new tunnel was just started."""
        if not self.cfg.host or self._tunnel_alive():
            return False
        if self._proc is not None:
            err = (self._proc.stderr.read().decode(errors="replace").strip()[-300:]
                   if getattr(self._proc, "stderr", None) else "")
            log.warning("order gateway tunnel exited (code %s) %s", self._proc.poll(), err)
            self.state["error"] = f"SSH tunnel to {self.cfg.host} stopped: {err or 'connection lost'}"
        ssh = shutil.which("ssh") or "ssh"
        self._proc = self._spawn(self.cfg.ssh_command(ssh))
        self._restarts += 1
        log.info("order gateway: SSH tunnel to %s@%s started", self.cfg.user, self.cfg.host)
        return True

    def stop(self) -> None:
        if self._tunnel_alive():
            self._proc.terminate()

    # ------------------------------------------------------------ health

    async def check(self) -> dict[str, Any]:
        """Confirm orders would leave from the registered IP. Runs the blocking check in a thread."""
        if not self.cfg.enabled:
            return self.state
        started = self.ensure_tunnel()
        waits = TUNNEL_WARMUP_S if started else ()   # ssh needs a moment to connect
        for attempt in range(len(waits) + 1):
            try:
                ip = await asyncio.to_thread(self._check_ip, self.cfg.proxy)
                break
            except Exception as exc:  # noqa: BLE001 - any failure means "not confirmed"
                if attempt < len(waits) and self._tunnel_alive():
                    await asyncio.sleep(waits[attempt])
                    continue
                self._set(False, None, f"cannot reach the internet through the gateway ({type(exc).__name__})")
                return self.state
        if self.cfg.expected_ip and ip != self.cfg.expected_ip:
            self._set(False, ip, f"traffic leaves from {ip}, not the registered {self.cfg.expected_ip}")
        else:
            self._set(True, ip, None)
            self._restarts = 0
        return self.state

    def _set(self, ok: bool, ip: str | None, error: str | None) -> None:
        if ok != self.state["ok"] or error != self.state["error"]:
            (log.info if ok else log.warning)("order gateway %s%s", "OK via " + str(ip) if ok else "DOWN: ",
                                               "" if ok else error)
        self.state.update(ok=ok, ip=ip, error=error, checked_at=self.now().isoformat())

    def require(self) -> None:
        """Raise GatewayDown unless a recent check confirmed the registered IP."""
        if not self.cfg.enabled:
            return
        if self.cfg.host and not self._tunnel_alive():
            raise GatewayDown(f"Order gateway not confirmed: SSH tunnel to {self.cfg.host} is not running. "
                              "Orders are not sent from any other IP.")
        s = self.state
        fresh = s["checked_at"] and (self.now() - datetime.fromisoformat(s["checked_at"])).total_seconds() <= HEALTHY_FOR_S
        if not (s["ok"] and fresh):
            raise GatewayDown(f"Order gateway not confirmed: {s['error'] or 'no recent check'}. "
                              "Orders are not sent from any other IP.")

    async def run(self) -> None:
        """Background loop: keep the tunnel up and the check fresh."""
        while True:
            await self.check()
            delay = HEALTH_INTERVAL_S if self.state["ok"] else RESTART_BACKOFF_S[
                min(self._restarts, len(RESTART_BACKOFF_S) - 1)]
            await asyncio.sleep(delay)
