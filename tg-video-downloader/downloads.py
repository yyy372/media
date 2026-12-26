"""下载队列管理：排队、并发、进度跟踪、落盘"""

import os
import re
import shutil
import threading
import time
from datetime import datetime


class DownloadManager:
    def __init__(self, td, store, download_dir, max_active=2):
        self.td = td
        self.store = store
        self.download_dir = download_dir
        self.max_active = max_active
        self.queue = []
        self.active = {}
        self.file_map = {}
        self.cond = threading.Condition()
        self.stop_flag = False
        os.makedirs(download_dir, exist_ok=True)
        self.thread = threading.Thread(target=self._worker, daemon=True, name="dl-worker")
        self.thread.start()

    # ---------- public ----------
    def enqueue(self, item, rule_id=None):
        chat_id = int(item["chat_id"])
        message_id = int(item["message_id"])
        file_id = int(item["file_id"])

        existing = self.store.find_download(chat_id, message_id, file_id)
        if existing:
            if existing["status"] in ("done", "queued", "downloading"):
                return {"id": existing["id"], "status": existing["status"], "duplicate": True}
            rid = existing["id"]
            self.store.update_download(
                rid, status="queued", error="", downloaded_size=0, local_path="",
                rule_id=rule_id if rule_id is not None else existing.get("rule_id"),
            )
        else:
            data = {
                "chat_id": chat_id,
                "chat_title": item.get("chat_title") or "",
                "message_id": message_id,
                "file_id": file_id,
                "file_name": item.get("file_name") or "",
                "size": int(item.get("size") or 0),
                "duration": int(item.get("duration") or 0),
                "caption": item.get("caption") or "",
                "date": int(item.get("date") or 0),
                "kind": item.get("kind") or "video",
                "status": "queued",
                "downloaded_size": 0,
                "local_path": "",
                "error": "",
                "rule_id": rule_id,
            }
            rid = self.store.add_download(data)
            if not rid:
                existing = self.store.find_download(chat_id, message_id, file_id)
                if existing:
                    return {"id": existing["id"], "status": existing["status"], "duplicate": True}
                return {"id": None, "status": "error", "error": "写入下载记录失败"}

        with self.cond:
            if rid not in self.queue and rid not in self.active:
                self.queue.append(rid)
            self.cond.notify_all()
        return {"id": rid, "status": "queued", "duplicate": False}

    def retry(self, rid):
        rec = self.store.get_download(rid)
        if not rec:
            return None
        if rec["status"] in ("queued", "downloading"):
            return {"id": rid, "status": rec["status"]}
        self.store.update_download(rid, status="queued", error="", downloaded_size=0)
        with self.cond:
            if rid not in self.queue:
                self.queue.append(rid)
            self.cond.notify_all()
        return {"id": rid, "status": "queued"}

    def snapshot(self):
        rows = self.store.list_downloads()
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
                rec = self.store.get_download(rid)
                if not rec or rec["status"] != "queued":
                    continue
                file_id = rec["file_id"]
                self.active[rid] = {
                    "file_id": file_id,
                    "downloaded_size": 0,
                    "total_size": rec.get("size") or 0,
                    "started": time.time(),
                    "last_time": time.time(),
                    "last_bytes": 0,
                    "speed": 0,
                }
                self.file_map[file_id] = rid
                self.store.update_download(rid, status="downloading", error="", downloaded_size=0)

            try:
                res = self.td.download_file(file_id)
                local = (res or {}).get("local") or {}
                if local.get("is_downloading_completed") and local.get("path"):
                    self.on_file_update(res)
            except Exception as e:
                print(f"[download] file {file_id} failed: {e}", flush=True)
                with self.cond:
                    self.active.pop(rid, None)
                    self.file_map.pop(file_id, None)
                    self.cond.notify_all()
                self.store.update_download(rid, status="failed", error=str(e))

    # ---------- file updates ----------
    def on_file_update(self, file_obj):
        file_id = file_obj.get("id")
        if file_id is None:
            return
        with self.cond:
            rid = self.file_map.get(file_id)
            if rid is None:
                return
            local = file_obj.get("local") or {}
            ds = local.get("downloaded_size") or 0
            total = file_obj.get("size") or local.get("downloaded_size") or 0
            if rid in self.active:
                a = self.active[rid]
                now = time.time()
                prev_b = a.get("last_bytes") or 0
                prev_t = a.get("last_time") or a.get("started") or now
                dt = now - prev_t
                if dt >= 0.5 and ds >= prev_b:
                    a["speed"] = (ds - prev_b) / dt
                    a["last_bytes"] = ds
                    a["last_time"] = now
                a["downloaded_size"] = ds
                a["total_size"] = total
            done = bool(local.get("is_downloading_completed"))
            path = local.get("path") or ""
        if done and path and os.path.exists(path):
            self._finalize(rid, path, file_id)

    def _finalize(self, rid, src_path, file_id):
        rec = self.store.get_download(rid)
        try:
            if not rec:
                return
            target = self._target_path(rec)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.exists(target):
                base, ext = os.path.splitext(target)
                target = f"{base}_{int(time.time())}{ext}"
            try:
                os.link(src_path, target)
            except OSError:
                shutil.copy2(src_path, target)
            size = os.path.getsize(target)
            try:
                self.td.delete_file(file_id)
            except Exception as e:
                print(f"[download] deleteFile {file_id} cache failed: {e}", flush=True)
            self.store.update_download(
                rid, status="done", local_path=target, size=size,
                downloaded_size=size, error="",
            )
        except Exception as e:
            print(f"[download] finalize {rid} failed: {e}", flush=True)
            self.store.update_download(rid, status="failed", error=f"保存文件失败: {e}")
        finally:
            with self.cond:
                self.active.pop(rid, None)
                self.file_map.pop(file_id, None)
                self.cond.notify_all()

    @staticmethod
    def _sanitize(name, maxlen=60):
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or "").strip(" .")
        name = name[:maxlen].strip(" .")
        return name or "unnamed"

    def _target_path(self, rec):
        chat_dir = self._sanitize(rec.get("chat_title") or f"chat_{rec.get('chat_id')}", 60)
        orig = self._sanitize(rec.get("file_name") or "", 80)
        if not orig:
            orig = f"video_{rec.get('message_id')}.mp4"
        elif "." not in orig:
            orig += ".mp4"
        date = rec.get("date") or 0
        ts = datetime.fromtimestamp(date).strftime("%Y%m%d-%H%M%S") if date else "unknown"
        fname = f"{ts}_{rec.get('message_id')}_{orig}"
        return os.path.join(self.download_dir, chat_dir, fname[:150])
