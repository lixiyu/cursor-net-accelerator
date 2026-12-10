"""健康条向前覆盖：与约定示例一致。"""

from __future__ import annotations

import unittest

from cursor_net_accelerator.health import (
    hold_segments,
    longest_ok_segment_seconds,
    ok_segment_seconds,
)


class HoldSegmentsTests(unittest.TestCase):
    def test_split_at_next_probe(self) -> None:
        # t=180 绿 → [0,180]；t=600 红 → [180,600]
        t0, t1 = 0.0, 600.0
        segs = hold_segments(
            [(180.0, "ok"), (600.0, "bad")],
            t0=t0,
            t1=t1,
            hold_s=600.0,
        )
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["state"], "ok")
        self.assertEqual(segs[1]["state"], "bad")

    def test_single_probe_fills_lookback(self) -> None:
        # 仅 t=600 红、hold=600 → [0,600] 全红
        segs = hold_segments([(600.0, "bad")], t0=0.0, t1=600.0, hold_s=600.0)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["state"], "bad")

    def test_gap_when_beyond_hold(self) -> None:
        # t=600 红、t=1800 绿、hold=600 → [0,600] 红，[1200,1800] 绿，中间灰
        segs = hold_segments(
            [(600.0, "bad"), (1800.0, "ok")],
            t0=0.0,
            t1=1800.0,
            hold_s=600.0,
        )
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["state"], "bad")
        self.assertEqual(segs[1]["state"], "ok")
        # 第二段左边界应是 1800-600=1200
        from datetime import datetime, timezone

        def epoch(iso: str) -> float:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

        self.assertAlmostEqual(epoch(segs[1]["start"]) - epoch(segs[0]["end"]), 600.0, delta=1.0)
        # 绿色权重只算绿块长度，红块和中间空白都不算
        self.assertAlmostEqual(ok_segment_seconds(segs), 600.0, delta=1.0)
        self.assertAlmostEqual(longest_ok_segment_seconds(segs), 600.0, delta=1.0)

    def test_longest_beats_fragmented_total(self) -> None:
        # 两段绿各 200，总时长 400；另一条连续 350 更稳
        fragmented = [
            {
                "start": "2026-01-01T00:00:00.000Z",
                "end": "2026-01-01T00:03:20.000Z",
                "state": "ok",
            },
            {
                "start": "2026-01-01T00:10:00.000Z",
                "end": "2026-01-01T00:13:20.000Z",
                "state": "ok",
            },
        ]
        steady = [
            {
                "start": "2026-01-01T00:00:00.000Z",
                "end": "2026-01-01T00:05:50.000Z",
                "state": "ok",
            }
        ]
        self.assertAlmostEqual(ok_segment_seconds(fragmented), 400.0, delta=1.0)
        self.assertAlmostEqual(longest_ok_segment_seconds(fragmented), 200.0, delta=1.0)
        self.assertAlmostEqual(longest_ok_segment_seconds(steady), 350.0, delta=1.0)
        self.assertGreater(
            longest_ok_segment_seconds(steady),
            longest_ok_segment_seconds(fragmented),
        )


if __name__ == "__main__":
    unittest.main()
