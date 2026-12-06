"""Cursor App 维度可用性条：失败来自传输日志，成功来自本机观察到的使用活动。"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .health import hold_segments
from .paths import data_dir


def cursor_avail_path() -> Path:
    return data_dir() / "cursor-avail.json"


def _parse_wall_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:26], fmt).timestamp()
        except ValueError:
            continue
    try:
        # 2026-11-24T17:24:59.006Z
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _utc_iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else float(ts)
    return (
        datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z"
    )


class CursorAvailHistory:
    """(ts, ok|bad) 事件；与健康条同一套 hold 向前覆盖。"""

    def __init__(
        self,
        *,
        retention_hours: float = 24.0,
        hold_seconds: float = 300.0,
        maxlen: int = 8000,
        persist_path: Path | None = None,
        persist: bool = True,
        ok_min_gap: float = 20.0,
    ) -> None:
        self._lock = threading.RLock()
        self.retention_hours = max(1.0, float(retention_hours))
        self.hold_seconds = max(30.0, float(hold_seconds))
        self.ok_min_gap = max(5.0, float(ok_min_gap))
        self._events: deque[tuple[float, str]] = deque(maxlen=maxlen)
        self._persist = persist
        self._persist_path = persist_path or cursor_avail_path()
        self._last_ok_ts = 0.0
        if self._persist:
            self._load()

    def add_ok(self, ts: float | None = None) -> None:
        """Cursor 有使用迹象（DNS / 连上）→ 绿点；节流避免刷爆。"""
        now = time.time() if ts is None else float(ts)
        with self._lock:
            if now - self._last_ok_ts < self.ok_min_gap:
                return
            self._last_ok_ts = now
            self._events.append((now, "ok"))
            self._prune_locked(now)
            self._save_locked()

    def sync_failures(self, failure_events: list[dict[str, Any]]) -> None:
        """用最新扫描到的失败日志对齐红点（按 ts 去重）。"""
        parsed: list[float] = []
        for ev in failure_events or []:
            t = _parse_wall_ts(ev.get("ts"))
            if t is not None:
                parsed.append(t)
        if not parsed:
            return
        with self._lock:
            existing_bad = {t for t, st in self._events if st == "bad"}
            added = False
            for t in parsed:
                key = round(t, 0)  # 秒级去重
                # 用精确 ts 存，去重看秒
                if any(abs(t - eb) < 0.5 for eb in existing_bad):
                    continue
                self._events.append((t, "bad"))
                existing_bad.add(t)
                added = True
            if added:
                self._prune_locked(time.time())
                self._save_locked()

    def timelines(
        self,
        *,
        hours: float | None = None,
        hold_seconds: float | None = None,
        failure_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if failure_events is not None:
            self.sync_failures(failure_events)

        window_h = self.retention_hours if hours is None else max(0.1, float(hours))
        hold_s = self.hold_seconds if hold_seconds is None else max(30.0, float(hold_seconds))
        now = time.time()
        cutoff = now - window_h * 3600

        with self._lock:
            self._prune_locked(now)
            # 同秒冲突：失败优先
            by_sec: dict[int, str] = {}
            for ts, st in self._events:
                if ts < cutoff:
                    continue
                sec = int(ts)
                prev = by_sec.get(sec)
                if prev is None or st == "bad":
                    by_sec[sec] = st
            ordered = sorted((float(sec) + 0.5, st) for sec, st in by_sec.items())
            if not ordered:
                return {
                    "hours": window_h,
                    "hold_seconds": hold_s,
                    "from": _utc_iso(cutoff),
                    "to": _utc_iso(now),
                    "event_count": 0,
                    "ok_count": 0,
                    "bad_count": 0,
                    "slot_segments": [],
                    "note": "暂无 Cursor 使用/失败采样；有传输失败或 DNS/连接活动后会出现色块",
                }
            t1 = max(ts for ts, _ in ordered)
            t0 = min(ts for ts, _ in ordered) - hold_s
            t0 = max(t0, cutoff - hold_s)
            segs = hold_segments(ordered, t0=t0, t1=max(t1, now), hold_s=hold_s)
            ok_n = sum(1 for _, st in ordered if st == "ok")
            bad_n = sum(1 for _, st in ordered if st == "bad")
            return {
                "hours": window_h,
                "hold_seconds": hold_s,
                "from": _utc_iso(t0),
                "to": _utc_iso(max(t1, now)),
                "event_count": len(ordered),
                "ok_count": ok_n,
                "bad_count": bad_n,
                "slot_segments": segs,
                "label": "Cursor 可用性（失败=传输日志；成功=本机见到 Cursor 在用且当时无失败）",
                "note": (
                    "Cursor 日志只记失败不记成功。"
                    "红=传输失败日志；绿=加速器观察到 DNS/连接活动且该秒无失败。"
                ),
            }

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.retention_hours * 3600
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def _load(self) -> None:
        path = self._persist_path
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        rows = data.get("events") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return
        loaded: list[tuple[float, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                ts = float(row["ts"])
                st = str(row["state"])
            except (KeyError, TypeError, ValueError):
                continue
            if st in ("ok", "bad"):
                loaded.append((ts, st))
        loaded.sort(key=lambda x: x[0])
        self._events.clear()
        self._events.extend(loaded)
        if loaded:
            oks = [t for t, st in loaded if st == "ok"]
            if oks:
                self._last_ok_ts = oks[-1]
        self._prune_locked(time.time())

    def _save_locked(self) -> None:
        if not self._persist:
            return
        path = self._persist_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "saved_at": _utc_iso(),
                "retention_hours": self.retention_hours,
                "events": [{"ts": t, "state": st} for t, st in self._events],
            }
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass
