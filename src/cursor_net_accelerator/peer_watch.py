from __future__ import annotations

import logging
import re
import subprocess
from typing import Callable

from .observe import EventStore

log = logging.getLogger(__name__)

# lsof NAME 段；NODE 列常为空，不能写死列数
_LSOF_TCP_RE = re.compile(
    r"TCP\s+\S+->(?P<ip>[0-9a-fA-F.:]+):(?P<port>\d+)\s+\((?P<state>[^)]+)\)"
)


def sample_cursor_peers() -> list[dict[str, str]]:
    """Return established TCP peers of Cursor-related processes (best-effort)."""
    try:
        # macOS lsof 在进程名/路径含非 UTF-8 时，text=True 会直接炸；用 bytes 再宽松解码
        raw = subprocess.check_output(
            ["lsof", "-nP", "-iTCP:443", "-sTCP:ESTABLISHED"],
            stderr=subprocess.DEVNULL,
        )
        out = raw.decode("utf-8", errors="replace")
    except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
        log.debug("lsof failed: %s", exc)
        return []

    peers: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for line in out.splitlines()[1:]:
        if not re.search(r"(?i)cursor", line):
            continue
        m = _LSOF_TCP_RE.search(line)
        if not m or m.group("state") != "ESTABLISHED":
            continue
        ip = m.group("ip")
        # 只要公网/池内对照用的对端；本机代理回路不算「用上 API」
        if ip.startswith("127.") or ip == "::1":
            continue
        parts = line.split()
        proc = parts[0] if parts else "Cursor"
        key = (proc, ip)
        if key in seen:
            continue
        seen.add(key)
        peers.append({"process": proc, "ip": ip, "raw": line.strip()})
    return peers


class PeerWatcher:
    """Periodically sample Cursor→:443 peers and record by IP."""

    def __init__(
        self,
        store: EventStore,
        *,
        interval: float,
        known_ips: Callable[[], set[str]],
        ip_to_host: Callable[[str], str | None],
        stop_event,
        on_cursor_peer: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.interval = interval
        self.known_ips = known_ips
        self.ip_to_host = ip_to_host
        self._stop = stop_event
        self._on_cursor_peer = on_cursor_peer
        self._last_keys: set[tuple[str, str]] = set()

    def run_once(self) -> None:
        peers = sample_cursor_peers()
        known = self.known_ips()
        current: set[tuple[str, str]] = set()
        saw_cursor = False
        for p in peers:
            ip = p["ip"]
            key = (p["process"], ip)
            current.add(key)
            saw_cursor = True
            # 可用性绿点：只要 Cursor 有 :443 已连接就够（不必在加速池内）
            if key not in self._last_keys and self._on_cursor_peer is not None:
                try:
                    self._on_cursor_peer()
                except Exception:  # noqa: BLE001
                    pass
            # 按 IP 汇总仍只记池内地址，避免分析/更新等杂连接刷屏
            if known and ip not in known:
                continue
            if key in self._last_keys:
                continue
            self.store.record_peer(
                ip=ip,
                hostname_guess=self.ip_to_host(ip),
                process=p["process"],
                raw=p["raw"],
            )
        # 连接已在上一轮记过 key 时，周期性仍补一记绿（证明还在用）
        if saw_cursor and self._on_cursor_peer is not None:
            try:
                self._on_cursor_peer()
            except Exception:  # noqa: BLE001
                pass
        self._last_keys = current

    def loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                log.debug("peer watch error: %s", exc)
