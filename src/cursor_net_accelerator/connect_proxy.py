from __future__ import annotations

import logging
import select
import socket
import threading
import time
from dataclasses import replace
from typing import Callable

from .pool import IpPool
from .relay import DialPlan
from .socks import socks5_connect

log = logging.getLogger(__name__)

ConnectHook = Callable[[str], None]
DialPlanGetter = Callable[[], DialPlan]


class ConnectProxy:
    """
    Minimal HTTP CONNECT proxy for whitelist hosts.
    On CONNECT host:443, race healthy IPs (Happy Eyeballs-ish) and tunnel bytes.
    TLS is end-to-end; we do not decrypt.
    """

    def __init__(
        self,
        *,
        pool: IpPool,
        hosts: tuple[str, ...],
        bind: str,
        port: int,
        he_parallel: int,
        he_timeout: float,
        on_connect: ConnectHook | None = None,
        get_dial_plan: DialPlanGetter | None = None,
    ) -> None:
        self.pool = pool
        self.hosts = {h.lower() for h in hosts}
        self.bind = bind
        self.port = port
        self.he_parallel = max(1, he_parallel)
        self.he_timeout = he_timeout
        self.on_connect = on_connect
        self.get_dial_plan = get_dial_plan
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._bind_and_serve, name="connect-proxy", daemon=True
        )
        self._thread.start()

    def _bind_and_serve(self) -> None:
        """绑定并在后台服务。

        无缝重启时旧进程还占着端口，这里重试最多 30 秒等它退出，
        避免「新进程因为代理端口冲突直接启动失败」。
        """
        deadline = time.time() + 30.0
        last_err: Exception | None = None
        while not self._stop.is_set() and time.time() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
            try:
                sock.bind((self.bind, self.port))
            except OSError as exc:
                last_err = exc
                sock.close()
                time.sleep(0.5)
                continue
            sock.listen(128)
            sock.settimeout(1.0)
            self._sock = sock
            log.info("CONNECT proxy on %s:%s", self.bind, self.port)
            self._accept_loop()
            return
        if not self._stop.is_set():
            log.warning(
                "CONNECT proxy 未能绑定 %s:%s（%s），本次不提供代理",
                self.bind,
                self.port,
                last_err,
            )

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                client, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                raise
            t = threading.Thread(
                target=self._handle_client,
                args=(client, addr),
                name="connect-client",
                daemon=True,
            )
            t.start()

    def _handle_client(self, client: socket.socket, addr: tuple) -> None:
        client.settimeout(10)
        try:
            req = _recv_headers(client)
            if not req:
                client.close()
                return
            first = req.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = first.split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                client.close()
                return
            target = parts[1]
            if ":" in target:
                host, port_s = target.rsplit(":", 1)
                port = int(port_s)
            else:
                host, port = target, 443
            host_l = host.lower()
            # 白名单才走选路/中转。Cursor 若把全部请求指到这个代理，
            # 其它域名必须原样直连，否则那些请求会被拒绝。
            if host_l not in self.hosts:
                upstream = _direct_connect(host, port, timeout=10)
                if upstream is None:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    client.close()
                    return
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _relay(client, upstream)
                return
            if port != 443:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                client.close()
                return

            if self.on_connect is not None:
                try:
                    self.on_connect(host_l)
                except Exception:  # noqa: BLE001
                    pass

            upstream = self._dial(host_l)
            if upstream is None:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                client.close()
                return

            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _relay(client, upstream)
        except Exception as exc:  # noqa: BLE001
            log.debug("client %s error: %s", addr, exc)
            try:
                client.close()
            except OSError:
                pass

    def _dial(self, hostname: str) -> socket.socket | None:
        plan = DialPlan()
        if self.get_dial_plan is not None:
            try:
                plan = self.get_dial_plan()
            except Exception:  # noqa: BLE001
                plan = DialPlan()
        if plan.via == "socks_first":
            sock = self._dial_socks(hostname, plan)
            if sock is not None:
                return sock
            log.warning("SOCKS %s 失败，改直连", hostname)
            return self._dial_he(hostname)
        if plan.via == "direct_first":
            sock = self._dial_he(hostname)
            if sock is not None:
                return sock
            return self._dial_socks(hostname, plan)
        return self._dial_he(hostname)

    def _dial_socks(self, hostname: str, plan: DialPlan) -> socket.socket | None:
        ports = plan.ports()
        if not ports:
            return None
        timeout = max(self.he_timeout, 8.0)
        for port in ports:
            attempt = replace(plan, socks_port=port)
            try:
                if attempt.dial_by == "ip":
                    sock = self._dial_socks_ips(hostname, attempt, timeout)
                else:
                    sock = socks5_connect(
                        attempt.socks_host,
                        attempt.socks_port,
                        hostname,
                        443,
                        timeout=timeout,
                    )
                    log.info(
                        "SOCKS %s via %s:%s (hostname)",
                        hostname,
                        attempt.socks_host,
                        attempt.socks_port,
                    )
            except OSError as exc:
                log.warning("SOCKS %s via :%s 失败: %s", hostname, port, exc)
                continue
            if sock is not None:
                return sock
            log.warning("SOCKS %s via :%s 失败，试下一条", hostname, port)
        return None

    def _dial_socks_ips(
        self,
        hostname: str,
        plan: DialPlan,
        timeout: float,
    ) -> socket.socket | None:
        ips = self.pool.healthy_ips(hostname)
        if not ips:
            snap = self.pool.snapshot().get(hostname) or {}
            ips = list(snap.get("resolved") or [])
        if not ips:
            return socks5_connect(
                plan.socks_host, plan.socks_port, hostname, 443, timeout=timeout
            )
        candidates = ips[: self.he_parallel]
        winner: socket.socket | None = None
        winner_ip: str | None = None
        lock = threading.Lock()
        done = threading.Event()

        def try_one(ip: str) -> None:
            nonlocal winner, winner_ip
            if done.is_set():
                return
            try:
                s = socks5_connect(
                    plan.socks_host, plan.socks_port, ip, 443, timeout=timeout
                )
            except OSError:
                return
            with lock:
                if winner is None and not done.is_set():
                    winner = s
                    winner_ip = ip
                    done.set()
                else:
                    try:
                        s.close()
                    except OSError:
                        pass

        threads = [
            threading.Thread(target=try_one, args=(ip,), daemon=True) for ip in candidates
        ]
        for t in threads:
            t.start()
        done.wait(timeout=timeout + 0.5)
        for t in threads:
            t.join(timeout=0.1)
        if winner is not None:
            log.info(
                "SOCKS %s → %s via %s:%s",
                hostname,
                winner_ip,
                plan.socks_host,
                plan.socks_port,
            )
        return winner

    def _dial_he(self, hostname: str) -> socket.socket | None:
        ips = self.pool.healthy_ips(hostname)
        if not ips:
            snap = self.pool.snapshot().get(hostname) or {}
            ips = list(snap.get("resolved") or [])
        if not ips:
            return None

        candidates = ips[: self.he_parallel]
        winner: socket.socket | None = None
        winner_ip: str | None = None
        lock = threading.Lock()
        done = threading.Event()

        def try_one(ip: str) -> None:
            nonlocal winner, winner_ip
            if done.is_set():
                return
            try:
                s = socket.create_connection((ip, 443), timeout=self.he_timeout)
            except OSError:
                return
            with lock:
                if winner is None and not done.is_set():
                    winner = s
                    winner_ip = ip
                    done.set()
                else:
                    try:
                        s.close()
                    except OSError:
                        pass

        threads = [threading.Thread(target=try_one, args=(ip,), daemon=True) for ip in candidates]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        # staggered start would be more HE-like; v1: near-parallel is fine
        done.wait(timeout=self.he_timeout + 0.5)
        for t in threads:
            t.join(timeout=0.1)

        if winner is not None:
            log.info(
                "HE %s → %s (%.0fms, tried %s)",
                hostname,
                winner_ip,
                (time.perf_counter() - t0) * 1000,
                candidates,
            )
        else:
            log.warning("HE %s failed candidates=%s", hostname, candidates)
        return winner


def _direct_connect(host: str, port: int, timeout: float) -> socket.socket | None:
    try:
        return socket.create_connection((host, int(port)), timeout=timeout)
    except OSError as exc:
        log.debug("direct %s:%s failed: %s", host, port, exc)
        return None


def _recv_headers(sock: socket.socket, limit: int = 65536) -> bytes:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            break
    return buf


def _relay(a: socket.socket, b: socket.socket) -> None:
    a.setblocking(False)
    b.setblocking(False)
    sockets = [a, b]
    try:
        while True:
            r, _, x = select.select(sockets, [], sockets, 60)
            if x:
                break
            if not r:
                break
            for s in r:
                other = b if s is a else a
                try:
                    data = s.recv(65536)
                except OSError:
                    data = b""
                if not data:
                    return
                try:
                    other.sendall(data)
                except OSError:
                    return
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


def generate_pac(hosts: tuple[str, ...], proxy_host: str, proxy_port: int) -> str:
    conditions = " || ".join(f'host == "{h}"' for h in hosts)
    return f"""// Generated by cursor-net-accelerator — whitelist only
function FindProxyForURL(url, host) {{
  host = host.toLowerCase();
  if ({conditions}) {{
    return "PROXY {proxy_host}:{proxy_port}";
  }}
  return "DIRECT";
}}
"""
