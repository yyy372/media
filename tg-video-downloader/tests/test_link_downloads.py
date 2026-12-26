import http.server
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from link_downloads import LinkDownloadManager
from store import Store


class _Handler(http.server.BaseHTTPRequestHandler):
    payload = b"hello galaxy " * 1000

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(self.payload)))
        name = urllib.parse.quote("测试视频.mp4")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *a):
        pass


class LinkDownloadManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgvd_link_test_")
        self.store = Store(os.path.join(self.tmp, "state.db"))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.dl_dir = os.path.join(self.tmp, "galaxy")
        self.dm = LinkDownloadManager(self.store, self.dl_dir, max_active=1)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait_done(self, rid, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            rec = self.store.get_link_download(rid)
            if rec and rec["status"] in ("done", "failed"):
                return rec
            time.sleep(0.05)
        return self.store.get_link_download(rid)

    def test_download_success(self):
        url = f"http://127.0.0.1:{self.port}/file"
        res = self.dm.enqueue({
            "url": url, "source_page": "https://example.com/page",
            "platform": "bili", "title": "测试", "kind": "video", "file_name": "",
        })
        self.assertFalse(res["duplicate"])
        rec = self._wait_done(res["id"])
        self.assertEqual(rec["status"], "done", rec)
        self.assertTrue(os.path.isfile(rec["local_path"]))
        self.assertEqual(os.path.getsize(rec["local_path"]), len(_Handler.payload))
        self.assertIn("测试视频.mp4", rec["local_path"])
        self.assertEqual(rec["platform"], "bili")
        snap = self.dm.snapshot()
        self.assertEqual(snap[0]["progress"], 100.0)

        # 重复入队应被识别
        res2 = self.dm.enqueue({"url": url, "kind": "video"})
        self.assertTrue(res2["duplicate"])
        self.assertEqual(res2["status"], "done")

    def test_retry_failed(self):
        url = f"http://127.0.0.1:{self.port}/missing"
        # 让服务端对 /missing 返回 404
        orig = _Handler.do_GET
        def do_get(self2):
            if self2.path == "/missing":
                self2.send_response(404)
                self2.end_headers()
                return
            orig(self2)
        _Handler.do_GET = do_get
        try:
            res = self.dm.enqueue({"url": url, "kind": "video"})
            rec = self._wait_done(res["id"])
            self.assertEqual(rec["status"], "failed")
            self.assertTrue(rec["error"])
        finally:
            _Handler.do_GET = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
