import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_trim import trim_video_clip, convert_web_compatible, probe_duration


class MediaTrimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_trim_")
        self.src = os.path.join(self.tmp, "src.mp4")
        # 生成 6s 1920x1080 带音频测试片
        subprocess.run([
            "/usr/bin/ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=1920x1080:r=30:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:d=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", self.src,
        ], check=True)
        self.out = os.path.join(self.tmp, "out")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_trim_1080p_downscale_and_accuracy(self):
        res = trim_video_clip(self.src, 1.2, 3.7, self.out, name="测试片段", scale_mode="1080p")
        self.assertTrue(os.path.isfile(res["path"]))
        self.assertEqual(res["name"], "测试片段.mp4")
        self.assertAlmostEqual(res["duration"], 2.5, delta=0.25)
        r = subprocess.run([
            "/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,codec_name", "-of", "csv=p=0", res["path"],
        ], capture_output=True, text=True, check=True)
        parts = r.stdout.strip().split(",")
        self.assertEqual(parts[0], "h264")
        self.assertLessEqual(int(parts[1]), 1920)
        self.assertLessEqual(int(parts[2]), 1080)

    def test_trim_clamps_end_to_source_duration(self):
        res = trim_video_clip(self.src, 5.0, 99.0, self.out, scale_mode="source")
        self.assertAlmostEqual(res["duration"], 1.0, delta=0.3)
        self.assertAlmostEqual(res["end"], 6.0, delta=0.2)

    def test_invalid_range_rejected(self):
        with self.assertRaises(ValueError):
            trim_video_clip(self.src, 3.0, 3.0, self.out)
        with self.assertRaises(ValueError):
            trim_video_clip(self.src, 100.0, 105.0, self.out)

    def test_convert_web_compatible_resolutions_and_progress(self):
        # 1) 1920x1080 源片降到 720P → 1280x720
        prog = []
        res = convert_web_compatible(self.src, self.out, resolution="720p", progress_cb=prog.append)
        self.assertTrue(os.path.isfile(res["path"]))
        self.assertIn("720P", res["name"])
        self.assertEqual(prog[-1], 100.0)
        self.assertTrue(len(prog) >= 2)
        r = subprocess.run([
            "/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,codec_name", "-of", "csv=p=0", res["path"],
        ], capture_output=True, text=True, check=True)
        codec, w, h = r.stdout.strip().split(",")
        self.assertEqual(codec, "h264")
        self.assertEqual((int(w), int(h)), (1280, 720))

        # 2) 1920x1080 源片选 4K → 不放大，仍为 1920x1080
        res4k = convert_web_compatible(self.src, self.out, resolution="2160p", name="4k_test")
        r2 = subprocess.run([
            "/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", res4k["path"],
        ], capture_output=True, text=True, check=True)
        w2, h2 = r2.stdout.strip().split(",")
        self.assertEqual((int(w2), int(h2)), (1920, 1080))
        # 确保转码过程没有在输出目录遗留 .tmp 半成品被当成 mp4
        self.assertFalse([f for f in os.listdir(self.out) if f.endswith(".tmp")])

    def test_convert_invalid_resolution_rejected(self):
        with self.assertRaises(ValueError):
            convert_web_compatible(self.src, self.out, resolution="10000p")


if __name__ == "__main__":
    unittest.main()
