"""SQLite 持久化：下载记录 + 自动追新规则"""

import sqlite3
import threading
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    chat_title TEXT DEFAULT '',
    message_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    file_name TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    duration INTEGER DEFAULT 0,
    caption TEXT DEFAULT '',
    date INTEGER DEFAULT 0,
    kind TEXT DEFAULT 'video',
    status TEXT DEFAULT 'queued',
    downloaded_size INTEGER DEFAULT 0,
    local_path TEXT DEFAULT '',
    error TEXT DEFAULT '',
    rule_id INTEGER DEFAULT NULL,
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0,
    UNIQUE(chat_id, message_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_downloads_chat ON downloads(chat_id, message_id);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    chat_title TEXT DEFAULT '',
    name TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    keywords TEXT DEFAULT '',
    exclude_keywords TEXT DEFAULT '',
    min_size_mb REAL DEFAULT 0,
    max_size_mb REAL DEFAULT 0,
    min_duration INTEGER DEFAULT 0,
    max_duration INTEGER DEFAULT 0,
    include_documents INTEGER DEFAULT 1,
    auto_click_text TEXT DEFAULT '',
    trigger_text TEXT DEFAULT '',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rules_chat ON rules(chat_id);
CREATE TABLE IF NOT EXISTS viral_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT DEFAULT '',
    reference_path TEXT NOT NULL,
    source_path TEXT NOT NULL,
    audio_mode TEXT DEFAULT 'source',
    max_duration REAL DEFAULT 0,
    status TEXT DEFAULT 'queued',
    progress REAL DEFAULT 0,
    segments_json TEXT DEFAULT '',
    message TEXT DEFAULT '',
    output_path TEXT DEFAULT '',
    error TEXT DEFAULT '',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ai_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    name TEXT DEFAULT '',
    reference_path TEXT DEFAULT '',
    source_path TEXT DEFAULT '',
    status TEXT DEFAULT 'queued',
    progress REAL DEFAULT 0,
    message TEXT DEFAULT '',
    output_path TEXT DEFAULT '',
    script_json TEXT DEFAULT '',
    spec_json TEXT DEFAULT '',
    error TEXT DEFAULT '',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS link_downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    source_page TEXT DEFAULT '',
    platform TEXT DEFAULT '',
    title TEXT DEFAULT '',
    kind TEXT DEFAULT 'video',
    file_name TEXT DEFAULT '',
    size INTEGER DEFAULT 0,
    downloaded_size INTEGER DEFAULT 0,
    status TEXT DEFAULT 'queued',
    local_path TEXT DEFAULT '',
    error TEXT DEFAULT '',
    mode TEXT DEFAULT 'http',
    format TEXT DEFAULT '',
    created_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
);
"""

DOWNLOAD_FIELDS = [
    "chat_id", "chat_title", "message_id", "file_id", "file_name", "size",
    "duration", "caption", "date", "kind", "status", "downloaded_size",
    "local_path", "error", "rule_id", "created_at", "updated_at",
]

AI_JOB_FIELDS = [
    "mode", "name", "reference_path", "source_path", "status", "progress", "message",
    "output_path", "script_json", "spec_json", "error", "created_at", "updated_at",
]

VIRAL_FIELDS = [
    "name", "reference_path", "source_path", "audio_mode", "max_duration", "status", "progress",
    "segments_json", "message", "output_path", "error", "created_at", "updated_at",
]

LINK_FIELDS = [
    "url", "source_page", "platform", "title", "kind", "file_name", "size",
    "downloaded_size", "status", "local_path", "error", "mode", "format",
    "created_at", "updated_at",
]

RULE_FIELDS = [
    "chat_id", "chat_title", "name", "enabled", "keywords", "exclude_keywords",
    "min_size_mb", "max_size_mb", "min_duration", "max_duration",
    "include_documents", "auto_click_text", "trigger_text", "created_at", "updated_at",
]


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        c = self._conn()
        try:
            c.executescript(SCHEMA)
            cols = {row[1] for row in c.execute("PRAGMA table_info(link_downloads)")}
            if "mode" not in cols:
                c.execute("ALTER TABLE link_downloads ADD COLUMN mode TEXT DEFAULT 'http'")
            if "format" not in cols:
                c.execute("ALTER TABLE link_downloads ADD COLUMN format TEXT DEFAULT ''")
            vcols = {row[1] for row in c.execute("PRAGMA table_info(viral_jobs)")}
            if "message" not in vcols:
                c.execute("ALTER TABLE viral_jobs ADD COLUMN message TEXT DEFAULT ''")
            if "max_duration" not in vcols:
                c.execute("ALTER TABLE viral_jobs ADD COLUMN max_duration REAL DEFAULT 0")
            c.commit()
        finally:
            c.close()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    # ---------- downloads ----------
    def add_download(self, data):
        now = int(time.time())
        data = dict(data)
        data.setdefault("status", "queued")
        data.setdefault("created_at", now)
        data["updated_at"] = now
        cols = [f for f in DOWNLOAD_FIELDS if f in data]
        sql = f"INSERT INTO downloads ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, [data[k] for k in cols])
                c.commit()
                rid = cur.lastrowid
            except sqlite3.IntegrityError:
                c.rollback()
                row = c.execute(
                    "SELECT id FROM downloads WHERE chat_id=? AND message_id=? AND file_id=?",
                    (data.get("chat_id"), data.get("message_id"), data.get("file_id")),
                ).fetchone()
                rid = row["id"] if row else None
            finally:
                c.close()
        return rid

    def get_download(self, rid):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute("SELECT * FROM downloads WHERE id=?", (rid,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def find_download(self, chat_id, message_id, file_id):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute(
                    "SELECT * FROM downloads WHERE chat_id=? AND message_id=? AND file_id=?",
                    (chat_id, message_id, file_id),
                ).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def update_download(self, rid, **fields):
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = [k for k in fields if k in DOWNLOAD_FIELDS]
        sql = f"UPDATE downloads SET {','.join(k + '=?' for k in cols)} WHERE id=?"
        with self.lock:
            c = self._conn()
            try:
                c.execute(sql, [fields[k] for k in cols] + [rid])
                c.commit()
            finally:
                c.close()

    def list_downloads(self, limit=300):
        with self.lock:
            c = self._conn()
            try:
                rows = c.execute(
                    "SELECT * FROM downloads ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                c.close()

    def reset_interrupted(self):
        """服务重启时，把上次中断的下载标记为 failed，便于用户重试。"""
        with self.lock:
            c = self._conn()
            try:
                c.execute(
                    "UPDATE downloads SET status='failed', error='服务重启导致中断，可点击重试', updated_at=? "
                    "WHERE status IN ('queued','downloading')",
                    (int(time.time()),),
                )
                c.commit()
            finally:
                c.close()

    def delete_download(self, rid):
        with self.lock:
            c = self._conn()
            try:
                c.execute("DELETE FROM downloads WHERE id=?", (rid,))
                c.commit()
            finally:
                c.close()

    # ---------- rules ----------
    def add_rule(self, data):
        now = int(time.time())
        data = dict(data)
        data.setdefault("created_at", now)
        data["updated_at"] = now
        cols = [f for f in RULE_FIELDS if f in data]
        sql = f"INSERT INTO rules ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, [data[k] for k in cols])
                c.commit()
                return cur.lastrowid
            finally:
                c.close()

    def get_rule(self, rid):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute("SELECT * FROM rules WHERE id=?", (rid,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def update_rule(self, rid, **fields):
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = [k for k in fields if k in RULE_FIELDS]
        sql = f"UPDATE rules SET {','.join(k + '=?' for k in cols)} WHERE id=?"
        with self.lock:
            c = self._conn()
            try:
                c.execute(sql, [fields[k] for k in cols] + [rid])
                c.commit()
            finally:
                c.close()

    def delete_rule(self, rid):
        with self.lock:
            c = self._conn()
            try:
                c.execute("DELETE FROM rules WHERE id=?", (rid,))
                c.commit()
            finally:
                c.close()

    def list_rules(self, chat_id=None, enabled_only=False):
        sql = "SELECT * FROM rules"
        cond = []
        args = []
        if chat_id is not None:
            cond.append("chat_id=?")
            args.append(int(chat_id))
        if enabled_only:
            cond.append("enabled=1")
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY id DESC"
        with self.lock:
            c = self._conn()
            try:
                rows = c.execute(sql, args).fetchall()
                return [dict(r) for r in rows]
            finally:
                c.close()

    # ---------- link downloads ----------
    def add_link_download(self, data):
        now = int(time.time())
        data = dict(data)
        data.setdefault("status", "queued")
        data.setdefault("created_at", now)
        data["updated_at"] = now
        cols = [f for f in LINK_FIELDS if f in data]
        sql = f"INSERT INTO link_downloads ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, [data[k] for k in cols])
                c.commit()
                return cur.lastrowid
            finally:
                c.close()

    def get_link_download(self, rid):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute("SELECT * FROM link_downloads WHERE id=?", (rid,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def find_link_download(self, url, kind=None, fmt=None):
        sql = "SELECT * FROM link_downloads WHERE url=?"
        args = [url]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if fmt:
            sql += " AND format=?"
            args.append(fmt)
        sql += " ORDER BY id DESC LIMIT 1"
        with self.lock:
            c = self._conn()
            try:
                row = c.execute(sql, args).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def update_link_download(self, rid, **fields):
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = [k for k in fields if k in LINK_FIELDS]
        sql = f"UPDATE link_downloads SET {','.join(k + '=?' for k in cols)} WHERE id=?"
        with self.lock:
            c = self._conn()
            try:
                c.execute(sql, [fields[k] for k in cols] + [rid])
                c.commit()
            finally:
                c.close()

    def list_link_downloads(self, limit=200):
        with self.lock:
            c = self._conn()
            try:
                rows = c.execute(
                    "SELECT * FROM link_downloads ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                c.close()

    def reset_interrupted_links(self):
        with self.lock:
            c = self._conn()
            try:
                c.execute(
                    "UPDATE link_downloads SET status='failed', error='服务重启导致中断，可点击重试', updated_at=? "
                    "WHERE status IN ('queued','downloading')",
                    (int(time.time()),),
                )
                c.commit()
            finally:
                c.close()

    def delete_link_download(self, rid):
        with self.lock:
            c = self._conn()
            try:
                c.execute("DELETE FROM link_downloads WHERE id=?", (rid,))
                c.commit()
            finally:
                c.close()

    # ---------- ai pipeline jobs ----------
    def add_ai_job(self, data):
        now = int(time.time())
        data = dict(data)
        data.setdefault("status", "queued")
        data.setdefault("created_at", now)
        data["updated_at"] = now
        cols = [f for f in AI_JOB_FIELDS if f in data]
        sql = f"INSERT INTO ai_jobs ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, [data[k] for k in cols])
                c.commit()
                return cur.lastrowid
            finally:
                c.close()

    def get_ai_job(self, rid):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute("SELECT * FROM ai_jobs WHERE id=?", (rid,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def update_ai_job(self, rid, **fields):
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = [k for k in fields if k in AI_JOB_FIELDS]
        sql = f"UPDATE ai_jobs SET {','.join(k + '=?' for k in cols)} WHERE id=?"
        with self.lock:
            c = self._conn()
            try:
                c.execute(sql, [fields[k] for k in cols] + [rid])
                c.commit()
            finally:
                c.close()

    def list_ai_jobs(self, limit=100):
        with self.lock:
            c = self._conn()
            try:
                rows = c.execute("SELECT * FROM ai_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
                return [dict(r) for r in rows]
            finally:
                c.close()

    def delete_ai_job(self, rid):
        with self.lock:
            c = self._conn()
            try:
                c.execute("DELETE FROM ai_jobs WHERE id=?", (rid,))
                c.commit()
            finally:
                c.close()

    def reset_interrupted_ai_jobs(self):
        with self.lock:
            c = self._conn()
            try:
                c.execute(
                    "UPDATE ai_jobs SET status='failed', error='服务重启导致中断，可点击重试', message='已中断', updated_at=? "
                    "WHERE status IN ('queued','running')",
                    (int(time.time()),),
                )
                c.commit()
            finally:
                c.close()

    # ---------- viral jobs ----------
    def add_viral_job(self, data):
        now = int(time.time())
        data = dict(data)
        data.setdefault("status", "queued")
        data.setdefault("created_at", now)
        data["updated_at"] = now
        cols = [f for f in VIRAL_FIELDS if f in data]
        sql = f"INSERT INTO viral_jobs ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
        with self.lock:
            c = self._conn()
            try:
                cur = c.execute(sql, [data[k] for k in cols])
                c.commit()
                return cur.lastrowid
            finally:
                c.close()

    def get_viral_job(self, rid):
        with self.lock:
            c = self._conn()
            try:
                row = c.execute("SELECT * FROM viral_jobs WHERE id=?", (rid,)).fetchone()
                return dict(row) if row else None
            finally:
                c.close()

    def update_viral_job(self, rid, **fields):
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = [k for k in fields if k in VIRAL_FIELDS]
        sql = f"UPDATE viral_jobs SET {','.join(k + '=?' for k in cols)} WHERE id=?"
        with self.lock:
            c = self._conn()
            try:
                c.execute(sql, [fields[k] for k in cols] + [rid])
                c.commit()
            finally:
                c.close()

    def list_viral_jobs(self, limit=100):
        with self.lock:
            c = self._conn()
            try:
                rows = c.execute("SELECT * FROM viral_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
                return [dict(r) for r in rows]
            finally:
                c.close()

    def delete_viral_job(self, rid):
        with self.lock:
            c = self._conn()
            try:
                c.execute("DELETE FROM viral_jobs WHERE id=?", (rid,))
                c.commit()
            finally:
                c.close()

    def reset_interrupted_viral(self):
        with self.lock:
            c = self._conn()
            try:
                c.execute(
                    "UPDATE viral_jobs SET status='failed', error='服务重启导致中断，可重新提交', updated_at=? "
                    "WHERE status IN ('queued','running')",
                    (int(time.time()),),
                )
                c.commit()
            finally:
                c.close()

    def counts(self):
        with self.lock:
            c = self._conn()
            try:
                d = c.execute("SELECT COUNT(*) n FROM downloads").fetchone()["n"]
                r = c.execute("SELECT COUNT(*) n FROM rules").fetchone()["n"]
                return {"downloads": d, "rules": r}
            finally:
                c.close()
