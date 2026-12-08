"""出口策略：直连，或经本机 SSH 动态转发走到中转机。"""

from __future__ import annotations

import re
from dataclasses import dataclass

RELAY_MODES = ("off", "always", "fallback")
RELAY_DIALS = ("hostname", "ip")

# SSH 配置里的 Host 别名，或一个主机名。只允许这一类字符，避免被拼进命令。
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def normalize_mode(raw: str) -> str:
    mode = (raw or "").strip().lower()
    if mode not in RELAY_MODES:
        raise ValueError("出口只能是 off、always、fallback")
    return mode


def normalize_dial(raw: str) -> str:
    dial = (raw or "").strip().lower()
    if dial not in RELAY_DIALS:
        raise ValueError("拨号只能是 hostname 或 ip")
    return dial


def normalize_ssh_host(raw: str | None) -> str:
    host = (raw or "").strip()
    if not host:
        return ""
    if not _SSH_HOST_RE.match(host):
        raise ValueError("中转机名称只能是字母、数字、点、下划线和连字符")
    return host


_HOST_SPLIT = re.compile(r"[,;\n\r]+")
MAX_RELAYS = 8


def normalize_ssh_hosts(raw: object) -> list[str]:
    """按换行、逗号或空白拆开，去重并保持顺序。空串得到空列表。"""
    if raw is None:
        return []
    parts: list[str] = []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    for item in items:
        parts.extend(_HOST_SPLIT.split(str(item).strip()))
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part:
            continue
        host = normalize_ssh_host(part)
        if not host:
            continue
        key = host.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(host)
        if len(out) > MAX_RELAYS:
            raise ValueError(f"中转机最多 {MAX_RELAYS} 台")
    return out


def assign_relay_ports(hosts: list[str], base: int) -> list[tuple[str, int]]:
    """按填写顺序占用 base、base+1…。前面的优先。"""
    if not hosts:
        return []
    start = int(base)
    if not 1 <= start <= 65535:
        raise ValueError("中转本地端口无效")
    if start + len(hosts) - 1 > 65535:
        raise ValueError("中转本地端口不够排开这些机器")
    return [(host, start + index) for index, host in enumerate(hosts)]


def normalize_local_port(raw: object, default: int = 18766) -> int:
    try:
        port = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if not 1 <= port <= 65535:
        return default
    return port


@dataclass(frozen=True)
class DialPlan:
    """via: direct | socks_first | direct_first。socks_ports 按备用顺序。"""

    via: str = "direct"
    socks_host: str = "127.0.0.1"
    socks_port: int = 0
    socks_ports: tuple[int, ...] = ()
    dial_by: str = "hostname"

    def ports(self) -> tuple[int, ...]:
        ports = tuple(int(port) for port in self.socks_ports if int(port) > 0)
        if ports:
            return ports
        if self.socks_port > 0:
            return (int(self.socks_port),)
        return ()


def choose_dial_plan(
    *,
    mode: str,
    tunnel_up: bool = False,
    dial: str = "hostname",
    local_port: int = 0,
    up_ports: list[int] | tuple[int, ...] | None = None,
) -> DialPlan:
    """没有可用隧道时一律直连。always 按顺序走中转，fallback 先直连再按顺序试中转。"""
    if up_ports is None:
        ports = (int(local_port),) if tunnel_up and int(local_port) > 0 else ()
    else:
        ports = tuple(int(port) for port in up_ports if int(port) > 0)
    if mode != "always" and mode != "fallback":
        return DialPlan(via="direct")
    if not ports:
        return DialPlan(via="direct")
    via = "socks_first" if mode == "always" else "direct_first"
    return DialPlan(
        via=via,
        socks_port=ports[0],
        socks_ports=ports,
        dial_by=dial if dial in RELAY_DIALS else "hostname",
    )
