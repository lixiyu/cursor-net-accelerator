"""Cursor 可用性条：失败优先，hold 覆盖。"""

from __future__ import annotations

import time
import unittest

from cursor_net_accelerator.cursor_avail import CursorAvailHistory


class CursorAvailTests(unittest.TestCase):
    def test_failure_overrides_ok_same_second(self) -> None:
        h = CursorAvailHistory(persist=False, hold_seconds=300, ok_min_gap=0.0)
        now = time.time()
        h.add_ok(now)
        h.sync_failures([{"ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))}])
        tl = h.timelines(hours=1, hold_seconds=300)
        states = {s["state"] for s in tl["slot_segments"]}
        self.assertIn("bad", states)
        # 同秒只有失败
        self.assertEqual(tl["bad_count"], 1)

    def test_ok_and_bad_paint_hold(self) -> None:
        h = CursorAvailHistory(persist=False, hold_seconds=60, ok_min_gap=0.0)
        now = time.time()
        h.add_ok(now - 120)
        h.sync_failures(
            [
                {
                    "ts": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(now - 30)
                    )
                }
            ]
        )
        tl = h.timelines(hours=1, hold_seconds=60)
        self.assertGreaterEqual(tl["ok_count"], 1)
        self.assertGreaterEqual(tl["bad_count"], 1)
        self.assertTrue(tl["slot_segments"])


if __name__ == "__main__":
    unittest.main()
