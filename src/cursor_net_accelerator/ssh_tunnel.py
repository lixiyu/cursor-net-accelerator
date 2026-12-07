"""本机 ssh -D：由 SSH 配置连到中转机，在本地开一个 SOCKS5。"""

from __future__ import annotations

import logging
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .relay import normalize_ssh_host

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


class RelaySupervisor:
    """按配置拉起或停掉 ssh -D，并隔一会儿测一次隧道能不能接到 Cursor。"""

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
        self.ssh_host = ""
        self.local_port = 18766
        self.dial = "hostname"
        self.last_error: str | None = None
        self.reachable: bool | None = None
        self.reach_ms: float | None = None
        self.reach_error: str | None = None
        self._healthy = False
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_fp = None
        self._thread: threading.Thread | None = None
        self._last_sig: tuple | None = None

    def configure(
        self,
        *,
        mode: str,
        ssh_host: str,
        local_port: int,
        dial: str,
    ) -> None:
        with self._lock:
            changed = (
                mode != self.mode
                or ssh_host != self.ssh_host
                or int(local_port) != self.local_port
                or dial != self.dial
            )
            self.mode = mode
            self.ssh_host = ssh_host
            self.local_port = int(local_port)
            self.dial = dial
            if changed:
                self.reachable = None
                self.reach_ms = None
                self.reach_error = None
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self.loop, name="relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._wake.set()
        self._stop_proc()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def tunnel_up(self) -> bool:
        with self._lock:
            return self._healthy

    def status(self) -> dict:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            should = self.mode in ("always", "fallback") and bool(self.ssh_host)
            return {
                "mode": self.mode,
                "ssh_host": self.ssh_host,
                "dial": self.dial,
                "local_port": self.local_port,
                "listen": f"127.0.0.1:{self.local_port}" if should else None,
                "running": running,
                "healthy": self._healthy,
                "reachable": self.reachable,
                "reach_ms": None if self.reach_ms is None else round(self.reach_ms, 1),
                "error": self._error_text_locked(),
                "note": self._note_locked(),
            }

    def loop(self) -> None:
        backoff = 1.0
        probed_at = 0.0
        while not self._stop.is_set():
            self._wake.clear()
            with self._lock:
                should = self.mode in ("always", "fallback") and bool(self.ssh_host)
                host = self.ssh_host
                port = self.local_port
            if not should:
                self._stop_proc()
                self._set_healthy(False)
                self._wait(0.4)
                continue
            if not self._proc_ok(port):
                self._set_healthy(False)
                err = self._spawn(host, port)
                if not self._proc_ok(port):
                    with self._lock:
                        self.last_error = err or self._tail_log() or "中转端口未就绪"
                    self._notify()
                    if self._wait(backoff):
                        break
                    backoff = min(30.0, backoff * 2)
                    continue
            backoff = 1.0
            with self._lock:
                self.last_error = None
            self._set_healthy(True)
            now = time.monotonic()
            if now - probed_at >= 20:
                probed_at = now
                self._run_probe(port)
            self._wait(2.0)
        self._stop_proc()

    def _wait(self, seconds: float) -> bool:
        if self._stop.is_set():
            return True
        self._wake.wait(seconds)
        return self._stop.is_set()

    def _spawn(self, host: str, port: int) -> str | None:
        self._stop_proc()
        try:
            cmd = build_ssh_command(host, port)
        except ValueError as exc:
            return str(exc)
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_fp = open(self._log_path, "ab", buffering=0)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=self._log_fp,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            return f"无法启动 ssh：{exc}"
        with self._lock:
            self._proc = proc
        log.info("relay ssh -D 127.0.0.1:%s %s", port, host)
        deadline = time.time() + 8
        while time.time() < deadline and not self._stop.is_set():
            if proc.poll() is not None:
                return self._tail_log() or f"ssh 退出码 {proc.returncode}"
            if port_open(port):
                return None
            time.sleep(0.2)
        if proc.poll() is not None:
            return self._tail_log() or f"ssh 退出码 {proc.returncode}"
        return self._tail_log() or "中转端口未就绪"

    def _proc_ok(self, port: int) -> bool:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        return port_open(port)

    def _stop_proc(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            fp = self._log_fp
            self._log_fp = None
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

    def _run_probe(self, port: int) -> None:
        try:
            ok, ms, err = self._probe(port)
        except Exception as exc:  # noqa: BLE001
            ok, ms, err = False, None, str(exc)
        with self._lock:
            self.reachable = bool(ok)
            self.reach_ms = ms
            self.reach_error = None if ok else err
        self._notify()

    def _set_healthy(self, healthy: bool) -> None:
        with self._lock:
            self._healthy = healthy
            if not healthy:
                self.reachable = None
                self.reach_ms = None
        self._notify()

    def _notify(self) -> None:
        with self._lock:
            sig = (self.mode, self.ssh_host, self._healthy, self.last_error, self.reachable)
            if sig == self._last_sig:
                return
            self._last_sig = sig
            info = self.status()
        if self._on_change is not None:
            try:
                self._on_change(info)
            except Exception:  # noqa: BLE001
                log.debug("relay on_change failed", exc_info=True)

    def _error_text_locked(self) -> str | None:
        if self.mode == "off":
            return None
        if self.last_error and not self._healthy:
            return self.last_error
        if self._healthy and self.reachable is False:
            return self.reach_error
        return None

    def _note_locked(self) -> str:
        if self.mode == "off":
            return "直连，不启用中转"
        if not self.ssh_host:
            return "还没有填写中转机"
        if not self._healthy:
            return self.last_error or "正在连接中转机"
        if self.reachable is True:
            if self.reach_ms is not None:
                return f"中转可用，探测 {self.reach_ms:.0f}ms"
            return "中转可用"
        if self.reachable is False:
            return self.reach_error or "隧道已开，但没接到 Cursor"
        return "隧道已开，正在确认能不能接到 Cursor"

    def _tail_log(self) -> str:
        try:
            lines = self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            text = line.strip()
            if text:
                return text[-240:]
        return ""
