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
    """via: direct | socks_first | direct_first."""

    via: str = "direct"
    socks_host: str = "127.0.0.1"
    socks_port: int = 0
    dial_by: str = "hostname"


def choose_dial_plan(
    *,
    mode: str,
    tunnel_up: bool,
    dial: str,
    local_port: int,
) -> DialPlan:
    """隧道没起来时一律直连。起来之后，always 先走中转，fallback 先直连。"""
    if mode != "always" and mode != "fallback":
        return DialPlan(via="direct")
    if not tunnel_up or local_port <= 0:
        return DialPlan(via="direct")
    via = "socks_first" if mode == "always" else "direct_first"
    return DialPlan(
        via=via,
        socks_port=int(local_port),
        dial_by=dial if dial in RELAY_DIALS else "hostname",
    )
