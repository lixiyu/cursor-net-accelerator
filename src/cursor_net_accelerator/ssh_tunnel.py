"""本机 ssh -D：由 SSH 配置连到中转机，在本地开一个 SOCKS5。可同时开多台。"""

from __future__ import annotations

import logging
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .relay import assign_relay_ports, normalize_ssh_host

log = logging.getLogger(__name__)

ProbeFn = Callable[[int], tuple[bool, float | None, str | None]]
ChangeFn = Callable[[dict], None]


def build_ssh_command(host: str, local_port: int) -> list[str]:
    """参数全部走 argv，不经 shell。主机名、端口、密钥交给 ssh 配置。"""
    target = normalize_ssh_host(host)
    if not target:
        raise ValueError("先填写中转机名称")
    port = int(local_port)
    if not 1 <= port <= 65535:
        raise ValueError("中转本地端口无效")
    return [
        "ssh",
        "-N",
        "-D",
        f"127.0.0.1:{port}",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "TCPKeepAlive=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        target,
    ]


def port_open(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class _Channel:
    host: str
    port: int
    log_path: Path
    proc: subprocess.Popen[bytes] | None = None
    log_fp: Any = None
    healthy: bool = False
    last_error: str | None = None
    reachable: bool | None = None
    reach_ms: float | None = None
    reach_error: str | None = None
    probed_at: float = 0.0
    ips: list[dict[str, Any]] = field(default_factory=list)


class RelaySupervisor:
    """按配置拉起或停掉多条 ssh -D。前面的机器优先，后面的作备用。"""

    def __init__(
        self,
        *,
        stop_event: threading.Event,
        log_path: Path,
        probe: ProbeFn,
        on_change: ChangeFn | None = None,
    ) -> None:
        self._stop = stop_event
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._log_path = log_path
        self._probe = probe
        self._on_change = on_change
        self.mode = "off"
        self.ssh_hosts: list[str] = []
        self.local_port = 18766
        self.dial = "hostname"
        self._channels: dict[str, _Channel] = {}
        self._order: list[str] = []
        self._thread: threading.Thread | None = None
        self._last_sig: tuple | None = None

    def configure(
        self,
        *,
        mode: str,
        local_port: int,
        dial: str,
        ssh_host: str = "",
        ssh_hosts: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if ssh_hosts is None:
            hosts = [ssh_host] if ssh_host else []
        else:
            hosts = [host for host in ssh_hosts if host]
        with self._lock:
            changed = (
                mode != self.mode
                or hosts != self.ssh_hosts
                or int(local_port) != self.local_port
                or dial != self.dial
            )
            self.mode = mode
            self.ssh_hosts = list(hosts)
            self.local_port = int(local_port)
            self.dial = dial
            if changed:
                for channel in self._channels.values():
                    channel.reachable = None
                    channel.reach_ms = None
                    channel.reach_error = None
                    channel.ips = []
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self.loop, name="relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._wake.set()
        self._stop_all()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def tunnel_up(self) -> bool:
        return bool(self.up_ports())

    def up_ports(self) -> list[int]:
        return [port for _host, port in self.up_endpoints()]

    def up_endpoints(self) -> list[tuple[str, int]]:
        with self._lock:
            found: list[tuple[str, int]] = []
            for host in self._order:
                channel = self._channels.get(host)
                if channel is not None and channel.healthy:
                    found.append((channel.host, channel.port))
            return found

    def set_ip_rows(self, port: int, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            for channel in self._channels.values():
                if channel.port == int(port):
                    channel.ips = list(rows)
                    return

    def status(self) -> dict:
        with self._lock:
            return self._status_locked()

    def loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            with self._lock:
                should = self.mode in ("always", "fallback") and bool(self.ssh_hosts)
                hosts = list(self.ssh_hosts)
                base = self.local_port
            if not should:
                self._stop_all()
                self._notify()
                if self._wait(0.4):
                    break
                continue
            try:
                desired = assign_relay_ports(hosts, base)
            except ValueError as exc:
                self._stop_all()
                log.warning("relay ports: %s", exc)
                self._notify()
                if self._wait(2.0):
                    break
                continue
            self._reconcile(desired)
            self._probe_due()
            self._notify()
            if self._wait(2.0):
                break
        self._stop_all()

    def _wait(self, seconds: float) -> bool:
        if self._stop.is_set():
            return True
        self._wake.wait(seconds)
        return self._stop.is_set()

    def _reconcile(self, desired: list[tuple[str, int]]) -> None:
        wanted = {host: port for host, port in desired}
        with self._lock:
            stale = [
                host
                for host, channel in self._channels.items()
                if wanted.get(host) != channel.port
            ]
        for host in stale:
            with self._lock:
                channel = self._channels.pop(host, None)
            if channel is not None:
                self._stop_channel(channel)
        order: list[str] = []
        for host, port in desired:
            with self._lock:
                channel = self._channels.get(host)
                if channel is None:
                    channel = _Channel(
                        host=host,
                        port=port,
                        log_path=self._log_for(port),
                    )
                    self._channels[host] = channel
            if not self._channel_ok(channel):
                channel.healthy = False
                err = self._spawn(channel)
                if self._channel_ok(channel):
                    channel.healthy = True
                    channel.last_error = None
                else:
                    channel.healthy = False
                    channel.last_error = err or self._tail(channel.log_path) or "中转端口未就绪"
            else:
                channel.healthy = True
                channel.last_error = None
            order.append(host)
        with self._lock:
            self._order = order

    def _probe_due(self) -> None:
        now = time.monotonic()
        with self._lock:
            due = [
                channel
                for host in self._order
                if (channel := self._channels.get(host)) is not None
                and channel.healthy
                and now - channel.probed_at >= 20
            ]
        for channel in due:
            channel.probed_at = now
            self._run_probe(channel)

    def _spawn(self, channel: _Channel) -> str | None:
        self._stop_channel(channel)
        try:
            cmd = build_ssh_command(channel.host, channel.port)
        except ValueError as exc:
            return str(exc)
        try:
            channel.log_path.parent.mkdir(parents=True, exist_ok=True)
            channel.log_fp = open(channel.log_path, "ab", buffering=0)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=channel.log_fp,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            return f"无法启动 ssh：{exc}"
        channel.proc = proc
        log.info("relay ssh -D 127.0.0.1:%s %s", channel.port, channel.host)
        deadline = time.time() + 8
        while time.time() < deadline and not self._stop.is_set():
            if proc.poll() is not None:
                return self._tail(channel.log_path) or f"ssh 退出码 {proc.returncode}"
            if port_open(channel.port):
                return None
            time.sleep(0.2)
        if proc.poll() is not None:
            return self._tail(channel.log_path) or f"ssh 退出码 {proc.returncode}"
        return self._tail(channel.log_path) or "中转端口未就绪"

    def _channel_ok(self, channel: _Channel) -> bool:
        proc = channel.proc
        if proc is None or proc.poll() is not None:
            return False
        return port_open(channel.port)

    def _stop_channel(self, channel: _Channel) -> None:
        proc = channel.proc
        channel.proc = None
        fp = channel.log_fp
        channel.log_fp = None
        channel.healthy = False
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass

    def _stop_all(self) -> None:
        with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
            self._order = []
        for channel in channels:
            self._stop_channel(channel)

    def _run_probe(self, channel: _Channel) -> None:
        try:
            ok, ms, err = self._probe(channel.port)
        except Exception as exc:  # noqa: BLE001
            ok, ms, err = False, None, str(exc)
        channel.reachable = bool(ok)
        channel.reach_ms = ms
        channel.reach_error = None if ok else err

    def _log_for(self, port: int) -> Path:
        return self._log_path.with_name(f"relay-ssh-{int(port)}.log")

    def _status_locked(self) -> dict:
        servers = [self._server_locked(self._channels[host]) for host in self._order if host in self._channels]
        healthy_n = sum(1 for row in servers if row["healthy"])
        first = self.ssh_hosts[0] if self.ssh_hosts else ""
        running = any(row["running"] for row in servers)
        return {
            "mode": self.mode,
            "ssh_host": first,
            "ssh_hosts": list(self.ssh_hosts),
            "dial": self.dial,
            "local_port": self.local_port,
            "listen": servers[0]["listen"] if servers else None,
            "running": running,
            "healthy": healthy_n > 0,
            "reachable": servers[0]["reachable"] if servers else None,
            "reach_ms": servers[0]["reach_ms"] if servers else None,
            "error": next((row["error"] for row in servers if row["error"]), None),
            "note": self._note_locked(servers, healthy_n),
            "servers": servers,
        }

    def _server_locked(self, channel: _Channel) -> dict:
        running = channel.proc is not None and channel.proc.poll() is None
        return {
            "ssh_host": channel.host,
            "local_port": channel.port,
            "listen": f"127.0.0.1:{channel.port}",
            "running": running,
            "healthy": channel.healthy,
            "reachable": channel.reachable,
            "reach_ms": None if channel.reach_ms is None else round(channel.reach_ms, 1),
            "error": self._channel_error(channel),
            "note": self._channel_note(channel),
            "ips": list(channel.ips),
        }

    def _channel_error(self, channel: _Channel) -> str | None:
        if not channel.healthy and channel.last_error:
            return channel.last_error
        if channel.healthy and channel.reachable is False:
            return channel.reach_error
        return None

    def _channel_note(self, channel: _Channel) -> str:
        if not channel.healthy:
            return channel.last_error or "正在连接中转机"
        if channel.reachable is True:
            if channel.reach_ms is not None:
                return f"中转可用，探测 {channel.reach_ms:.0f}ms"
            return "中转可用"
        if channel.reachable is False:
            return channel.reach_error or "隧道已开，但没接到 Cursor"
        return "隧道已开，正在确认能不能接到 Cursor"

    def _note_locked(self, servers: list[dict], healthy_n: int) -> str:
        if self.mode == "off":
            return "直连，不启用中转"
        if not self.ssh_hosts:
            return "还没有填写中转机"
        total = len(servers) or len(self.ssh_hosts)
        if healthy_n <= 0:
            for row in servers:
                if row.get("error"):
                    return str(row["error"])
            return "正在连接中转机"
        if healthy_n == total:
            if total == 1:
                return str(servers[0]["note"])
            return f"{total} 台中转可用，按填写顺序备用"
        return f"{healthy_n}/{total} 台中转可用，没就绪的会跳过"

    def _notify(self) -> None:
        with self._lock:
            sig = (
                self.mode,
                tuple(self.ssh_hosts),
                tuple(
                    (
                        host,
                        self._channels[host].healthy,
                        self._channels[host].last_error,
                        self._channels[host].reachable,
                    )
                    for host in self._order
                    if host in self._channels
                ),
            )
            if sig == self._last_sig:
                return
            self._last_sig = sig
            info = self._status_locked()
        if self._on_change is not None:
            try:
                self._on_change(info)
            except Exception:  # noqa: BLE001
                log.debug("relay on_change failed", exc_info=True)

    def _tail(self, path: Path) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            text = line.strip()
            if text:
                return text[-240:]
        return ""
