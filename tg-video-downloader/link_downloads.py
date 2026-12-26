"""链接下载队列：通过 galaxy-downloader 解析出的下载地址，把文件流式下载到 VPS"""

import os
import re
import threading
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")

EXT_BY_MIME = {
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
    "video/x-matroska": ".mkv", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
    "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/wav": ".wav",
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/gif": ".gif",
}


def _filename_from_cd(cd):
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cd, re.I)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"').strip("'"))
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m:
        return m.group(1).strip().strip('"')
    return ""


class LinkDownloadManager:
    def __init__(self, store, download_dir, max_active=2, cookie_file=None):
        self.store = store
        self.download_dir = download_dir
        self.max_active = max_active
        self.cookie_file = cookie_file
        self.queue = []
        self.active = {}
        self.cond = threading.Condition()
        self.stop_flag = False
        os.makedirs(download_dir, exist_ok=True)
        threading.Thread(target=self._worker, daemon=True, name="link-dl-worker").start()

    # ---------- public ----------
    def enqueue(self, item):
        url = (item.get("url") or "").strip()
        if not url:
            return {"id": None, "status": "error", "error": "缺少下载链接"}
        kind = item.get("kind") or "video"
        mode = item.get("mode") or "http"
        fmt = item.get("format") or ""
        existing = self.store.find_link_download(url, kind, fmt)
        if existing:
            if existing["status"] in ("queued", "downloading", "done"):
                return {"id": existing["id"], "status": existing["status"], "duplicate": True}
            rid = existing["id"]
            self.store.update_link_download(
                rid, status="queued", error="", downloaded_size=0, local_path=""
            )
        else:
            data = {
                "url": url,
                "source_page": item.get("source_page") or "",
                "platform": item.get("platform") or "",
                "title": item.get("title") or "",
                "kind": kind,
                "file_name": item.get("file_name") or "",
                "size": 0,
                "downloaded_size": 0,
                "status": "queued",
                "local_path": "",
                "error": "",
                "mode": mode,
                "format": fmt,
            }
            rid = self.store.add_link_download(data)
        with self.cond:
            if rid not in self.queue and rid not in self.active:
                self.queue.append(rid)
            self.cond.notify_all()
        return {"id": rid, "status": "queued", "duplicate": False}

    def retry(self, rid):
        rec = self.store.get_link_download(rid)
        if not rec:
            return None
        if rec["status"] in ("queued", "downloading"):
            return {"id": rid, "status": rec["status"]}
        self.store.update_link_download(rid, status="queued", error="", downloaded_size=0)
        with self.cond:
            if rid not in self.queue:
                self.queue.append(rid)
            self.cond.notify_all()
        return {"id": rid, "status": "queued"}

    def snapshot(self):
        rows = self.store.list_link_downloads()
        with self.cond:
            active = {rid: dict(v) for rid, v in self.active.items()}
        for r in rows:
            a = active.get(r["id"])
            if a:
                r["status"] = "downloading"
                r["downloaded_size"] = a.get("downloaded_size") or 0
                if a.get("total_size"):
                    r["size"] = a["total_size"]
            size = r.get("size") or 0
            ds = r.get("downloaded_size") or 0
            if r.get("status") == "done":
                r["progress"] = 100.0
            elif size > 0:
                r["progress"] = round(min(100.0, ds / size * 100), 1)
            else:
                r["progress"] = 0.0
            speed = (a.get("speed") or 0) if a else 0
            r["speed"] = int(round(speed))
            r["eta"] = int((size - ds) / speed) if speed > 0 and size > ds else 0
        return rows

    def _update_progress(self, rid, ds, total=None):
        now = time.time()
        with self.cond:
            a = self.active.get(rid)
            if not a:
                return
            prev_b = a.get("last_bytes") or 0
            prev_t = a.get("last_time") or a.get("started") or now
            dt = now - prev_t
            if dt >= 0.5 and ds >= prev_b:
                a["speed"] = (ds - prev_b) / dt
                a["last_bytes"] = ds
                a["last_time"] = now
            a["downloaded_size"] = ds
            if total:
                a["total_size"] = total

    # ---------- worker ----------
    def _worker(self):
        while not self.stop_flag:
            with self.cond:
                while len(self.active) >= self.max_active or not self.queue:
                    if self.stop_flag:
                        return
                    self.cond.wait(timeout=1.0)
                rid = self.queue.pop(0)
                if rid in self.active:
                    continue
                rec = self.store.get_link_download(rid)
                if not rec or rec["status"] != "queued":
                    continue
                self.active[rid] = {
                    "downloaded_size": 0, "total_size": 0, "started": time.time(),
                    "last_time": time.time(), "last_bytes": 0, "speed": 0,
                }
                self.store.update_link_download(rid, status="downloading", error="", downloaded_size=0)
            try:
                if rec.get("mode") == "ytdlp":
                    self._download_ytdlp(rid, rec)
                else:
                    self._download(rid, rec)
            except Exception as e:
                print(f"[link-dl] {rid} failed: {e}", flush=True)
                self.store.update_link_download(rid, status="failed", error=str(e))
                with self.cond:
                    self.active.pop(rid, None)
                    self.cond.notify_all()

    def _download(self, rid, rec):
        url = rec["url"]
        headers = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if rec.get("source_page"):
            headers["Referer"] = rec["source_page"]
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            cd = resp.headers.get("Content-Disposition") or ""
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            name = _filename_from_cd(cd) or rec.get("file_name") or ""
            if not name:
                # 从 URL 的 filename 参数取
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                cand = (qs.get("filename") or [""])[0]
                name = cand or f"{rec.get('title') or 'download'}_{rid}"
            if "." not in os.path.basename(name):
                ext = EXT_BY_MIME.get(ctype, "")
                if not ext:
                    if rec.get("kind") == "video":
                        ext = ".mp4"
                    elif rec.get("kind") == "audio":
                        ext = ".mp3"
                    elif rec.get("kind") == "image":
                        ext = ".jpg"
                name += ext
            platform_dir = self._sanitize(rec.get("platform") or "other", 30)
            target_dir = os.path.join(self.download_dir, platform_dir)
            os.makedirs(target_dir, exist_ok=True)
            fname = self._sanitize(name, 120)
            target = os.path.join(target_dir, fname)
            if os.path.exists(target):
                base, ext = os.path.splitext(fname)
                target = os.path.join(target_dir, f"{base}_{int(time.time())}{ext}")
            tmp = target + ".part"

            with self.cond:
                if rid in self.active:
                    self.active[rid]["total_size"] = total
            ds = 0
            try:
                with open(tmp, "wb") as f:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        ds += len(chunk)
                        self._update_progress(rid, ds, total)
                os.replace(tmp, target)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise

            self.store.update_link_download(
                rid, status="done", local_path=target, size=ds,
                downloaded_size=ds, file_name=os.path.basename(target), error="",
            )
            with self.cond:
                self.active.pop(rid, None)
                self.cond.notify_all()

    def _download_ytdlp(self, rid, rec):
        from yt_dlp import YoutubeDL

        url = rec["url"]
        platform_dir = self._sanitize(rec.get("platform") or "other", 30)
        target_dir = os.path.join(self.download_dir, platform_dir)
        os.makedirs(target_dir, exist_ok=True)
        fmt = rec.get("format") or ("bestaudio/best" if rec.get("kind") == "audio" else "bestvideo*+bestaudio/best")

        def hook(d):
            status = d.get("status")
            if status == "downloading":
                ds = d.get("downloaded_bytes") or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                self._update_progress(rid, ds, total)

        opts = {
            "outtmpl": os.path.join(target_dir, "%(title).120s_%(id)s.%(ext)s"),
            "format": fmt,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [hook],
            "merge_output_format": "mp4",
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 3,
            "overwrites": False,
        }
        if self.cookie_file and os.path.isfile(self.cookie_file):
            opts["cookiefile"] = self.cookie_file
        filepath = ""
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info:
                rd = info.get("requested_downloads") or []
                if rd and rd[0].get("filepath"):
                    filepath = rd[0]["filepath"]
                if not filepath:
                    try:
                        filepath = ydl.prepare_filename(info)
                    except Exception:
                        filepath = ""
        if not filepath or not os.path.isfile(filepath):
            # 兜底：在目标目录里找最近修改的文件
            cands = [os.path.join(target_dir, f) for f in os.listdir(target_dir)]
            cands = [p for p in cands if os.path.isfile(p) and not p.endswith(".part")]
            if cands:
                filepath = max(cands, key=os.path.getmtime)
        if not filepath or not os.path.isfile(filepath):
            raise RuntimeError("yt-dlp 下载完成但找不到输出文件")
        size = os.path.getsize(filepath)
        self.store.update_link_download(
            rid, status="done", local_path=filepath, size=size,
            downloaded_size=size, file_name=os.path.basename(filepath), error="",
        )
        with self.cond:
            self.active.pop(rid, None)
            self.cond.notify_all()

    @staticmethod
    def _sanitize(name, maxlen=80):
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or "").strip(" .")
        name = name[:maxlen].strip(" .")
        return name or "download"
