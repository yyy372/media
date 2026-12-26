import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from narratoai_items import build_manual_script_items, parse_manual_script_items, parse_timecode


def ts_to_sec(ts_range):
    a, b = ts_range.split("-")
    def f(x):
        h, m, rest = x.split(":")
        s, ms = rest.split(",")
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0
    return f(a), f(b)


class NarratoaiItemsTest(unittest.TestCase):
    def test_parse_timecode(self):
        self.assertEqual(parse_timecode("01:30"), 90.0)
        self.assertEqual(parse_timecode("00:01:30"), 90.0)
        self.assertEqual(parse_timecode("30秒"), 30.0)
        self.assertEqual(parse_timecode("12.5s"), 12.5)
        self.assertIsNone(parse_timecode("abc"))

    def test_intro_only_basic(self):
        items = build_manual_script_items(
            ["注意看这个男人叫小帅，他今天遇到了一件怪事"],
            eff_dur=300.0, ost_mode="intro_only", default_orig_dur=60.0,
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["OST"], 0)
        self.assertIn("小帅", items[0]["narration"])
        self.assertEqual(items[1]["OST"], 1)
        self.assertTrue(items[1]["narration"].startswith("播放原片"))
        s1, e1 = ts_to_sec(items[0]["timestamp"])
        s2, e2 = ts_to_sec(items[1]["timestamp"])
        self.assertAlmostEqual(s1, 0.0)
        self.assertAlmostEqual(e2 - s2, 60.0, delta=0.05)
        self.assertGreater(s2, 2.0)  # 原声起点接在开场解说之后，不是从0秒重复

    def test_intro_only_with_explicit_orig_range(self):
        items = build_manual_script_items(
            ["第一句解说", "第二句也是开头解说", "原声 00:20-01:10"],
            eff_dur=300.0, ost_mode="intro_only", default_orig_dur=60.0,
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["OST"], 0)
        self.assertIn("第一句解说", items[0]["narration"])
        self.assertIn("第二句也是开头解说", items[0]["narration"])
        self.assertEqual(items[1]["OST"], 1)
        s, e = ts_to_sec(items[1]["timestamp"])
        self.assertAlmostEqual(s, 20.0)
        self.assertAlmostEqual(e, 70.0)

    def test_manual_mixed_lines_and_cursor(self):
        lines = ["开场解说一句话", "原声 00:20-01:00", "原声 15秒", "混音 这句和原声一起播"]
        items = parse_manual_script_items(lines, eff_dur=200.0, default_orig_dur=30)
        self.assertEqual([x["OST"] for x in items], [0, 1, 2][0:0] + [0, 1, 1, 2])
        _, e0 = ts_to_sec(items[0]["timestamp"])
        s1, e1 = ts_to_sec(items[1]["timestamp"])
        self.assertEqual((s1, e1), (20.0, 60.0))
        s2, e2 = ts_to_sec(items[2]["timestamp"])
        self.assertAlmostEqual(s2, 60.0)
        self.assertAlmostEqual(e2 - s2, 15.0, delta=0.05)

    def test_clamps_to_eff_dur_and_validation(self):
        items = build_manual_script_items(["开头钩子一句话"], eff_dur=20.0, ost_mode="intro_only", default_orig_dur=60)
        s2, e2 = ts_to_sec(items[1]["timestamp"])
        self.assertGreaterEqual(s2, 0.0)
        self.assertLessEqual(e2, 20.0)
        self.assertLess(s2, e2)

        with self.assertRaises(ValueError):
            build_manual_script_items([], eff_dur=60.0, ost_mode="intro_only")
        with self.assertRaises(ValueError):
            parse_manual_script_items(["混音 00:10-00:20"], eff_dur=60.0)


if __name__ == "__main__":
    unittest.main()
