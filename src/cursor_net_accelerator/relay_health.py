"""经中转的 IP 探测历史。和直连健康图分开存，保留同样的时间窗口。"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .health import _utc_iso, hold_segments
from .paths import data_dir


def relay_health_path() -> Path:
    return data_dir() / "relay-health.json"


@dataclass
class RelayProbeRound:
    ts: float
    relay: str
    samples: list[tuple[str, str, bool, float | None]] = field(default_factory=list)


class RelayHealthHistory:
    def __init__(
        self,
        *,
        retention_hours: float = 6.0,
        hold_seconds: float = 300.0,
        maxlen: int = 8000,
        persist_path: Path | None = None,
        persist: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._rounds: deque[RelayProbeRound] = deque(maxlen=maxlen)
        self.retention_hours = max(0.1, float(retention_hours))
        self.hold_seconds = max(30.0, float(hold_seconds))
        self._persist = persist
        self._persist_path = persist_path if persist_path is not None else relay_health_path()
        if self._persist:
            self._load()

    def add_round(
        self,
        relay: str,
        results: list[tuple[str, str, bool, float | None]],
        *,
        ts: float | None = None,
    ) -> None:
        name = (relay or "").strip()
        if not name or not results:
            return
        now = ts if ts is not None else time.time()
        samples = [
            (str(hostname), str(ip), bool(ok), ms)
            for hostname, ip, ok, ms in results
            if hostname and ip
        ]
        if not samples:
            return
        with self._lock:
            self._rounds.append(RelayProbeRound(ts=now, relay=name, samples=samples))
            self._prune(now)
            self._save()

    def timelines(
        self,
        *,
        hours: float | None = None,
        hold_seconds: float | None = None,
    ) -> dict[str, Any]:
        window_h = self.retention_hours if hours is None else max(0.1, float(hours))
        hold_s = self.hold_seconds if hold_seconds is None else max(30.0, float(hold_seconds))
        cutoff = time.time() - window_h * 3600
        with self._lock:
            self._prune(time.time())
            rounds = [r for r in self._rounds if r.ts >= cutoff]
        if not rounds:
            return {
                "hours": window_h,
                "retention_hours": self.retention_hours,
                "hold_seconds": hold_s,
                "round_count": 0,
                "relays": {},
            }
        t1 = max(r.ts for r in rounds)
        t0 = min(r.ts for r in rounds) - hold_s
        ip_ev: dict[str, dict[str, dict[str, list[tuple[float, str]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(list))
        )
        for rnd in rounds:
            for hostname, ip, ok, _ms in rnd.samples:
                ip_ev[rnd.relay][hostname][ip].append((rnd.ts, "ok" if ok else "bad"))
        relays_out: dict[str, Any] = {}
        for relay in sorted(ip_ev):
            hosts_out: dict[str, Any] = {}
            for hostname in sorted(ip_ev[relay]):
                ips = sorted(ip_ev[relay][hostname])
                hosts_out[hostname] = {
                    "ips": [
                        {
                            "ip": ip,
                            "slot_segments": hold_segments(
                                ip_ev[relay][hostname][ip],
                                t0=t0,
                                t1=t1,
                                hold_s=hold_s,
                            ),
                        }
                        for ip in ips
                    ]
                }
            relays_out[relay] = {"hosts": hosts_out}
        return {
            "hours": window_h,
            "retention_hours": self.retention_hours,
            "hold_seconds": hold_s,
            "from": _utc_iso(t0),
            "to": _utc_iso(t1),
            "round_count": len(rounds),
            "relays": relays_out,
        }

    def _prune(self, now: float) -> None:
        cutoff = now - self.retention_hours * 3600
        while self._rounds and self._rounds[0].ts < cutoff:
            self._rounds.popleft()

    def _load(self) -> None:
        path = self._persist_path
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        rows = data.get("rounds") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return
        loaded: list[RelayProbeRound] = []
        for row in rows:
            rnd = self._round_from_dict(row)
            if rnd is not None:
                loaded.append(rnd)
        loaded.sort(key=lambda r: r.ts)
        with self._lock:
            self._rounds.clear()
            self._rounds.extend(loaded)
            self._prune(time.time())

    def _save(self) -> None:
        if not self._persist:
            return
        path = self._persist_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "retention_hours": self.retention_hours,
                "saved_at": _utc_iso(),
                "rounds": [
                    {
                        "ts": rnd.ts,
                        "relay": rnd.relay,
                        "samples": [
                            {
                                "hostname": hostname,
                                "ip": ip,
                                "ok": ok,
                                "connect_ms": ms,
                            }
                            for hostname, ip, ok, ms in rnd.samples
                        ],
                    }
                    for rnd in self._rounds
                ],
            }
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    @staticmethod
    def _round_from_dict(raw: object) -> RelayProbeRound | None:
        if not isinstance(raw, dict):
            return None
        try:
            ts = float(raw["ts"])
            relay = str(raw["relay"])
            samples: list[tuple[str, str, bool, float | None]] = []
            for sample in raw.get("samples") or []:
                if not isinstance(sample, dict):
                    continue
                ms = sample.get("connect_ms")
                samples.append(
                    (
                        str(sample["hostname"]),
                        str(sample["ip"]),
                        bool(sample["ok"]),
                        None if ms is None else float(ms),
                    )
                )
            if not relay or not samples:
                return None
            return RelayProbeRound(ts=ts, relay=relay, samples=samples)
        except (KeyError, TypeError, ValueError):
            return None
