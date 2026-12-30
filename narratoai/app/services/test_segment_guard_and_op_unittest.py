import json
import unittest

from app.services import op_detector, story_segmenter
from app.services.segment_guard import plan_clip_window


SAMPLE_SRT = """1
00:00:00,000 --> 00:00:03,000
开场对白一。

2
00:00:03,000 --> 00:00:06,000
开场对白二。

3
00:00:10,000 --> 00:00:13,000
等了好久终于等到今天，

4
00:00:13,000 --> 00:00:16,000
梦了好久终于把梦实现。

5
00:00:16,000 --> 00:00:19,000
正片对白开始。

6
00:00:19,000 --> 00:00:22,000
正片对白继续。
"""


class PlanClipWindowTests(unittest.TestCase):
    def test_fills_gap_when_adjacent_clip_is_contiguous(self):
        plan = plan_clip_window(
            start=24.771,
            script_end=28.732,
            tts_duration=2.7,
            ost=0,
            video_duration=100.0,
            scene_cuts=[],
            next_start=28.732,
        )
        # 配音只有 2.7s，但下一段从 28.732 开始，片段应补到 28.732，避免中间被挖掉
        self.assertAlmostEqual(28.732, plan["end"], places=2)
        self.assertAlmostEqual(3.961, plan["clip_duration"], places=2)
        self.assertIn("fits_extend", plan["reason"])

    def test_snaps_to_nearby_scene_cut_instead_of_cutting_mid_shot(self):
        plan = plan_clip_window(
            start=16.023,
            script_end=19.443,
            tts_duration=2.8,
            ost=0,
            video_duration=100.0,
            scene_cuts=[18.9, 25.0],
            next_start=19.443,
        )
        self.assertAlmostEqual(18.9, plan["end"], places=2)
        self.assertAlmostEqual(18.9 - 16.023, plan["clip_duration"], places=2)

    def test_does_not_extend_far_beyond_script_end(self):
        plan = plan_clip_window(
            start=0.0,
            script_end=15.0,
            tts_duration=2.0,
            ost=0,
            video_duration=100.0,
            scene_cuts=[],
            next_start=30.0,
        )
        self.assertLess(plan["clip_duration"], 5.0)

    def test_ost1_uses_script_range(self):
        plan = plan_clip_window(
            start=10.0,
            script_end=18.0,
            tts_duration=None,
            ost=1,
            video_duration=100.0,
            scene_cuts=[],
            next_start=18.0,
        )
        self.assertAlmostEqual(8.0, plan["clip_duration"], places=2)
        self.assertEqual("original_or_no_tts", plan["reason"])


class OpDetectorTests(unittest.TestCase):
    def test_detect_llm_op_range_and_strip_lyrics(self):
        fake_llm = lambda prompt: json.dumps({
            "ranges": [{
                "type": "op",
                "start": "00:00:10,000",
                "end": "00:00:16,000",
                "confidence": 0.9,
                "reason": "歌词",
            }]
        })
        ranges = op_detector.detect_non_story_ranges(
            SAMPLE_SRT, llm_json_fn=fake_llm, use_cache=False
        )
        self.assertEqual(1, len(ranges))
        self.assertEqual("op", ranges[0]["type"])
        self.assertAlmostEqual(10.0, ranges[0]["start"], delta=0.5)
        self.assertAlmostEqual(16.0, ranges[0]["end"], delta=0.5)

        cleaned = op_detector.strip_subtitle_ranges(SAMPLE_SRT, ranges)
        self.assertNotIn("等了好久", cleaned)
        self.assertNotIn("梦了好久", cleaned)
        self.assertIn("正片对白开始", cleaned)

    def test_manual_ranges_parse(self):
        ranges = op_detector.parse_manual_ranges("00:01:20-00:02:10, 00:41:30-00:42:00")
        self.assertEqual(2, len(ranges))
        self.assertAlmostEqual(80.0, ranges[0]["start"])
        self.assertAlmostEqual(130.0, ranges[0]["end"])
        self.assertAlmostEqual(2490.0, ranges[1]["start"])

    def test_filter_script_items_drops_and_trims(self):
        items = [
            {"_id": 1, "timestamp": "00:00:00,000-00:00:04,000", "OST": 0, "narration": "a"},
            {"_id": 2, "timestamp": "00:00:09,000-00:00:15,000", "OST": 1, "narration": "b"},
            {"_id": 3, "timestamp": "00:00:20,000-00:00:25,000", "OST": 0, "narration": "c"},
        ]
        ranges = [{"start": 10.0, "end": 16.0, "type": "op", "reason": "歌词", "confidence": 0.9}]
        filtered, removed = op_detector.filter_script_items(items, ranges)
        ids = [it["_id"] for it in filtered]
        self.assertEqual([1, 3], ids)
        self.assertEqual(1, len(removed))

    def test_filter_trims_partial_overlap(self):
        items = [
            {"_id": 1, "timestamp": "00:00:05,000-00:00:12,000", "OST": 1, "narration": "x"},
        ]
        ranges = [{"start": 10.0, "end": 16.0, "type": "op", "reason": "歌词", "confidence": 0.9}]
        filtered, removed = op_detector.filter_script_items(items, ranges)
        self.assertEqual(1, len(filtered))
        self.assertEqual(0, len(removed))
        self.assertTrue(filtered[0]["timestamp"].startswith("00:00:05,000-00:00:10,000"))


class StorySegmenterTests(unittest.TestCase):
    def test_heuristic_split_covers_timeline(self):
        parts = story_segmenter.split_story_arcs(
            SAMPLE_SRT, llm_json_fn=None, part_count=2, video_duration=22.0
        )
        self.assertEqual(2, len(parts))
        self.assertAlmostEqual(0.0, parts[0]["start"], places=1)
        self.assertAlmostEqual(22.0, parts[-1]["end"], places=1)
        self.assertGreaterEqual(parts[1]["start"], parts[0]["end"] - 0.01)

    def test_rebalance_merges_short_and_splits_long_parts(self):
        # 构造 0~2400s 的连续字幕块（每 3 秒一条）
        srt_lines = []
        for i in range(800):
            st_s = i * 3
            srt_lines.append(
                f"{i + 1}\n00:{st_s // 60:02d}:{st_s % 60:02d},000 --> "
                f"00:{(st_s + 3) // 60:02d}:{(st_s + 3) % 60:02d},000\n对白{i}\n"
            )
        srt = "\n".join(srt_lines)
        blocks = op_detector.parse_srt_blocks(srt)
        parts = [
            {"part": 1, "title": "a", "start": 0.0, "end": 150.0, "summary": ""},
            {"part": 2, "title": "b", "start": 150.0, "end": 300.0, "summary": ""},
            {"part": 3, "title": "c", "start": 300.0, "end": 2400.0, "summary": ""},
        ]
        out = story_segmenter.rebalance_parts(parts, blocks, 10.0)
        self.assertGreaterEqual(len(out), 3)
        self.assertLessEqual(len(out), 5)
        for p in out:
            dur = p["end"] - p["start"]
            self.assertGreater(dur, 300.0)
            self.assertLess(dur, 900.0)

    def test_llm_split_parsed_and_normalized(self):
        fake_llm = lambda prompt: json.dumps({
            "parts": [
                {"part": 1, "title": "开场", "start": "00:00:00,000", "end": "00:00:09,000", "summary": "s1"},
                {"part": 2, "title": "正片", "start": "00:00:09,000", "end": "00:00:22,000", "summary": "s2"},
            ]
        })
        parts = story_segmenter.split_story_arcs(
            SAMPLE_SRT, llm_json_fn=fake_llm, part_count=2, video_duration=22.0
        )
        self.assertEqual(2, len(parts))
        self.assertEqual("开场", parts[0]["title"])
        sliced = story_segmenter.slice_subtitle_content(SAMPLE_SRT, parts[1]["start"], parts[1]["end"])
        self.assertIn("正片对白开始", sliced)


if __name__ == "__main__":
    unittest.main()
