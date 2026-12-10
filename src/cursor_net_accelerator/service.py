from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Any

from .config import Settings
from .connect_proxy import ConnectProxy
from .cursor_avail import CursorAvailHistory
from .cursor_fail import CursorFailWatcher
from .dns_server import DnsService
from .health import HealthHistory, longest_ok_segment_seconds, ok_segment_seconds
from .observe import EventStore
from .paths import config_path, data_dir
from .relay import choose_dial_plan, normalize_dial, normalize_mode, normalize_ssh_hosts
from .relay_health import RelayHealthHistory
from .ssh_tunnel import RelaySupervisor
from .peer_watch import PeerWatcher
from .pool import IpPool
from .probe import probe_host, probe_ip_via_socks, probe_via_socks
from .probe_schedule import interval_for_age, tiers_public
from .resolver_macos import activate as resolver_activate
from .resolver_macos import neutralize as resolver_neutralize
from .resolver_macos import status as resolver_status

log = logging.getLogger(__name__)

# good=加速剔坏IP; off=原样返回; bad=拉闸（默认配置关闭）
ROUTING_MODES = ("good", "off", "bad")


class AcceleratorService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = EventStore()
        self.health = HealthHistory(
            retention_hours=settings.health_retention_hours,
            hold_seconds=settings.health_hold_seconds,
        )
        self.cursor_avail = CursorAvailHistory(
            retention_hours=max(24.0, float(settings.health_retention_hours)),
            hold_seconds=settings.health_hold_seconds,
        )
        self.relay_health = RelayHealthHistory(
            retention_hours=settings.health_retention_hours,
            hold_seconds=settings.health_hold_seconds,
        )
        self._mode_lock = threading.Lock()
        self._routing_mode = "good"
        self._activity_lock = threading.Lock()
        self._last_activity_at = time.monotonic()
        self._last_probe_at = 0.0
        self._activity_event = threading.Event()
        self._probe_lock = threading.Lock()
        self.pool = IpPool(
            quarantine_seconds=settings.quarantine_seconds,
            pool_ttl_seconds=settings.pool_ttl_seconds,
            candidate_stale_seconds=settings.candidate_stale_hours * 3600.0,
        )
        self.dns = DnsService(
            pool=self.pool,
            hosts=settings.hosts,
            upstream_dns=settings.upstream_dns,
            bind=settings.dns_bind,
            port=settings.dns_port,
            get_mode=self.get_routing_mode,
            on_answer=self._on_dns_answer,
            resolver_domain=settings.resolver_domain,
        )
        self._stop = threading.Event()
        self.relay = RelaySupervisor(
            stop_event=self._stop,
            log_path=data_dir() / "relay-ssh.log",
            probe=self._probe_relay,
            on_change=self._on_relay_change,
        )
        self._relay_ip_lock = threading.Lock()
        self.relay.configure(
            mode=settings.relay_mode,
            ssh_hosts=list(settings.relay_ssh_hosts),
            local_port=settings.relay_local_port,
            dial=settings.relay_dial,
        )
        self.proxy: ConnectProxy | None = None
        if settings.proxy_enabled:
            self.proxy = ConnectProxy(
                pool=self.pool,
                hosts=settings.hosts,
                bind=settings.proxy_bind,
                port=settings.proxy_port,
                he_parallel=settings.he_parallel,
                he_timeout=settings.he_timeout,
                on_connect=lambda _host: self.note_activity("proxy"),
                get_dial_plan=self._dial_plan,
            )
        self._probe_thread: threading.Thread | None = None
        self._peer_thread: threading.Thread | None = None
        self._fail_thread: threading.Thread | None = None
        self._web_server = None
        self.fail_watcher = CursorFailWatcher(
            self.store,
            interval=settings.fail_interval,
            stop_event=self._stop,
            # 与健康条保留窗口至少对齐，且不少于 24h，避免隔夜失败「突然没了」
            hours=max(24.0, float(settings.health_retention_hours)),
            on_scan=lambda result: self.cursor_avail.sync_failures(
                result.get("events") or []
            ),
        )
        self.peer_watcher = PeerWatcher(
            self.store,
            interval=settings.peer_interval,
            known_ips=self._known_ips,
            ip_to_host=self._ip_to_host,
            stop_event=self._stop,
            on_cursor_peer=self._on_cursor_peer_ok,
        )

    def _dial_plan(self):
        return choose_dial_plan(
            mode=self.settings.relay_mode,
            dial=self.settings.relay_dial,
            up_ports=self.relay.up_ports(),
        )

    def _probe_relay(self, local_port: int):
        host = self.settings.hosts[0] if self.settings.hosts else ""
        if not host:
            return False, None, "没有白名单域名"
        return probe_via_socks(local_port, host)

    def _on_relay_change(self, info: dict) -> None:
        self.store.emit(
            "relay",
            mode=info.get("mode") or "",
            ssh_host=info.get("ssh_host") or "",
            healthy=bool(info.get("healthy")),
            error=info.get("error") or "",
            note=info.get("note") or "",
        )
        if info.get("healthy"):
            threading.Thread(
                target=self._probe_relay_paths,
                name="relay-ip",
                daemon=True,
            ).start()

    def set_relay(
        self,
        *,
        mode: str | None = None,
        ssh_host: str | None = None,
        ssh_hosts: object | None = None,
        dial: str | None = None,
    ) -> dict[str, Any]:
        new_mode = self.settings.relay_mode if mode is None else normalize_mode(mode)
        if ssh_hosts is not None:
            new_hosts = normalize_ssh_hosts(ssh_hosts)
        elif ssh_host is not None:
            new_hosts = normalize_ssh_hosts(ssh_host)
        else:
            new_hosts = list(self.settings.relay_ssh_hosts)
        new_dial = self.settings.relay_dial if dial is None else normalize_dial(dial)
        if new_mode != "off" and not new_hosts:
            raise ValueError("先填写中转机名称")
        from . import user_config

        user_config.update(
            relay_mode=new_mode,
            relay_ssh_hosts=",".join(new_hosts),
            relay_dial=new_dial,
        )
        self.settings = replace(
            self.settings,
            relay_mode=new_mode,
            relay_ssh_host=new_hosts[0] if new_hosts else "",
            relay_ssh_hosts=tuple(new_hosts),
            relay_dial=new_dial,
        )
        self.relay.configure(
            mode=new_mode,
            ssh_hosts=new_hosts,
            local_port=self.settings.relay_local_port,
            dial=new_dial,
        )
        self.store.emit(
            "relay",
            mode=new_mode,
            ssh_host=new_hosts[0] if new_hosts else "",
            ssh_hosts=list(new_hosts),
            dial=new_dial,
            note={
                "off": "出口改为直连",
                "always": "出口改为始终中转",
                "fallback": "出口改为直连失败再中转",
            }[new_mode],
        )
        return self.relay.status()

    def test_relay(self) -> dict[str, Any]:
        if not self.relay.tunnel_up():
            return {"ok": False, "error": "中转还没就绪"}
        host = self.settings.hosts[0] if self.settings.hosts else ""
        if not host:
            return {"ok": False, "error": "没有白名单域名"}
        ok, ms, err = probe_via_socks(self.settings.relay_local_port, host)
        return {
            "ok": bool(ok),
            "hostname": host,
            "connect_ms": None if ms is None else round(ms, 1),
            "error": err,
        }

    def _on_cursor_peer_ok(self) -> None:
        self.cursor_avail.add_ok()
        self.note_activity("peer")

    def _on_dns_answer(
        self,
        host: str,
        ips: list[str],
        client: str | None,
        meta: dict[str, Any],
    ) -> None:
        self.store.record_dns(host, ips, client=client, meta=meta)
        # 白名单域名被问到 → 视为在用
        if host.lower() in {h.lower() for h in self.settings.hosts}:
            self.note_activity("dns")
            self.cursor_avail.add_ok()

    def note_activity(self, source: str = "") -> None:
        with self._activity_lock:
            self._last_activity_at = time.monotonic()
        self._activity_event.set()
        if source:
            log.debug("activity from %s", source)

    def get_routing_mode(self) -> str:
        with self._mode_lock:
            mode = self._routing_mode
        if not self.settings.gate_test_enabled and mode == "bad":
            return "good"
        return mode

    def set_routing_mode(self, mode: str) -> str:
        mode = (mode or "").strip().lower()
        if mode not in ROUTING_MODES:
            raise ValueError(f"mode must be one of {ROUTING_MODES}")
        if mode == "bad" and not self.settings.gate_test_enabled:
            raise ValueError("拉闸测试已关闭（config.toml: gate_test_enabled = false）")
        with self._mode_lock:
            old = self._routing_mode
            self._routing_mode = mode
        flushed = self._flush_system_dns_cache()
        self.store.emit(
            "routing_mode",
            from_mode=old,
            to_mode=mode,
            dns_cache_flushed=flushed,
            note={
                "good": "开启加速：DNS 只返回健康 IP",
                "off": "关闭加速：DNS 原样返回，仍经本机 DNS",
                "bad": "拉闸测试：DNS 不返回任何 IP",
            }[mode],
        )
        log.info("routing mode %s → %s (dns cache flushed=%s)", old, mode, flushed)
        return mode

    def _flush_system_dns_cache(self) -> bool:
        if sys.platform != "darwin":
            return False
        ok = False
        for cmd in (
            ["dscacheutil", "-flushcache"],
            ["killall", "-HUP", "mDNSResponder"],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=3)
                ok = ok or proc.returncode == 0
            except Exception as exc:  # noqa: BLE001
                log.debug("flush dns via %s failed: %s", cmd[0], exc)
        log.debug("system dns cache flush: %s", "ok" if ok else "skipped (need root)")
        return ok

    def _known_ips(self) -> set[str]:
        snap = self.pool.snapshot()
        out: set[str] = set()
        for host_data in snap.values():
            out.update(host_data.get("resolved") or [])
            for e in host_data.get("entries") or []:
                out.add(e["ip"])
        return out

    def _ip_to_host(self, ip: str) -> str | None:
        snap = self.pool.snapshot()
        for host, host_data in snap.items():
            if ip in (host_data.get("resolved") or []):
                return host
            for e in host_data.get("entries") or []:
                if e["ip"] == ip:
                    return host
        return None

    def _activity_age(self) -> float:
        with self._activity_lock:
            return time.monotonic() - self._last_activity_at

    def _idle(self) -> bool:
        """兼容旧字段：闲/沉档视为 idle。"""
        tier, _ = interval_for_age(self._activity_age())
        return tier.name in ("idle", "deep")

    def current_probe_interval(self) -> float:
        _, interval = interval_for_age(self._activity_age())
        return interval

    def current_probe_tier(self) -> tuple[str, str, float]:
        tier, interval = interval_for_age(self._activity_age())
        return tier.name, tier.label, interval

    def probe_once(self) -> None:
        with self._probe_lock:
            for host in self.settings.hosts:
                try:
                    # 池内全部已知 IP ∪ 本轮 DNS；避免 DNS 翻盘时旧解析集被漏探
                    extra = self.pool.known_ips(host)
                    resolved, results = probe_host(
                        host, self.settings, extra_ips=extra
                    )
                    self.pool.update(host, resolved, results)
                    mode = self.get_routing_mode()
                    answered, _meta = self.pool.select_for_mode(host, mode)
                    self.health.add_round(
                        host,
                        [(r.ip, r.ok, r.connect_ms) for r in results],
                        routing_mode=mode,
                        resolved_ips=resolved,
                        answered_ips=answered,
                    )
                    healthy = self.pool.healthy_ips(host)
                    cand_ok = [
                        r.ip
                        for r in results
                        if r.ok and r.ip not in set(resolved)
                    ]
                    log.info(
                        "probe %s resolved=%s healthy=%s candidates_extra=%s cand_ok=%s",
                        host,
                        resolved,
                        healthy,
                        extra,
                        cand_ok,
                    )
                    for r in results:
                        self.store.record_probe(
                            host,
                            ip=r.ip,
                            ok=r.ok,
                            connect_ms=r.connect_ms,
                            error=r.error,
                        )
                        mark = "ok" if r.ok else "FAIL"
                        ms = f"{r.connect_ms:.0f}ms" if r.connect_ms is not None else "-"
                        extra = f" ({r.error})" if r.error else ""
                        log.info("  [%s] %s %s%s", mark, r.ip, ms, extra)
                except Exception as exc:  # noqa: BLE001
                    log.error("probe %s failed: %s", host, exc)
                    self.store.emit("probe_error", hostname=host, error=str(exc))
            self._last_probe_at = time.monotonic()
            self._apply_ok_weights()
            self._probe_relay_paths()

    def _apply_ok_weights(self) -> None:
        """用近几小时探测色条给 IP 打分：连续通得越久越优先，总绿时长其次。"""
        try:
            timelines = self.health.timelines()
        except Exception as exc:  # noqa: BLE001
            log.debug("ok weights skipped: %s", exc)
            return
        for host, block in (timelines.get("hosts") or {}).items():
            stable: dict[str, float] = {}
            totals: dict[str, float] = {}
            for row in block.get("ips") or []:
                ip = row.get("ip")
                if not ip:
                    continue
                segs = row.get("slot_segments") or []
                stable[ip] = longest_ok_segment_seconds(segs)
                totals[ip] = ok_segment_seconds(segs)
            self.pool.set_ok_weights(host, stable, totals=totals)

    def _probe_relay_paths(self) -> None:
        """每台已就绪的中转单独探一遍当前已知 IP。结果不进入直连健康图。"""
        if self.settings.relay_mode == "off":
            return
        endpoints = self.relay.up_endpoints()
        if not endpoints:
            return
        if not self._relay_ip_lock.acquire(blocking=False):
            return
        try:
            targets: list[tuple[str, str]] = []
            seen: set[tuple[str, str]] = set()
            snap = self.pool.snapshot()
            for host in self.settings.hosts:
                block = snap.get(host) or {}
                for row in block.get("entries") or []:
                    ip = str((row or {}).get("ip") or "")
                    if not ip:
                        continue
                    key = (host, ip)
                    if key in seen:
                        continue
                    seen.add(key)
                    targets.append(key)
            if not targets:
                return

            def one(port: int, host: str, ip: str) -> tuple[int, str, str, bool, float | None, str | None]:
                ok, ms, err = probe_ip_via_socks(port, ip, sni=host, timeout=4.0)
                return port, host, ip, bool(ok), ms, err

            grouped: dict[int, list[dict[str, Any]]] = {port: [] for _name, port in endpoints}
            names = {port: name for name, port in endpoints}
            workers = min(8, max(1, len(endpoints) * len(targets)))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [
                    ex.submit(one, port, host, ip)
                    for _name, port in endpoints
                    for host, ip in targets
                ]
                for fut in as_completed(futs):
                    port, host, ip, ok, ms, err = fut.result()
                    grouped.setdefault(port, []).append(
                        {
                            "hostname": host,
                            "ip": ip,
                            "ok": ok,
                            "ms": None if ms is None else round(ms, 1),
                            "error": err,
                        }
                    )
            order = {key: index for index, key in enumerate(targets)}
            probed_at = time.time()
            for port, rows in grouped.items():
                rows.sort(key=lambda row: order.get((row["hostname"], row["ip"]), 0))
                self.relay.set_ip_rows(port, rows)
                relay_name = names.get(port) or ""
                self.relay_health.add_round(
                    relay_name,
                    [
                        (row["hostname"], row["ip"], bool(row["ok"]), row["ms"])
                        for row in rows
                    ],
                    ts=probed_at,
                )
        except Exception as exc:  # noqa: BLE001
            log.debug("relay path probe skipped: %s", exc)
        finally:
            self._relay_ip_lock.release()

    def status_payload(self) -> dict[str, Any]:
        mode = self.get_routing_mode()
        routing_modes = {
            "good": "开启加速",
            "off": "关闭加速",
        }
        if self.settings.gate_test_enabled:
            routing_modes["bad"] = "拉闸测试"
        with self._activity_lock:
            activity_age = round(time.monotonic() - self._last_activity_at, 1)
        tier_name, tier_label, tier_interval = self.current_probe_tier()
        return {
            "ok": True,
            "routing_mode": mode,
            "routing_modes": routing_modes,
            "gate_test_enabled": self.settings.gate_test_enabled,
            # DNS 与代理可同时开：谁被 Cursor 用到谁就生效
            "paths": {
                "dns": {
                    "enabled": True,
                    "listen": f"{self.settings.dns_bind}:{self.settings.dns_port}",
                    "label": "DNS 选路",
                },
                "proxy": {
                    "enabled": self.proxy is not None,
                    "listen": f"{self.settings.proxy_bind}:{self.settings.proxy_port}"
                    if self.proxy is not None
                    else None,
                    "label": "CONNECT 代理选路",
                    "pac_url": "/api/pac" if self.proxy is not None else None,
                },
            },
            "relay": self.relay.status(),
            "relay_health": self.relay_health.timelines(),
            "probe_schedule": {
                "tier": tier_name,
                "tier_label": tier_label,
                "current_interval_s": round(tier_interval, 1),
                "min_gap_s": self.settings.probe_min_gap,
                "idle": self._idle(),
                "activity_age_s": activity_age,
                "last_probe_age_s": round(time.monotonic() - self._last_probe_at, 1)
                if self._last_probe_at
                else None,
                "tiers": tiers_public(),
                # 旧字段保留，避免外部脚本挂掉
                "busy_interval_s": self.settings.probe_busy_interval,
                "idle_interval_s": self.settings.probe_idle_interval,
                "idle_after_s": self.settings.probe_idle_after,
            },
            "settings": {
                "hosts": list(self.settings.hosts),
                "dns": f"{self.settings.dns_bind}:{self.settings.dns_port}",
                "proxy": f"{self.settings.proxy_bind}:{self.settings.proxy_port}"
                if self.proxy is not None
                else None,
                "proxy_enabled": self.proxy is not None,
                "web": f"{self.settings.web_bind}:{self.settings.web_port}",
                "interval": self.settings.probe_busy_interval,
                "resolver_domain": self.settings.resolver_domain,
                "health_retention_hours": self.settings.health_retention_hours,
                "candidate_stale_hours": self.settings.candidate_stale_hours,
                "config_path": str(config_path()),
            },
            "macos_resolver": resolver_status(self.settings),
            "dns_stats": self.dns.stats(),
            "pool": self.pool.snapshot(),
            "observe": self.store.snapshot(),
            "health": self.health.timelines(
                probe_interval=self.settings.probe_busy_interval,
            ),
            "cursor_failures": self.fail_watcher.last_scan,
            "cursor_availability": self.cursor_avail.timelines(
                hours=max(24.0, float(self.settings.health_retention_hours)),
                hold_seconds=self.settings.health_hold_seconds,
                failure_events=(self.fail_watcher.last_scan or {}).get("events") or [],
            ),
        }

    def start(self) -> None:
        self._stop.clear()
        # 先认领 pid 文件：无缝重启时新进程会覆盖它，
        # 旧进程退出时据此判断「我不是最后一个」，从而不去释放 DNS。
        self._claim_pid_file()
        self.dns.start()
        # 运行期间确保分域规则指向本机加速器（文件属主是用户时才写得动）
        if not resolver_activate(self.settings):
            log.debug("resolver file not user-writable; 保持现状")
        if self.proxy is not None:
            self.proxy.start()
        self.relay.start()
        if self.settings.web_enabled:
            self._start_web()
        self._probe_thread = threading.Thread(
            target=self._probe_loop_boot, name="probe-loop", daemon=True
        )
        self._probe_thread.start()
        self._peer_thread = threading.Thread(
            target=self.peer_watcher.loop, name="peer-watch", daemon=True
        )
        self._peer_thread.start()
        self._fail_thread = threading.Thread(
            target=self.fail_watcher.loop, name="fail-watch", daemon=True
        )
        self._fail_thread.start()

    def _start_web(self) -> None:
        from .server import create_app

        import uvicorn

        app = create_app(self)

        def _run() -> None:
            # 无缝重启时，状态页端口会先被旧进程占着一小会儿。
            # 这里等它退出再绑，避免「新进程起来了但页面没了」。
            deadline = time.time() + 30.0
            while time.time() < deadline and not self._stop.is_set():
                server = uvicorn.Server(
                    uvicorn.Config(
                        app,
                        host=self.settings.web_bind,
                        port=self.settings.web_port,
                        log_level="warning",
                    )
                )
                self._web_server = server
                try:
                    log.info(
                        "status UI http://%s:%s/",
                        self.settings.web_bind,
                        self.settings.web_port,
                    )
                    server.run()
                    return
                except SystemExit:
                    log.warning(
                        "状态页端口 %s 被占用，等旧进程退出后重试", self.settings.web_port
                    )
                except OSError as exc:  # noqa: BLE001
                    log.warning("状态页绑定失败：%s（重试中）", exc)
                time.sleep(0.5)

        t = threading.Thread(target=_run, name="web", daemon=True)
        t.start()

    def _pid_file(self):  # noqa: ANN202
        from .paths import state_dir

        return state_dir() / "run.pid"

    def _claim_pid_file(self) -> None:
        """认领 pid 文件：无缝重启时新进程覆盖它，旧进程据此判断谁在服务。"""
        try:
            path = self._pid_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass

    def _owns_pid_file(self) -> bool:
        try:
            return self._pid_file().read_text(encoding="utf-8").strip() == str(os.getpid())
        except OSError:
            return False

    def _release_pid_file(self) -> None:
        try:
            self._pid_file().unlink()
        except OSError:
            pass

    def stop(self) -> None:
        # 退出即释放：把 cursor.sh 的分域规则改回系统 DNS。
        # 仅在「我是最后一个实例」时做，避免无缝重启时把新进程的路由掐掉。
        if self._owns_pid_file():
            if resolver_neutralize(self.settings):
                log.info("已释放 cursor.sh 分域解析（改回系统 DNS）")
            else:
                log.warning(
                    "无法自动释放分域解析（/etc/resolver/%s 仍属 root）；"
                    "执行一次 sudo cursor-net-accelerator enable-dns 后即可自动管理",
                    self.settings.resolver_domain,
                )
            self._release_pid_file()
        self._stop.set()
        self._activity_event.set()
        self.relay.stop()
        if self._web_server is not None:
            self._web_server.should_exit = True
        for th in (self._probe_thread, self._peer_thread, self._fail_thread):
            if th is not None:
                th.join(timeout=3)
        self._probe_thread = None
        self._peer_thread = None
        self._fail_thread = None
        self.dns.stop()
        if self.proxy is not None:
            self.proxy.stop()

    def _probe_loop_boot(self) -> None:
        self.probe_once()
        while not self._stop.is_set():
            interval = self.current_probe_interval()
            woke = self._activity_event.wait(timeout=interval)
            self._activity_event.clear()
            if self._stop.is_set():
                break
            now = time.monotonic()
            gap = now - self._last_probe_at
            # min_gap 不得拖死热档（5s）；取配置与「当前间隔×0.8」的较小者
            min_gap = min(
                self.settings.probe_min_gap,
                max(2.0, interval * 0.8),
            )
            if gap < min_gap:
                remain = min_gap - gap
                if self._stop.wait(remain):
                    break
            tier_name, tier_label, _ = self.current_probe_tier()
            reason = "activity" if woke else tier_name
            log.debug(
                "probe tick reason=%s tier=%s interval=%.1fs",
                reason,
                tier_label,
                interval,
            )
            self.probe_once()
            removed = self.health.prune()
            if removed:
                log.debug("pruned %s expired health rounds", removed)

    def run_forever(self) -> None:
        self.start()

        def _handle(signum: int, _frame: object) -> None:
            log.info("signal %s, shutting down", signum)
            self._stop.set()
            self._activity_event.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, _handle)
            signal.signal(signal.SIGTERM, _handle)
        log.info(
            "running: dns=%s:%s proxy=%s web=%s hosts=%s gate=%s",
            self.settings.dns_bind,
            self.settings.dns_port,
            f"{self.settings.proxy_bind}:{self.settings.proxy_port}"
            if self.proxy is not None
            else "off",
            f"{self.settings.web_bind}:{self.settings.web_port}"
            if self.settings.web_enabled
            else "off",
            ",".join(self.settings.hosts),
            self.settings.gate_test_enabled,
        )
        try:
            while not self._stop.is_set():
                time.sleep(0.5)
        finally:
            self.stop()
