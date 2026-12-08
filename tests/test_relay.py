"""中转出口：拨号顺序、SOCKS5、ssh 命令。"""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import unittest

from unittest.mock import patch

from cursor_net_accelerator.connect_proxy import ConnectProxy
from cursor_net_accelerator.pool import IpPool
from cursor_net_accelerator.relay import (
    DialPlan,
    choose_dial_plan,
    normalize_ssh_host,
    normalize_ssh_hosts,
)
from cursor_net_accelerator.socks import _recv_exact, socks5_connect
from cursor_net_accelerator.ssh_tunnel import build_ssh_command


class DialPlanTests(unittest.TestCase):
    def test_off_or_down_is_direct(self) -> None:
        direct = choose_dial_plan(mode="off", tunnel_up=True, dial="hostname", local_port=18766)
        self.assertEqual(direct.via, "direct")
        down = choose_dial_plan(mode="always", tunnel_up=False, dial="hostname", local_port=18766)
        self.assertEqual(down.via, "direct")

    def test_always_and_fallback(self) -> None:
        always = choose_dial_plan(
            mode="always", tunnel_up=True, dial="hostname", local_port=18766
        )
        self.assertEqual(always.via, "socks_first")
        self.assertEqual(always.dial_by, "hostname")
        fallback = choose_dial_plan(
            mode="fallback", tunnel_up=True, dial="ip", local_port=18766
        )
        self.assertEqual(fallback.via, "direct_first")
        self.assertEqual(fallback.dial_by, "ip")
        self.assertEqual(always.ports(), (18766,))

    def test_backup_order(self) -> None:
        plan = choose_dial_plan(mode="always", dial="hostname", up_ports=[18766, 18767])
        self.assertEqual(plan.via, "socks_first")
        self.assertEqual(plan.ports(), (18766, 18767))
        empty = choose_dial_plan(mode="always", dial="hostname", up_ports=[])
        self.assertEqual(empty.via, "direct")

    def test_host_name(self) -> None:
        self.assertEqual(normalize_ssh_host("relay"), "relay")
        self.assertEqual(normalize_ssh_host("  "), "")
        with self.assertRaises(ValueError):
            normalize_ssh_host("relay;rm")
        self.assertEqual(normalize_ssh_hosts("relay\nbackup, relay"), ["relay", "backup"])
        with self.assertRaises(ValueError):
            normalize_ssh_hosts("ok\nbad host")


class SocksFailoverTests(unittest.TestCase):
    def test_tries_next_port(self) -> None:
        proxy = ConnectProxy(
            pool=IpPool(quarantine_seconds=1, pool_ttl_seconds=1),
            hosts=("api2.cursor.sh",),
            bind="127.0.0.1",
            port=0,
            he_parallel=1,
            he_timeout=0.2,
        )
        seen: list[int] = []

        def fake(host, port, dest, dport, timeout=None):
            seen.append(port)
            if port == 18766:
                raise OSError("down")
            return socket.socket()

        plan = DialPlan(
            via="socks_first",
            socks_port=18766,
            socks_ports=(18766, 18767),
            dial_by="hostname",
        )
        with patch("cursor_net_accelerator.connect_proxy.socks5_connect", fake):
            sock = proxy._dial_socks("api2.cursor.sh", plan)
        self.assertEqual(seen, [18766, 18767])
        assert sock is not None
        sock.close()


class SshCommandTests(unittest.TestCase):
    def test_argv_not_shell(self) -> None:
        cmd = build_ssh_command("relay", 18766)
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[0], "ssh")
        self.assertEqual(cmd[-1], "relay")
        self.assertIn("127.0.0.1:18766", cmd)
        self.assertIn("BatchMode=yes", cmd)
        with self.assertRaises(ValueError):
            build_ssh_command("bad host", 18766)


class _Proxy(ConnectProxy):
    def __init__(self) -> None:
        super().__init__(
            pool=IpPool(quarantine_seconds=1, pool_ttl_seconds=1),
            hosts=("api2.cursor.sh",),
            bind="127.0.0.1",
            port=0,
            he_parallel=1,
            he_timeout=0.2,
        )
        self.order: list[str] = []

    def _dial_he(self, hostname: str):  # type: ignore[override]
        self.order.append("he")
        return self._he

    def _dial_socks(self, hostname: str, plan):  # type: ignore[override]
        self.order.append("socks")
        return self._socks


class DialOrderTests(unittest.TestCase):
    def _proxy(self, via: str, he, socks) -> _Proxy:
        from cursor_net_accelerator.relay import DialPlan

        proxy = _Proxy()
        proxy._he = he
        proxy._socks = socks
        proxy.get_dial_plan = lambda: DialPlan(via=via, socks_port=18766, dial_by="hostname")
        return proxy

    def test_always_uses_socks_then_direct(self) -> None:
        proxy = self._proxy("socks_first", he=None, socks=None)
        self.assertIsNone(proxy._dial("api2.cursor.sh"))
        self.assertEqual(proxy.order, ["socks", "he"])

    def test_always_stops_when_socks_works(self) -> None:
        proxy = self._proxy("socks_first", he="direct", socks="tunnel")
        self.assertEqual(proxy._dial("api2.cursor.sh"), "tunnel")
        self.assertEqual(proxy.order, ["socks"])

    def test_fallback_uses_direct_first(self) -> None:
        proxy = self._proxy("direct_first", he=None, socks="tunnel")
        self.assertEqual(proxy._dial("api2.cursor.sh"), "tunnel")
        self.assertEqual(proxy.order, ["he", "socks"])


def _read(sock: socket.socket, n: int) -> bytes:
    return _recv_exact(sock, n)


class _FakeSocks(threading.Thread):
    def __init__(self, reply: int = 0) -> None:
        super().__init__(daemon=True)
        self.reply = reply
        self.got: dict = {}
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(1)
        self._sock.settimeout(3)
        self.start()

    def run(self) -> None:
        conn, _ = self._sock.accept()
        conn.settimeout(3)
        try:
            head = _read(conn, 2)
            _read(conn, head[1])
            conn.sendall(b"\x05\x00")
            req = _read(conn, 4)
            atyp = req[3]
            if atyp == 3:
                ln = _read(conn, 1)[0]
                domain = _read(conn, ln)
                port = int.from_bytes(_read(conn, 2), "big")
                self.got = {"domain": domain.decode(), "port": port}
            elif atyp == 1:
                ip = socket.inet_ntoa(_read(conn, 4))
                port = int.from_bytes(_read(conn, 2), "big")
                self.got = {"ip": ip, "port": port}
            conn.sendall(bytes((5, self.reply, 0, 1, 0, 0, 0, 0, 0, 0)))
            if self.reply == 0:
                data = conn.recv(1)
                conn.sendall(data)
        finally:
            conn.close()
            self._sock.close()


class SocksTests(unittest.TestCase):
    def test_dial_hostname(self) -> None:
        fake = _FakeSocks()
        sock = socks5_connect("127.0.0.1", fake.port, "api2.cursor.sh", 443, timeout=2)
        try:
            self.assertEqual(fake.got["domain"], "api2.cursor.sh")
            self.assertEqual(fake.got["port"], 443)
            sock.sendall(b"Z")
            self.assertEqual(sock.recv(1), b"Z")
        finally:
            sock.close()
            fake.join(timeout=2)

    def test_dial_ipv4(self) -> None:
        fake = _FakeSocks()
        sock = socks5_connect("127.0.0.1", fake.port, "104.18.19.125", 443, timeout=2)
        try:
            self.assertEqual(fake.got["ip"], "104.18.19.125")
        finally:
            sock.close()
            fake.join(timeout=2)

    def test_rejected(self) -> None:
        fake = _FakeSocks(reply=5)
        with self.assertRaises(OSError):
            socks5_connect("127.0.0.1", fake.port, "api2.cursor.sh", 443, timeout=2)
        fake.join(timeout=2)


class ConfigRoundtripTests(unittest.TestCase):
    def test_save_and_load(self) -> None:
        from cursor_net_accelerator import user_config

        old = os.environ.get("CURSOR_NET_ACCEL_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["CURSOR_NET_ACCEL_STATE_DIR"] = tmp
                user_config.update(
                    relay_mode="fallback",
                    relay_ssh_host="relay",
                    relay_dial="ip",
                )
                got = user_config.load()
                self.assertEqual(got["relay_mode"], "fallback")
                self.assertEqual(got["relay_ssh_host"], "relay")
                self.assertEqual(got["relay_ssh_hosts"], "relay")
                self.assertEqual(got["relay_dial"], "ip")
                user_config.update(relay_ssh_hosts="relay\nbackup, relay")
                listed = user_config.load()
                self.assertEqual(listed["relay_ssh_hosts"], "relay,backup")
                self.assertEqual(listed["relay_ssh_host"], "relay")
                user_config.update(relay_ssh_host="bad host")
                self.assertEqual(user_config.load()["relay_ssh_host"], "")
                self.assertEqual(user_config.load()["relay_ssh_hosts"], "")
        finally:
            if old is None:
                os.environ.pop("CURSOR_NET_ACCEL_STATE_DIR", None)
            else:
                os.environ["CURSOR_NET_ACCEL_STATE_DIR"] = old


if __name__ == "__main__":
    unittest.main()
