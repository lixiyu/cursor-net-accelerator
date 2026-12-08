"""经中转的探测历史：保留窗口、色块、落盘。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from cursor_net_accelerator.relay_health import RelayHealthHistory


class RelayHealthTests(unittest.TestCase):
    def test_segments_cover_recent_window(self) -> None:
        hist = RelayHealthHistory(retention_hours=6, hold_seconds=300, persist=False)
        now = time.time()
        hist.add_round(
            "relay",
            [("api2.cursor.sh", "1.1.1.1", True, 20.0)],
            ts=now - 1000,
        )
        hist.add_round(
            "relay",
            [("api2.cursor.sh", "1.1.1.1", False, None)],
            ts=now - 10,
        )
        view = hist.timelines()
        ips = view["relays"]["relay"]["hosts"]["api2.cursor.sh"]["ips"]
        states = [seg["state"] for seg in ips[0]["slot_segments"]]
        self.assertEqual(ips[0]["ip"], "1.1.1.1")
        self.assertIn("ok", states)
        self.assertIn("bad", states)
        self.assertEqual(view["retention_hours"], 6)

    def test_drops_older_than_retention(self) -> None:
        hist = RelayHealthHistory(retention_hours=6, hold_seconds=300, persist=False)
        now = time.time()
        hist.add_round(
            "relay",
            [("api2.cursor.sh", "1.1.1.1", True, 10.0)],
            ts=now - 7 * 3600,
        )
        hist.add_round(
            "relay",
            [("api2.cursor.sh", "1.1.1.1", False, None)],
            ts=now - 30,
        )
        view = hist.timelines()
        states = [
            seg["state"]
            for seg in view["relays"]["relay"]["hosts"]["api2.cursor.sh"]["ips"][0]["slot_segments"]
        ]
        self.assertEqual(states, ["bad"])

    def test_reload(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "relay-health.json"
            hist = RelayHealthHistory(
                retention_hours=6,
                hold_seconds=300,
                persist_path=path,
            )
            hist.add_round(
                "relay",
                [("api2.cursor.sh", "9.9.9.9", True, 15.0)],
                ts=now - 60,
            )
            again = RelayHealthHistory(
                retention_hours=6,
                hold_seconds=300,
                persist_path=path,
            )
            view = again.timelines()
            ips = view["relays"]["relay"]["hosts"]["api2.cursor.sh"]["ips"]
            self.assertEqual(ips[0]["ip"], "9.9.9.9")
            self.assertTrue(any(seg["state"] == "ok" for seg in ips[0]["slot_segments"]))


if __name__ == "__main__":
    unittest.main()
