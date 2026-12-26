import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from downloads import DownloadManager
from store import Store


class FakeTd:
    def __init__(self, src_path):
        self.src_path = src_path
        self.downloaded = []
        self.deleted = []

    def download_file(self, file_id):
        self.downloaded.append(file_id)
        return {
            "id": file_id,
            "size": os.path.getsize(self.src_path),
            "local": {
                "path": self.src_path,
                "is_downloading_completed": True,
                "downloaded_size": os.path.getsize(self.src_path),
            },
        }

    def delete_file(self, file_id):
        self.deleted.append(file_id)
        return {"@type": "ok"}


class DownloadManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgvd_test_")
        self.store = Store(os.path.join(self.tmp, "state.db"))
        self.src = os.path.join(self.tmp, "cachefile.bin")
        with open(self.src, "wb") as f:
            f.write(b"x" * 2048)
        self.fake_td = FakeTd(self.src)
        self.dl_dir = os.path.join(self.tmp, "downloads")
        self.dm = DownloadManager(self.fake_td, self.store, self.dl_dir, max_active=1)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait_done(self, rid, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            rec = self.store.get_download(rid)
            if rec and rec["status"] in ("done", "failed"):
                return rec
            time.sleep(0.05)
        return self.store.get_download(rid)

    def test_enqueue_and_finalize(self):
        item = {
            "chat_id": -100123, "chat_title": "测试频道/名称", "message_id": 77,
            "file_id": 999, "file_name": "video.mp4", "size": 2048,
            "duration": 10, "caption": "cap", "date": 1700000000, "kind": "video",
        }
        res = self.dm.enqueue(item)
        self.assertFalse(res["duplicate"])
        rec = self._wait_done(res["id"])
        self.assertEqual(rec["status"], "done", rec)
        self.assertTrue(os.path.isfile(rec["local_path"]))
        self.assertEqual(os.path.getsize(rec["local_path"]), 2048)
        self.assertIn("测试频道_名称", rec["local_path"])
        self.assertEqual(self.fake_td.downloaded, [999])
        self.assertEqual(self.fake_td.deleted, [999])

        # 重复入队应被识别
        res2 = self.dm.enqueue(item)
        self.assertTrue(res2["duplicate"])
        self.assertEqual(res2["status"], "done")

    def test_snapshot_progress(self):
        item = {
            "chat_id": 1, "chat_title": "c", "message_id": 1, "file_id": 2,
            "file_name": "v.mp4", "size": 1000, "duration": 1, "caption": "",
            "date": 0, "kind": "video",
        }
        res = self.dm.enqueue(item)
        self._wait_done(res["id"])
        snap = self.dm.snapshot()
        self.assertEqual(snap[0]["progress"], 100.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
