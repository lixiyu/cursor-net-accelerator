"""Load / save user config under Application Support."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .paths import config_path, state_dir
from .relay import (
    normalize_dial,
    normalize_local_port,
    normalize_mode,
    normalize_ssh_hosts,
)

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "gate_test_enabled": False,
    "transport": "dns",  # dns | proxy
    # 以下三项为旧两档兼容字段；实际节奏见 probe_schedule.TIERS
    "probe_busy_interval_seconds": 30.0,
    "probe_idle_interval_seconds": 900.0,
    "probe_idle_after_seconds": 900.0,
    "probe_min_gap_seconds": 3.0,
    # off=直连；always=先走中转；fallback=直连失败再走中转
    "relay_mode": "off",
    "relay_ssh_host": "",
    "relay_ssh_hosts": "",
    "relay_local_port": 18766,
    "relay_dial": "hostname",
}


def ensure_defaults() -> Path:
    """Create config.toml with defaults if missing. Returns path."""
    path = config_path()
    if path.is_file():
        return path
    state_dir().mkdir(parents=True, exist_ok=True)
    save(DEFAULTS)
    log.info("wrote default config %s", path)
    return path


def load() -> dict[str, Any]:
    """Return merged defaults + file values (file wins for known keys)."""
    ensure_defaults()
    path = config_path()
    raw = _read_toml(path)
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in raw:
            out[key] = raw[key]
    # normalize
    transport = str(out.get("transport") or "dns").strip().lower()
    out["transport"] = transport if transport in ("dns", "proxy") else "dns"
    out["gate_test_enabled"] = bool(out.get("gate_test_enabled"))
    for k in (
        "probe_busy_interval_seconds",
        "probe_idle_interval_seconds",
        "probe_idle_after_seconds",
        "probe_min_gap_seconds",
    ):
        try:
            out[k] = float(out[k])
        except (TypeError, ValueError):
            out[k] = DEFAULTS[k]
    try:
        out["relay_mode"] = normalize_mode(str(out.get("relay_mode") or "off"))
    except ValueError:
        out["relay_mode"] = "off"
    try:
        out["relay_dial"] = normalize_dial(str(out.get("relay_dial") or "hostname"))
    except ValueError:
        out["relay_dial"] = "hostname"
    try:
        hosts = normalize_ssh_hosts(out.get("relay_ssh_hosts") or "")
    except ValueError:
        hosts = []
    if not hosts:
        try:
            hosts = normalize_ssh_hosts(out.get("relay_ssh_host") or "")
        except ValueError:
            hosts = []
    out["relay_ssh_hosts"] = ",".join(hosts)
    out["relay_ssh_host"] = hosts[0] if hosts else ""
    out["relay_local_port"] = normalize_local_port(out.get("relay_local_port"), 18766)
    if out["relay_mode"] != "off" and not hosts:
        out["relay_mode"] = "off"
    return out


def update(**kwargs: Any) -> dict[str, Any]:
    """Merge kwargs into config file and return full config."""
    cur = load()
    if "relay_ssh_host" in kwargs and "relay_ssh_hosts" not in kwargs:
        kwargs = dict(kwargs)
        kwargs["relay_ssh_hosts"] = kwargs["relay_ssh_host"]
    if "relay_ssh_hosts" in kwargs:
        kwargs = dict(kwargs)
        try:
            hosts = normalize_ssh_hosts(kwargs["relay_ssh_hosts"])
        except ValueError:
            hosts = []
        kwargs["relay_ssh_hosts"] = ",".join(hosts)
        kwargs["relay_ssh_host"] = hosts[0] if hosts else ""
    for k, v in kwargs.items():
        if k in DEFAULTS:
            cur[k] = v
    # re-normalize via load path
    save(cur)
    return load()


def save(data: dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULTS)
    merged.update({k: data[k] for k in DEFAULTS if k in data})
    text = _to_toml(merged)
    path.write_text(text, encoding="utf-8")


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError:  # pragma: no cover
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        log.warning("config read failed %s: %s", path, exc)
        return {}


def _to_toml(data: dict[str, Any]) -> str:
    lines = [
        "# cursor-net-accelerator 用户配置",
        "# 路径: ~/Library/Application Support/cursor-net-accelerator/config.toml",
        "",
        f"gate_test_enabled = {_toml_bool(bool(data.get('gate_test_enabled')))}",
        f'transport = "{_esc(str(data.get("transport") or "dns"))}"',
        "",
        f"probe_busy_interval_seconds = {float(data['probe_busy_interval_seconds'])}",
        f"probe_idle_interval_seconds = {float(data['probe_idle_interval_seconds'])}",
        f"probe_idle_after_seconds = {float(data['probe_idle_after_seconds'])}",
        f"probe_min_gap_seconds = {float(data['probe_min_gap_seconds'])}",
        "",
        f'relay_mode = "{_esc(str(data.get("relay_mode") or "off"))}"',
        f'relay_ssh_host = "{_esc(str(data.get("relay_ssh_host") or ""))}"',
        f'relay_ssh_hosts = "{_esc(str(data.get("relay_ssh_hosts") or ""))}"',
        f"relay_local_port = {int(data.get('relay_local_port') or 18766)}",
        f'relay_dial = "{_esc(str(data.get("relay_dial") or "hostname"))}"',
        "",
    ]
    return "\n".join(lines)


def _toml_bool(v: bool) -> str:
    return "true" if v else "false"


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')
