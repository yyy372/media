"""TG 视频下载控制台：HTTP 服务 + TDLib 集成 + 规则自动追新"""

import base64
import hashlib
import http.client
import mimetypes
import select
import socket
import hmac
import io
import json
import os
import queue
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import segno

from downloads import DownloadManager
from link_downloads import LinkDownloadManager
from rules import find_inline_callback, match_rule, media_item
from store import Store
from tdlib_client import TdlibClient, TdlibError
from ytdlp_parse import parse_with_ytdlp
from viral_replicator import ViralManager, probe as ffprobe_video
from media_trim import trim_video_clip, convert_web_compatible
from chat_view import format_chat_message
from ai_pipeline import AIPipelineManager, AIConfigStore, test_llm_connection, test_tts_connection

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("TGVD_DATA_DIR", os.path.join(BASE_DIR, "data"))
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "state.db")
DOWNLOAD_DIR = os.environ.get("TGVD_DOWNLOAD_DIR", "/data/downloads/tg-videos")
LINK_DOWNLOAD_DIR = os.environ.get("TGVD_LINK_DOWNLOAD_DIR", "/data/downloads/galaxy")
UPLOAD_DIR = os.environ.get("TGVD_UPLOAD_DIR", "/data/downloads/uploads")
GALAXY_API_BASE = os.environ.get("TGVD_GALAXY_API", "https://downloader-api.bhwa233.com").rstrip("/")
VIRAL_DIR = os.environ.get("TGVD_VIRAL_DIR", "/data/downloads/viral")
AI_OUTPUT_DIR = os.environ.get("TGVD_AI_OUTPUT_DIR", "/data/downloads/ai")
NARRATOAI_DIR = os.environ.get("TGVD_NARRATOAI_DIR", "/data/apps/narratoai")
NARRATOAI_VIDEOS_DIR = os.path.join(NARRATOAI_DIR, "resource", "videos")
NARRATOAI_TASKS_DIR = os.path.join(NARRATOAI_DIR, "storage", "tasks")
HYPIT_DIR = os.environ.get("TGVD_HYPIT_DIR", "/data/apps/hypit")
HYPIT_PROJECTS_DIR = os.path.join(HYPIT_DIR, "projects")
HYPIT_BIN = os.path.join(HYPIT_DIR, "node_modules", ".bin", "hypit")
PROXY_PREFIXES = {"/narratoai": ("127.0.0.1", 8501)}
MEDIA_ROOTS = [DOWNLOAD_DIR, LINK_DOWNLOAD_DIR, UPLOAD_DIR, VIRAL_DIR, AI_OUTPUT_DIR, HYPIT_PROJECTS_DIR, NARRATOAI_VIDEOS_DIR, NARRATOAI_TASKS_DIR]
GALAXY_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120 Safari/537.36")
STATIC_DIR = os.path.join(BASE_DIR, "static")
LIB_PATH = os.environ.get("TGVD_TDLIB_LIB", "/data/apps/tdlib/install/lib/libtdjson.so")
HOST = os.environ.get("TGVD_HOST", "0.0.0.0")
PORT = int(os.environ.get("TGVD_PORT", "18899"))

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(AI_OUTPUT_DIR, exist_ok=True)

ACCESS_PATH = os.path.join(DATA_DIR, "access.json")


def load_access():
    try:
        with open(ACCESS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if d.get("username") and d.get("password"):
            return d
    except Exception:
        pass
    d = {"username": "admin", "password": secrets.token_urlsafe(12)}
    tmp = ACCESS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ACCESS_PATH)
    return d


def save_access(d):
    tmp = ACCESS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ACCESS_PATH)


ACCESS = load_access()


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_PATH)


CFG = load_config()
STORE = Store(DB_PATH)
STORE.reset_interrupted()
STORE.reset_interrupted_links()
STORE.reset_interrupted_viral()
TD = TdlibClient(LIB_PATH, DATA_DIR, CFG.get("api_id"), CFG.get("api_hash"))
DM = DownloadManager(TD, STORE, DOWNLOAD_DIR)
LDM = LinkDownloadManager(STORE, LINK_DOWNLOAD_DIR, cookie_file=os.path.join(DATA_DIR, "cookies.txt"))
VIRAL = ViralManager(STORE, VIRAL_DIR)
STORE.reset_interrupted_ai_jobs()
AI_CFG_STORE = AIConfigStore(os.path.join(DATA_DIR, "ai_config.json"))
AIP = AIPipelineManager(STORE, AI_CFG_STORE, BASE_DIR, AI_OUTPUT_DIR)
MEDIA_DUR_CACHE = {}
HYPIT_LOCK = threading.Lock()
HYPIT_STATE_LOCK = threading.Lock()

CLICKED = set()
CLICK_LOCK = threading.Lock()


# ---------------- rule engine ----------------

def handle_message_rules(msg, source="live"):
    chat_id = msg.get("chat_id")
    if not chat_id:
        return []
    chat = TD.get_chat_cached(chat_id)
    is_channel = bool(chat and chat.get("kind") == "channel")
    if msg.get("is_outgoing") and not is_channel:
        return []
    rules = STORE.list_rules(chat_id=chat_id, enabled_only=True)
    if not rules:
        return []
    title = (chat or {}).get("title") or ""
    media = media_item(msg, title)
    enqueued = []
    for rule in rules:
        if rule.get("auto_click_text"):
            data = find_inline_callback(msg, rule["auto_click_text"])
            if data:
                key = (chat_id, msg.get("id"), data)
                with CLICK_LOCK:
                    first = key not in CLICKED
                    if first:
                        CLICKED.add(key)
                if first:
                    try:
                        TD.click_callback(chat_id, msg.get("id"), data)
                    except Exception as e:
                        print(f"[rules] click callback failed: {e}", flush=True)
        if media and match_rule(rule, media):
            res = DM.enqueue(media, rule_id=rule["id"])
            enqueued.append({"rule_id": rule["id"], "rule_name": rule.get("name"), **res})
            break
    return enqueued


def on_new_message(msg):
    try:
        handle_message_rules(msg, "live")
    except Exception as e:
        print(f"[rules] live handle error: {e}\n{traceback.format_exc()}", flush=True)


def on_file_update(file_obj):
    try:
        DM.on_file_update(file_obj)
    except Exception as e:
        print(f"[downloads] on_file_update error: {e}", flush=True)


TD.message_callback = on_new_message
TD.file_callback = on_file_update


# ---------------- helpers ----------------

def parse_rule_body(body):
    data = {}
    if "chat_id" in body:
        data["chat_id"] = int(body["chat_id"])
    for k in ("chat_title", "name", "keywords", "exclude_keywords", "auto_click_text", "trigger_text"):
        if k in body:
            data[k] = str(body.get(k) or "").strip()
    if "enabled" in body:
        data["enabled"] = 1 if body.get("enabled") else 0
    if "include_documents" in body:
        data["include_documents"] = 1 if body.get("include_documents") else 0
    for k in ("min_size_mb", "max_size_mb"):
        if k in body:
            try:
                data[k] = max(0.0, float(body.get(k) or 0))
            except (TypeError, ValueError):
                data[k] = 0.0
    for k in ("min_duration", "max_duration"):
        if k in body:
            try:
                data[k] = max(0, int(float(body.get(k) or 0)))
            except (TypeError, ValueError):
                data[k] = 0
    return data


def normalize_download_item(it):
    chat_id = int(it["chat_id"])
    message_id = int(it["message_id"])
    file_id = int(it["file_id"])
    title = it.get("chat_title") or ""
    if not title:
        chat = TD.get_chat_cached(chat_id)
        if chat:
            title = chat.get("title") or ""
    return {
        "chat_id": chat_id,
        "chat_title": title,
        "message_id": message_id,
        "file_id": file_id,
        "file_name": it.get("file_name") or "",
        "size": int(it.get("size") or 0),
        "duration": int(it.get("duration") or 0),
        "caption": it.get("caption") or "",
        "date": int(it.get("date") or 0),
        "kind": it.get("kind") or "video",
    }


def galaxy_parse(url):
    q = urllib.parse.urlencode({"url": url})
    req = urllib.request.Request(
        f"{GALAXY_API_BASE}/api/parse?{q}",
        headers={"User-Agent": GALAXY_UA, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            body = r.read().decode("utf-8", "replace")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"success": False, "error": f"解析服务返回 HTTP {e.code}"}
    except Exception as e:
        raise RuntimeError(f"解析服务请求失败: {e}")


def safe_delete_file(path, roots):
    if not path:
        return False
    rp = os.path.realpath(path)
    allowed = False
    root_paths = []
    for root in roots:
        rr = os.path.realpath(root)
        root_paths.append(rr)
        try:
            if rp != rr and os.path.commonpath([rp, rr]) == rr:
                allowed = True
        except ValueError:
            pass
    if not allowed:
        raise ValueError("拒绝删除下载目录之外的文件")
    if not os.path.isfile(rp):
        return False
    os.remove(rp)
    parent = os.path.dirname(rp)
    try:
        if parent not in root_paths and os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
    except OSError:
        pass
    return True


def safe_media_path(path, roots=None):
    roots = roots or MEDIA_ROOTS
    if not path:
        return None
    rp = os.path.realpath(path)
    for root in roots:
        rr = os.path.realpath(root)
        try:
            if rp == rr or os.path.commonpath([rp, rr]) == rr:
                return rp
        except ValueError:
            pass
    return None


def media_url(path):
    return "/api/media/stream?path=" + urllib.parse.quote(path, safe="")


# ----- 网页可看版（H.264）后台转码队列（单并发串行，避免吃满 4 核 CPU）-----
WEB_CONV_JOBS = {}
WEB_CONV_ORDER = []
WEB_CONV_QUEUE = queue.Queue()
WEB_CONV_LOCK = threading.Lock()
WEB_CONV_WORKER_STARTED = False


def _web_conv_worker():
    while True:
        jid = WEB_CONV_QUEUE.get()
        job = WEB_CONV_JOBS.get(jid)
        if not job:
            continue
        job.update({"status": "running", "progress": 1.0, "message": "开始转码…", "updated": int(time.time())})
        try:
            def on_prog(pct):
                job["progress"] = round(float(pct), 1)
                job["message"] = f"正在转码为 {job['resolution_label']} H.264：{job['progress']:.1f}%"
                job["updated"] = int(time.time())

            res = convert_web_compatible(
                job["src_path"], UPLOAD_DIR, resolution=job["resolution"],
                name=job["name"], progress_cb=on_prog, timeout=7200,
            )
            res["url"] = media_url(res["path"])
            job.update({"status": "done", "progress": 100.0,
                        "message": f"已完成：{res['name']}", "result": res, "error": "",
                        "updated": int(time.time())})
        except Exception as e:
            job.update({"status": "failed", "message": "转码失败", "error": str(e)[:400],
                        "updated": int(time.time())})


def enqueue_web_convert(src_path, resolution, name=""):
    label_map = {"2160p": "4K", "1080p": "1080P", "720p": "720P", "480p": "480P"}
    with WEB_CONV_LOCK:
        global WEB_CONV_WORKER_STARTED
        if not WEB_CONV_WORKER_STARTED:
            threading.Thread(target=_web_conv_worker, daemon=True, name="web-convert-worker").start()
            WEB_CONV_WORKER_STARTED = True
        running_same = [j for j in WEB_CONV_JOBS.values()
                        if j["status"] in ("queued", "running") and j["src_path"] == src_path and j["resolution"] == resolution]
        if running_same:
            return running_same[0]
        jid = int(time.time() * 1000)
        pos = max(j["id"] for j in WEB_CONV_JOBS.values()) + 1 if WEB_CONV_JOBS else 1
        job = {
            "id": pos, "key": jid, "src_path": src_path,
            "src_name": os.path.basename(src_path),
            "resolution": resolution, "resolution_label": label_map.get(resolution, resolution),
            "name": (name or "").strip(),
            "status": "queued", "progress": 0.0, "message": "排队等待转码…",
            "result": None, "error": "", "created_at": int(time.time()), "updated": int(time.time()),
        }
        WEB_CONV_JOBS[pos] = job
        WEB_CONV_ORDER.append(pos)
        # 内存里最多保留最近 30 条记录
        while len(WEB_CONV_ORDER) > 30:
            old_id = WEB_CONV_ORDER.pop(0)
            WEB_CONV_JOBS.pop(old_id, None)
        WEB_CONV_QUEUE.put(pos)
        return job


def list_web_converts():
    with WEB_CONV_LOCK:
        jobs = list(WEB_CONV_JOBS.values())
        jobs.sort(key=lambda j: -j["created_at"])
        return [{k: v for k, v in j.items() if k != "key"} for j in jobs]


def list_media_files():
    exts = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".ts", ".m4v", ".flv"}
    items = []
    seen = set()
    for root in (DOWNLOAD_DIR, LINK_DOWNLOAD_DIR, UPLOAD_DIR, VIRAL_DIR, AI_OUTPUT_DIR, NARRATOAI_TASKS_DIR):
        if not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in exts:
                    continue
                fp = os.path.realpath(os.path.join(dirpath, fn))
                if fp in seen:
                    continue
                seen.add(fp)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if st.st_size < 1024:
                    continue
                dur = 0.0
                key = (fp, st.st_mtime, st.st_size)
                if key in MEDIA_DUR_CACHE:
                    dur = MEDIA_DUR_CACHE[key]
                else:
                    try:
                        dur = ffprobe_video(fp)["duration"]
                    except Exception:
                        dur = 0.0
                    MEDIA_DUR_CACHE[key] = dur
                if fp.startswith(os.path.realpath(AI_OUTPUT_DIR)):
                    source = "ai"
                elif fp.startswith(os.path.realpath(VIRAL_DIR)):
                    source = "viral"
                elif fp.startswith(os.path.realpath(UPLOAD_DIR)):
                    source = "upload"
                elif fp.startswith(os.path.realpath(DOWNLOAD_DIR)):
                    source = "tg"
                elif fp.startswith(os.path.realpath(NARRATOAI_TASKS_DIR)):
                    source = "narratoai"
                else:
                    source = "galaxy"
                items.append({
                    "path": fp,
                    "name": fn,
                    "dir": os.path.basename(dirpath),
                    "source": source,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                    "duration": round(dur, 1),
                    "url": media_url(fp),
                })
    items.sort(key=lambda x: -x["mtime"])
    return items


def hypit_state_path(proj_dir):
    return os.path.join(proj_dir, ".console_state.json")


def read_hypit_state(proj_dir):
    try:
        with open(hypit_state_path(proj_dir), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_hypit_state(proj_dir, state):
    tmp = hypit_state_path(proj_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, hypit_state_path(proj_dir))


def hypit_runtime_template():
    return {
        "format": "hypit.runtime-local@1",
        "dataRoot": ".hypit/runtimes/local",
        "credentials": {"local": {"use": "@hypit/credential-store-local"}},
        "endpoints": {
            "hypihub.default": {
                "use": "@hypit/provider-hypihub",
                "config": {"baseUrl": "https://hypit.ai", "apiKey": {"store": "local", "key": "hypihub.oauth"}},
            },
            "media.local": {"use": "@hypit/media-local"},
            "html.local": {
                "use": "@hypit/provider-html-local",
                "config": {
                    "ffmpegPath": "/usr/bin/ffmpeg",
                    "ffprobePath": "/usr/bin/ffprobe",
                    "browserGpu": "software",
                    "workers": 1,
                    "maxPendingFrameBytes": 33554432,
                    "maxDecodedSourceBytes": 134217728,
                    "artifactStagingConcurrency": 1,
                },
            },
        },
    }


def create_hypit_project(name, source_path=None):
    slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", (name or "").strip())[:50].strip("_")
    if not slug:
        slug = "project_" + str(int(time.time()))
    proj_dir = os.path.join(HYPIT_PROJECTS_DIR, slug)
    if os.path.exists(proj_dir) and os.path.isfile(os.path.join(proj_dir, "main.svml")):
        slug = f"{slug}_{int(time.time()) % 100000}"
        proj_dir = os.path.join(HYPIT_PROJECTS_DIR, slug)
    os.makedirs(os.path.join(proj_dir, "assets"), exist_ok=True)
    os.makedirs(os.path.join(proj_dir, "output"), exist_ok=True)
    # link input media
    if source_path:
        rp = safe_media_path(source_path)
        if not rp:
            raise ValueError("源视频路径不在允许的目录内")
        target = os.path.join(proj_dir, "assets", "input.mp4")
        if os.path.lexists(target):
            os.remove(target)
        try:
            os.link(rp, target)
        except OSError:
            import shutil
            shutil.copy2(rp, target)
    # runtime profile
    with open(os.path.join(proj_dir, "hypit.runtime.json"), "w", encoding="utf-8") as f:
        json.dump(hypit_runtime_template(), f, ensure_ascii=False, indent=2)
    os.makedirs(os.path.join(proj_dir, ".hypit"), exist_ok=True)
    with open(os.path.join(proj_dir, ".hypit", "runtime"), "w", encoding="utf-8") as f:
        f.write("hypit.runtime.json\n")
    with open(os.path.join(proj_dir, "style.svs"), "w", encoding="utf-8") as f:
        f.write('<?svml using="@hypit/recipe@1"?>\n<sheet version="1">\n  film.main { background: #0f172a; }\n</sheet>\n')
    with open(os.path.join(proj_dir, "main.svml"), "w", encoding="utf-8") as f:
        f.write("""<?svml using="@hypit/markup@1"?>
<svml>
  <import as="asset" from="@hypit/media@1"/>
  <import as="mediaop" from="@hypit/media-operations@1"/>
  <import as="time" from="@hypit/timeline-author@1"/>
  <import as="space" from="@hypit/spatial@1"/>
  <import as="visual" from="@hypit/visual-track@1"/>
  <import as="film" from="@hypit/film@1"/>
  <import as="html" from="@hypit/html-video@1"/>
  <import as="style" source="./style.svs"/>

  <asset:Video id="clip-src" src="./assets/input.mp4"/>
  <time:Clock id="clock" frame-rate="30"/>
  <mediaop:Normalize id="clip-media" source={clip-src} video="primary-moving" audio="none" span-authority="video" clock={clock}/>
  <time:Timeline id="timeline" clock={clock} end="5s"/>
  <space:Canvas id="canvas" width="720" height="1280"/>
  <space:Frame id="full-frame" within={canvas.bounds} left="0%" top="0%" right="100%" bottom="100%"/>
  <visual:Track id="picture" timeline={timeline.timeline}>
    <visual:Clip id="main-clip" media={clip-media.media} during={timeline.window} frame={full-frame} z="0" fit="cover"/>
  </visual:Track>
  <film:Film id="main" canvas={canvas.canvas} timeline={timeline.timeline} appearance={style.film.main}>
    <film:Track source={picture.visual}/>
  </film:Film>
  <html:Video id="final" composition={main.composition} timeline={timeline.timeline}/>
</svml>
""")
    with open(os.path.join(proj_dir, "build.svrun"), "w", encoding="utf-8") as f:
        f.write('<?svml using="@hypit/markup/run@1"?>\n\n<svrun version="1">\n  <author source="./main.svml"/>\n  <target output="final.video"/>\n</svrun>\n')
    # ensure project node_modules link to workspace
    nm = os.path.join(proj_dir, "node_modules")
    if not os.path.lexists(nm):
        try:
            os.symlink(os.path.join(HYPIT_DIR, "node_modules"), nm)
        except OSError:
            pass
    state = {"status": "ready", "name": slug, "output": "", "build_id": "", "error": "", "updated": int(time.time())}
    write_hypit_state(proj_dir, state)
    return slug, proj_dir


def run_hypit_build(slug):
    proj_dir = os.path.join(HYPIT_PROJECTS_DIR, slug)
    log_path = os.path.join(proj_dir, "console_build.log")
    tmp_dir = os.path.join("/data/tmp/hypit_tmp", f"proj_{slug}_{os.getpid()}")
    with HYPIT_LOCK:
        state = read_hypit_state(proj_dir)
        state.update({"status": "building", "error": "", "updated": int(time.time())})
        write_hypit_state(proj_dir, state)
        os.makedirs(tmp_dir, exist_ok=True)
        env = dict(os.environ, TMPDIR=tmp_dir, TMP=tmp_dir, TEMP=tmp_dir)
        try:
            with open(log_path, "w", encoding="utf-8") as logf:
                logf.write("[console] hypit runtime up\n")
                rup = subprocess.run(
                    ["nice", "-n", "10", HYPIT_BIN, "runtime", "up", "--project", proj_dir],
                    cwd=proj_dir, capture_output=True, text=True, timeout=180, env=env,
                )
                logf.write(rup.stdout or "")
                logf.write(rup.stderr or "")
                build_id = ""
                last_err = ""
                for attempt in range(1, 5):
                    logf.write(f"[console] hypit build start (attempt {attempt})\n")
                    r = subprocess.run(
                        ["nice", "-n", "10", HYPIT_BIN, "build", "./build.svrun", "--project", proj_dir, "--follow", "--json"],
                        cwd=proj_dir, capture_output=True, text=True, timeout=900, env=env,
                    )
                    logf.write(r.stdout or "")
                    logf.write(r.stderr or "")
                    text = (r.stdout or "").strip()
                    obj = None
                    try:
                        idx = text.find("{")
                        while idx != -1:
                            try:
                                cand = json.loads(text[idx:])
                                if isinstance(cand, dict) and (cand.get("build") or {}).get("id"):
                                    obj = cand
                                    break
                            except Exception:
                                pass
                            idx = text.find("{", idx + 1)
                    except Exception:
                        obj = None
                    if r.returncode == 0 and obj and (obj.get("build") or {}).get("work", {}).get("outcome") == "complete":
                        build_id = obj["build"]["id"]
                        break
                    if obj:
                        last_err = str((obj.get("build") or {}).get("failure") or obj.get("error") or "")[:400]
                    else:
                        last_err = (r.stderr or r.stdout or "hypit build failed")[-400:]
                    logf.write(f"[console] build attempt {attempt} failed: {last_err}\n")
                    if attempt < 2:
                        time.sleep(2)
                if not build_id:
                    raise RuntimeError(last_err or "hypit build failed")
                out_dir = os.path.join(proj_dir, "output")
                os.makedirs(out_dir, exist_ok=True)
                out_path = os.path.join(out_dir, "result.mp4")
                r2 = subprocess.run(
                    ["nice", "-n", "10", HYPIT_BIN, "get", build_id, "--output", "final.video", "--to", out_path, "--project", proj_dir],
                    cwd=proj_dir, capture_output=True, text=True, timeout=300, env=env,
                )
                logf.write(r2.stdout or "")
                logf.write(r2.stderr or "")
                if r2.returncode != 0 or not os.path.isfile(out_path):
                    raise RuntimeError((r2.stderr or r2.stdout or "hypit get failed")[-300:])
                state.update({"status": "done", "build_id": build_id, "output": out_path,
                              "output_url": media_url(out_path), "error": "", "updated": int(time.time())})
                write_hypit_state(proj_dir, state)
        except Exception as e:
            state.update({"status": "failed", "error": str(e)[:500], "updated": int(time.time())})
            write_hypit_state(proj_dir, state)
        finally:
            import shutil as _shutil
            _shutil.rmtree(tmp_dir, ignore_errors=True)


def list_hypit_projects():
    out = []
    if not os.path.isdir(HYPIT_PROJECTS_DIR):
        return out
    for name in sorted(os.listdir(HYPIT_PROJECTS_DIR)):
        proj_dir = os.path.join(HYPIT_PROJECTS_DIR, name)
        if not os.path.isdir(proj_dir):
            continue
        st = read_hypit_state(proj_dir)
        out_path = st.get("output") or ""
        if out_path and not os.path.isfile(out_path):
            out_path = ""
        has_input = os.path.isfile(os.path.join(proj_dir, "assets", "input.mp4"))
        out.append({
            "name": name,
            "path": proj_dir,
            "has_input": has_input,
            "status": st.get("status") or ("done" if out_path else "ready"),
            "build_id": st.get("build_id") or "",
            "error": st.get("error") or "",
            "output": out_path,
            "output_url": media_url(out_path) if out_path else "",
            "updated": st.get("updated") or 0,
        })
    return out


def status_payload():
    with TD.lock:
        auth_state = TD.auth_state
        auth_info = dict(TD.auth_info)
        me = dict(TD.me) if TD.me else None
        chats_loaded = TD.chats_loaded
        chats_loading = TD.chats_loading
        chats_error = TD.chats_error
        connection = TD.connection_state
    return {
        "auth_state": auth_state,
        "auth_info": auth_info,
        "configured": bool(CFG.get("api_id") and CFG.get("api_hash")),
        "api_id": CFG.get("api_id"),
        "me": me,
        "chats_loaded": chats_loaded,
        "chats_loading": chats_loading,
        "chats_error": chats_error,
        "connection": connection,
        "download_dir": DOWNLOAD_DIR,
        "counts": STORE.counts(),
        "td_version": TD.get_version(),
    }


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "TGVideoConsole/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ----- low level -----
    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel):
        rel = rel.lstrip("/")
        if ".." in rel or rel.startswith("/"):
            self._send_json(400, {"error": "bad path"})
            return
        path = os.path.join(STATIC_DIR, rel)
        if not os.path.isfile(path):
            self._send_json(404, {"error": "not found"})
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _path_and_query(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        return path, parse_qs(u.query)

    # ----- auth -----
    def _check_basic_auth(self):
        hdr = self.headers.get("Authorization") or ""
        if hdr.startswith("Basic "):
            try:
                decoded = base64.b64decode(hdr[6:].strip()).decode("utf-8")
            except Exception:
                decoded = ""
            user, _, pwd = decoded.partition(":")
            if hmac.compare_digest(user, ACCESS.get("username", "")) and hmac.compare_digest(pwd, ACCESS.get("password", "")):
                return True
        body = b"Authentication required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="TG Video Console", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    # ----- proxy (NarratoAI Streamlit etc.) -----
    def _maybe_proxy(self, method):
        path, _ = self._path_and_query()
        for prefix, (host, port) in PROXY_PREFIXES.items():
            if path == prefix or path.startswith(prefix + "/"):
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    self._proxy_ws(host, port, self.path)
                else:
                    self._proxy_http(method, host, port, self.path)
                return True
        return False

    def _proxy_http(self, method, host, port, path):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length else None
        headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("host", "connection", "upgrade", "keep-alive", "proxy-connection", "transfer-encoding", "accept-encoding"):
                continue
            headers[k] = v
        headers["Host"] = f"{host}:{port}"
        headers["Accept-Encoding"] = "identity"
        try:
            conn = http.client.HTTPConnection(host, port, timeout=300)
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception as e:
            self._send_json(502, {"error": f"代理连接失败: {e}"})
            return
        try:
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                    continue
                self.send_header(k, v)
            cl = resp.getheader("Content-Length")
            if cl is not None:
                self.send_header("Content-Length", cl)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            reader = getattr(resp, "read1", resp.read)
            while True:
                chunk = reader(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _proxy_ws(self, host, port, path):
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except Exception as e:
            self.send_error(502, f"proxy connect failed: {e}")
            return
        lines = [f"GET {path} HTTP/1.1"]
        for k, v in self.headers.items():
            if k.lower() == "host":
                lines.append(f"Host: {host}:{port}")
            else:
                lines.append(f"{k}: {v}")
        try:
            upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace"))
        except Exception:
            upstream.close()
            return
        client = self.connection
        client.setblocking(False)
        upstream.setblocking(False)
        socks = [client, upstream]
        try:
            while True:
                r, _, _ = select.select(socks, [], [], 120)
                if not r:
                    break
                for sock in r:
                    try:
                        data = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    except Exception:
                        return
                    if not data:
                        return
                    other = upstream if sock is client else client
                    try:
                        other.sendall(data)
                    except Exception:
                        return
        finally:
            try:
                upstream.close()
            except Exception:
                pass
            self.close_connection = True

    def _serve_file(self, fp, download=False):
        if not os.path.isfile(fp):
            self._send_json(404, {"error": "文件不存在"})
            return
        size = os.path.getsize(fp)
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        range_hdr = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if range_hdr and range_hdr.startswith("bytes="):
            try:
                spec = range_hdr[6:].split(",")[0].strip()
                a, b = spec.split("-", 1)
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
                    end = size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            except Exception:
                start, end, status = 0, size - 1, 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            fn = os.path.basename(fp)
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(fn))
        self.end_headers()
        try:
            with open(fp, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            pass

    # ----- dispatch -----
    def do_GET(self):
        if not self._check_basic_auth():
            return
        if self._maybe_proxy("GET"):
            return
        try:
            self._handle_get()
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"error": str(e)})

    def do_POST(self):
        if not self._check_basic_auth():
            return
        if self._maybe_proxy("POST"):
            return
        try:
            self._handle_post()
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"error": str(e)})

    def do_PUT(self):
        if not self._check_basic_auth():
            return
        if self._maybe_proxy("PUT"):
            return
        try:
            self._handle_put()
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"error": str(e)})

    def do_DELETE(self):
        if not self._check_basic_auth():
            return
        if self._maybe_proxy("DELETE"):
            return
        try:
            self._handle_delete()
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"error": str(e)})

    # ----- GET -----
    def _handle_get(self):
        path, qs = self._path_and_query()
        if path == "/":
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/status":
            self._send_json(200, status_payload())
            return
        if path == "/api/qr.svg":
            with TD.lock:
                link = TD.auth_info.get("link") if TD.auth_state == "authorizationStateWaitOtherDeviceConfirmation" else None
            if not link:
                self._send_json(404, {"error": "当前没有扫码登录链接"})
                return
            qr = segno.make(link, error="m")
            buf = io.BytesIO()
            qr.save(buf, kind="svg", scale=6, border=2)
            body = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/chats":
            if qs.get("refresh", ["0"])[0] in ("1", "true"):
                TD.load_chats_async()
            with TD.lock:
                loaded = TD.chats_loaded
                loading = TD.chats_loading
                err = TD.chats_error
            self._send_json(200, {
                "chats": TD.list_chats(),
                "loaded": loaded,
                "loading": loading,
                "error": err,
            })
            return
        m = re.match(r"^/api/chats/(-?\d+)$", path)
        if m:
            chat = TD.get_chat_cached(int(m.group(1)))
            if not chat:
                self._send_json(404, {"error": "chat not found"})
            else:
                self._send_json(200, {"chat": chat})
            return
        m = re.match(r"^/api/chats/(-?\d+)/videos$", path)
        if m:
            chat_id = int(m.group(1))
            before_id = int(qs.get("before_id", ["0"])[0] or 0)
            include_docs = qs.get("include_docs", ["1"])[0] not in ("0", "false")
            try:
                res = TD.get_chat_videos(chat_id, before_id=before_id, include_documents=include_docs)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, res)
            return
        m = re.match(r"^/api/chats/(-?\d+)/messages$", path)
        if m:
            chat_id = int(m.group(1))
            before_id = int(qs.get("before_id", ["0"])[0] or 0)
            limit = int(qs.get("limit", ["30"])[0] or 30)
            try:
                msgs = TD.get_chat_messages_page(chat_id, before_id=before_id, limit=limit)
                title = (TD.get_chat_cached(chat_id) or {}).get("title") or ""
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            items = [it for it in (format_chat_message(x, title) for x in msgs) if it]
            has_more = bool(len(items) >= limit and items)
            self._send_json(200, {
                "items": items,
                "has_more": has_more,
                "next_before_id": items[0]["message_id"] if has_more else 0,
            })
            return
        m = re.match(r"^/api/chats/(-?\d+)/search$", path)
        if m:
            chat_id = int(m.group(1))
            query = (qs.get("q", [""])[0] or "").strip()
            if not query:
                self._send_json(400, {"error": "搜索关键词不能为空"})
                return
            before_id = int(qs.get("before_id", ["0"])[0] or 0)
            include_docs = qs.get("include_docs", ["1"])[0] not in ("0", "false")
            try:
                res = TD.search_chat_videos(chat_id, query, before_id=before_id, include_documents=include_docs)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, res)
            return
        if path == "/api/media/list":
            self._send_json(200, {"items": list_media_files(), "roots": [DOWNLOAD_DIR, LINK_DOWNLOAD_DIR, UPLOAD_DIR, VIRAL_DIR]})
            return
        if path == "/api/media/web_converts":
            self._send_json(200, {"items": list_web_converts()})
            return
        if path == "/api/media/stream":
            fp = safe_media_path(qs.get("path", [""])[0])
            if not fp:
                self._send_json(404, {"error": "文件不存在或不在允许目录内"})
                return
            self._serve_file(fp, download=qs.get("download", ["0"])[0] in ("1", "true"))
            return
        m = re.match(r"^/api/downloads/(\d+)/download$", path)
        if m:
            rec = STORE.get_download(int(m.group(1)))
            fp = (rec or {}).get("local_path") or ""
            if not fp or not os.path.isfile(fp):
                self._send_json(404, {"error": "视频文件不存在（可能已删除）"})
                return
            self._serve_file(fp, download=True)
            return
        m = re.match(r"^/api/link/downloads/(\d+)/download$", path)
        if m:
            rec = STORE.get_link_download(int(m.group(1)))
            fp = (rec or {}).get("local_path") or ""
            if not fp or not os.path.isfile(fp):
                self._send_json(404, {"error": "文件不存在（可能已删除）"})
                return
            self._serve_file(fp, download=True)
            return
        if path == "/api/ai/config":
            self._send_json(200, {"config": AI_CFG_STORE.load()})
            return
        if path == "/api/ai/jobs":
            items = STORE.list_ai_jobs()
            for it in items:
                op = it.get("output_path") or ""
                it["output_url"] = media_url(op) if op and os.path.isfile(op) else ""
            self._send_json(200, {"items": items, "dir": AI_OUTPUT_DIR})
            return
        if path == "/api/viral/jobs":
            items = STORE.list_viral_jobs()
            for it in items:
                it["output_url"] = media_url(it["output_path"]) if it.get("output_path") and os.path.isfile(it["output_path"]) else ""
            self._send_json(200, {"items": items, "dir": VIRAL_DIR})
            return
        if path == "/api/hypit/projects":
            self._send_json(200, {"items": list_hypit_projects(), "dir": HYPIT_PROJECTS_DIR})
            return
        m = re.match(r"^/api/hypit/projects/([^/]+)$", path)
        if m:
            name = urllib.parse.unquote(m.group(1))
            for p in list_hypit_projects():
                if p["name"] == name:
                    self._send_json(200, {"project": p})
                    return
            self._send_json(404, {"error": "项目不存在"})
            return
        if path == "/api/downloads":
            self._send_json(200, {"items": DM.snapshot(), "counts": STORE.counts()})
            return
        if path == "/api/link/downloads":
            self._send_json(200, {"items": LDM.snapshot()})
            return
        if path == "/api/rules":
            chat_id = qs.get("chat_id", [None])[0]
            rules = STORE.list_rules(chat_id=int(chat_id) if chat_id else None)
            self._send_json(200, {"rules": rules})
            return
        self._send_json(404, {"error": "not found"})

    # ----- POST -----
    def _handle_upload(self, qs):
        import shutil
        name = (qs.get("filename") or ["upload.mp4"])[0] or "upload.mp4"
        name = os.path.basename(name)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name).strip(" .")[:120] or "upload.mp4"
        if os.path.splitext(name)[1].lower() not in (".mp4", ".mkv", ".mov", ".webm", ".avi", ".ts", ".m4v"):
            name += ".mp4"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"error": "空文件或缺少 Content-Length"})
            return
        target = os.path.join(UPLOAD_DIR, name)
        if os.path.exists(target):
            base, ext = os.path.splitext(name)
            target = os.path.join(UPLOAD_DIR, f"{base}_{int(time.time())}{ext}")
        tmp = target + ".part"
        try:
            remaining = length
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                raise RuntimeError("上传未完整接收（连接中断）")
            os.replace(tmp, target)
        except Exception as e:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            self._send_json(400, {"error": f"保存上传失败: {e}"})
            return
        self._send_json(200, {"ok": True, "name": os.path.basename(target), "path": target})

    def _handle_post(self):
        path, qs = self._path_and_query()
        if path == "/api/media/upload":
            self._handle_upload(qs)
            return
        body = self._read_json()

        if path == "/api/media/to_web_h264":
            fp = safe_media_path(body.get("path") or "")
            if not fp or not os.path.isfile(fp):
                self._send_json(400, {"error": "源视频不存在"})
                return
            resolution = (body.get("resolution") or "1080p").strip()
            if resolution not in ("480p", "720p", "1080p", "2160p"):
                self._send_json(400, {"error": "resolution 需为 480p / 720p / 1080p / 2160p"})
                return
            job = enqueue_web_convert(fp, resolution, (body.get("name") or "").strip())
            self._send_json(200, {"ok": True, "job": {k: v for k, v in job.items() if k != "key"}})
            return

        if path == "/api/media/trim":
            fp = safe_media_path(body.get("path") or "")
            if not fp or not os.path.isfile(fp):
                self._send_json(400, {"error": "源视频不存在"})
                return
            try:
                start = float(body.get("start"))
                end = float(body.get("end"))
            except Exception:
                self._send_json(400, {"error": "起点/终点时间格式不正确"})
                return
            scale_mode = body.get("scale_mode") or "1080p"
            try:
                res = trim_video_clip(
                    fp, start, end, UPLOAD_DIR,
                    name=(body.get("name") or "").strip(),
                    scale_mode=scale_mode,
                    timeout=900,
                )
            except Exception as e:
                self._send_json(400, {"error": str(e)})
                return
            res["ok"] = True
            res["url"] = media_url(res["path"])
            res["source"] = "upload"
            self._send_json(200, res)
            return

        if path == "/api/media/to_narratoai":
            fp = safe_media_path(body.get("path") or "")
            if not fp or not os.path.isfile(fp):
                self._send_json(400, {"error": "源视频不存在"})
                return
            os.makedirs(NARRATOAI_VIDEOS_DIR, exist_ok=True)
            base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", os.path.basename(fp))[:120]
            target = os.path.join(NARRATOAI_VIDEOS_DIR, base)
            if not os.path.exists(target):
                try:
                    os.link(fp, target)
                except OSError:
                    import shutil
                    shutil.copy2(fp, target)
            self._send_json(200, {"ok": True, "name": base, "path": target})
            return

        if path == "/api/media/to_hypit":
            fp = safe_media_path(body.get("path") or "")
            if not fp or not os.path.isfile(fp):
                self._send_json(400, {"error": "源视频不存在"})
                return
            name = body.get("name") or os.path.splitext(os.path.basename(fp))[0]
            try:
                slug, proj_dir = create_hypit_project(name, fp)
            except Exception as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True, "name": slug, "path": proj_dir})
            return

        if path == "/api/ai/config":
            patch = body if isinstance(body, dict) else {}
            if "config" in patch and isinstance(patch["config"], dict):
                patch = patch["config"]
            clean = {}
            for k in patch:
                v = patch[k]
                if isinstance(v, str):
                    clean[k] = v.strip() if k not in ("llm_api_key", "tts_api_key") else v
                else:
                    clean[k] = v
            # 兼容旧页面：豆包地址却保存成 openai 引擎时自动纠正
            _base = str(clean.get("tts_base_url") or "").strip()
            if ("voice.cn-beijing.volces.com" in _base or "/api/v3/text-to-speech" in _base):
                if clean.get("tts_provider", "openai") in ("", "openai"):
                    clean["tts_provider"] = "doubaotts"
                _voice = str(clean.get("tts_voice") or "").strip()
                if _voice and not re.match(r"^[A-Za-z0-9_\-]+$", _voice):
                    clean["tts_voice"] = "multi_male_taocheng_v3_uranus_bigtts"
            cfg = AI_CFG_STORE.save(clean)
            synced, msg = AI_CFG_STORE.sync_narratoai()
            self._send_json(200, {"ok": True, "config": cfg, "narratoai_synced": synced, "narratoai_msg": msg})
            return

        if path == "/api/ai/test":
            target = body.get("target") or "llm"
            cfg = dict(AI_CFG_STORE.load())
            extra = body.get("config") or {}
            for k, v in extra.items():
                if v is not None and v != "":
                    cfg[k] = v
            if target == "tts":
                res = test_tts_connection(cfg)
            else:
                res = test_llm_connection(cfg)
            self._send_json(200, res)
            return

        if path == "/api/ai/jobs":
            mode = body.get("mode")
            if mode not in ("reference", "narratoai", "commentary"):
                self._send_json(400, {"error": "mode 需为 reference、narratoai 或 commentary"})
                return
            ref = safe_media_path(body.get("reference_path") or "") if body.get("reference_path") else ""
            src = safe_media_path(body.get("source_path") or "") if body.get("source_path") else ""
            if mode in ("reference", "commentary"):
                if not ref or not os.path.isfile(ref):
                    self._send_json(400, {"error": "请选择参考解说视频" if mode == "commentary" else "请选择参考爆款视频"})
                    return
            if not src or not os.path.isfile(src):
                self._send_json(400, {"error": "请选择原视频素材"})
                return
            sub = body.get("subtitle") or {}
            params = {
                "mode": mode,
                "name": (body.get("name") or "").strip(),
                "reference_path": ref or "",
                "source_path": src,
                "max_duration": max(0.0, float(body.get("max_duration") or 0)),
                "max_segments": min(60, max(2, int(body.get("max_segments") or 30))),
                "segment_count": min(30, max(1, int(body.get("segment_count") or 8))),
                "rewrite": bool(body.get("rewrite", mode != "commentary")),
                "custom_script": body.get("custom_script") or "",
                "ost_mode": body.get("ost_mode") if body.get("ost_mode") in ("all_narration", "intro_only") else "all_narration",
                "orig_segment_dur": max(2.0, min(3600.0, float(body.get("orig_segment_dur") or 60.0))),
                "prompt": body.get("prompt") or "",
                "voice_mix": body.get("voice_mix") if body.get("voice_mix") in ("voice_only", "mix") else "voice_only",
                "keep_original_sound": bool(body.get("keep_original_sound", False)),
                "bgm_enabled": bool(body.get("bgm_enabled", False)),
                "transition": body.get("transition") if body.get("transition") in ("fade", "none") else "fade",
                "aspect": body.get("aspect") if body.get("aspect") in ("source", "9:16", "16:9", "1:1") else "source",
                "fit": body.get("fit") if body.get("fit") in ("cover", "contain") else "cover",
                "resolution": body.get("resolution") if body.get("resolution") in ("720p", "1080p") else "720p",
                "subtitle": {
                    "enabled": bool(sub.get("enabled", True)),
                    "font_size": int(sub.get("font_size") or 38),
                    "fill": sub.get("fill") or "#ffffff",
                    "stroke": sub.get("stroke") or "#000000",
                    "box": bool(sub.get("box", True)),
                    "y_pos": sub.get("y_pos") if sub.get("y_pos") in ("top", "center", "bottom") else "bottom",
                    "mask_original": bool(sub.get("mask_original", False)),
                },
            }
            rid = AIP.enqueue(params)
            job = STORE.get_ai_job(rid)
            self._send_json(200, {"ok": True, "job": job})
            return

        m = re.match(r"^/api/ai/jobs/(\d+)/retry$", path)
        if m:
            job = AIP.retry(int(m.group(1)))
            if not job:
                self._send_json(404, {"error": "任务不存在"})
            else:
                job["output_url"] = media_url(job["output_path"]) if job.get("output_path") and os.path.isfile(job["output_path"]) else ""
                self._send_json(200, {"ok": True, "job": job})
            return

        if path == "/api/viral/jobs":
            ref = safe_media_path(body.get("reference_path") or "")
            src = safe_media_path(body.get("source_path") or "")
            if not ref or not os.path.isfile(ref):
                self._send_json(400, {"error": "参考视频不存在"})
                return
            if not src or not os.path.isfile(src):
                self._send_json(400, {"error": "原视频不存在"})
                return
            name = (body.get("name") or "").strip() or (os.path.splitext(os.path.basename(ref))[0] + "_复刻")
            audio_mode = body.get("audio_mode") if body.get("audio_mode") in ("source", "mute") else "source"
            try:
                max_dur = max(0.0, float(body.get("max_duration") or 0))
            except (TypeError, ValueError):
                max_dur = 0.0
            rid = VIRAL.enqueue({
                "name": name[:80], "reference_path": ref, "source_path": src,
                "audio_mode": audio_mode, "max_duration": max_dur, "status": "queued",
            })
            job = STORE.get_viral_job(rid)
            self._send_json(200, {"ok": True, "job": job})
            return

        m = re.match(r"^/api/viral/jobs/(\d+)/retry$", path)
        if m:
            job = VIRAL.retry(int(m.group(1)))
            if not job:
                self._send_json(404, {"error": "任务不存在"})
            else:
                self._send_json(200, {"ok": True, "job": job})
            return

        if path == "/api/hypit/projects":
            name = (body.get("name") or "").strip()
            fp = safe_media_path(body.get("path") or "")
            if not fp or not os.path.isfile(fp):
                self._send_json(400, {"error": "源视频不存在"})
                return
            try:
                slug, proj_dir = create_hypit_project(name or os.path.splitext(os.path.basename(fp))[0], fp)
            except Exception as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True, "name": slug, "path": proj_dir})
            return

        m = re.match(r"^/api/hypit/projects/([^/]+)/build$", path)
        if m:
            name = urllib.parse.unquote(m.group(1))
            proj_dir = os.path.join(HYPIT_PROJECTS_DIR, name)
            if not os.path.isdir(proj_dir):
                self._send_json(404, {"error": "项目不存在"})
                return
            st = read_hypit_state(proj_dir)
            if st.get("status") == "building":
                self._send_json(400, {"error": "项目正在构建中"})
                return
            threading.Thread(target=run_hypit_build, args=(name,), daemon=True, name=f"hypit-build-{name}").start()
            self._send_json(200, {"ok": True, "status": "building"})
            return

        if path == "/api/galaxy/parse":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(400, {"error": "请粘贴链接"})
                return
            try:
                payload = galaxy_parse(url)
            except Exception as e:
                self._send_json(502, {"success": False, "error": str(e)})
                return
            if not isinstance(payload, dict):
                payload = {"success": False, "error": "解析服务返回格式异常"}
            self._send_json(200, payload)
            return

        if path == "/api/ytdlp/parse":
            url = (body.get("url") or "").strip()
            if not url:
                self._send_json(400, {"error": "请粘贴链接"})
                return
            if not (url.startswith("http://") or url.startswith("https://")):
                self._send_json(400, {"error": "链接需要以 http:// 或 https:// 开头"})
                return
            try:
                payload = parse_with_ytdlp(url, cookie_file=os.path.join(DATA_DIR, "cookies.txt"))
            except Exception as e:
                self._send_json(502, {"success": False, "error": str(e)})
                return
            self._send_json(200, payload)
            return

        if path == "/api/link/downloads":
            items = body.get("items")
            if not isinstance(items, list) or not items:
                self._send_json(400, {"error": "items 不能为空"})
                return
            results = []
            for it in items:
                try:
                    norm = {
                        "url": (it.get("url") or "").strip(),
                        "source_page": (it.get("source_page") or "").strip(),
                        "platform": (it.get("platform") or "").strip(),
                        "title": (it.get("title") or "").strip(),
                        "kind": (it.get("kind") or "video").strip(),
                        "file_name": (it.get("file_name") or "").strip(),
                        "mode": (it.get("mode") or "http").strip(),
                        "format": (it.get("format") or "").strip(),
                    }
                    res = LDM.enqueue(norm)
                    results.append(res)
                except Exception as e:
                    results.append({"id": None, "status": "error", "error": str(e)})
            self._send_json(200, {"results": results})
            return

        m = re.match(r"^/api/link/downloads/(\d+)/retry$", path)
        if m:
            res = LDM.retry(int(m.group(1)))
            if not res:
                self._send_json(404, {"error": "记录不存在"})
            else:
                self._send_json(200, res)
            return

        if path == "/api/access/password":
            new_pw = (body.get("new_password") or "").strip()
            if len(new_pw) < 6:
                self._send_json(400, {"error": "新密码至少 6 位"})
                return
            if len(new_pw) > 128:
                self._send_json(400, {"error": "新密码太长啦"})
                return
            ACCESS["password"] = new_pw
            save_access(ACCESS)
            self._send_json(200, {"ok": True, "username": ACCESS.get("username", "admin")})
            return

        if path == "/api/config":
            api_id = body.get("api_id")
            api_hash = (body.get("api_hash") or "").strip()
            try:
                api_id_int = int(api_id)
            except (TypeError, ValueError):
                self._send_json(400, {"error": "api_id 必须是数字"})
                return
            if not api_hash and CFG.get("api_hash"):
                api_hash = CFG.get("api_hash")
            if api_id_int <= 0 or not api_hash:
                self._send_json(400, {"error": "api_id / api_hash 不能为空"})
                return
            CFG["api_id"] = api_id_int
            CFG["api_hash"] = api_hash
            save_config(CFG)
            TD.set_credentials(api_id_int, api_hash)
            self._send_json(200, {"ok": True, **status_payload()})
            return

        if path == "/api/auth/phone":
            phone = (body.get("phone_number") or "").strip()
            if not phone:
                self._send_json(400, {"error": "请输入手机号（带国家码，如 +86138...）"})
                return
            try:
                TD.send_phone(phone)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/auth/code":
            code = (body.get("code") or "").strip()
            if not code:
                self._send_json(400, {"error": "请输入验证码"})
                return
            try:
                TD.send_code(code)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/auth/password":
            pw = body.get("password") or ""
            if not pw:
                self._send_json(400, {"error": "请输入两步验证密码"})
                return
            try:
                TD.send_password(pw)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/auth/qr":
            try:
                TD.request_qr()
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/auth/phone_mode":
            with TD.lock:
                st = TD.auth_state
            if st == "authorizationStateReady":
                self._send_json(400, {"error": "已登录，如需切换请先退出登录"})
                return
            script = os.path.join(BASE_DIR, "reset_auth.sh")
            subprocess.Popen(
                ["/bin/bash", script],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._send_json(200, {"ok": True, "message": "正在重置登录状态并切回手机号登录"})
            return

        if path == "/api/auth/logout":
            try:
                TD.logout()
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/download":
            items = body.get("items")
            if not isinstance(items, list) or not items:
                self._send_json(400, {"error": "items 不能为空"})
                return
            results = []
            for it in items:
                try:
                    norm = normalize_download_item(it)
                    res = DM.enqueue(norm)
                    results.append({"message_id": norm["message_id"], **res})
                except Exception as e:
                    results.append({"message_id": it.get("message_id"), "status": "error", "error": str(e)})
            self._send_json(200, {"results": results})
            return

        m = re.match(r"^/api/downloads/(\d+)/retry$", path)
        if m:
            res = DM.retry(int(m.group(1)))
            if not res:
                self._send_json(404, {"error": "记录不存在"})
            else:
                self._send_json(200, res)
            return

        if path == "/api/rules":
            data = parse_rule_body(body)
            if not data.get("chat_id"):
                self._send_json(400, {"error": "缺少 chat_id"})
                return
            if not data.get("chat_title"):
                chat = TD.get_chat_cached(data["chat_id"])
                if chat:
                    data["chat_title"] = chat.get("title") or ""
            data.setdefault("enabled", 1)
            data.setdefault("include_documents", 1)
            rid = STORE.add_rule(data)
            rule = STORE.get_rule(rid)
            sent = None
            if body.get("send_trigger") and rule.get("trigger_text"):
                try:
                    TD.send_message(rule["chat_id"], rule["trigger_text"])
                    sent = True
                except Exception as e:
                    sent = f"发送触发消息失败: {e}"
            self._send_json(200, {"rule": rule, "trigger_sent": sent})
            return

        m = re.match(r"^/api/chats/(-?\d+)/send_message$", path)
        if m:
            chat_id = int(m.group(1))
            text = (body.get("text") or "").strip()
            if not text:
                self._send_json(400, {"error": "请输入要发送的内容"})
                return
            if len(text) > 4096:
                self._send_json(400, {"error": "消息太长啦（最多 4096 字）"})
                return
            try:
                TD.send_message(chat_id, text)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {"ok": True})
            return

        m = re.match(r"^/api/chats/(-?\d+)/click_button$", path)
        if m:
            chat_id = int(m.group(1))
            message_id = int(body.get("message_id") or 0)
            data = body.get("data") or ""
            if not message_id or not data:
                self._send_json(400, {"error": "缺少 message_id 或按钮 data"})
                return
            try:
                ans = TD.click_callback(chat_id, message_id, data) or {}
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            self._send_json(200, {
                "ok": True,
                "answer_text": ans.get("text") or "",
                "show_alert": bool(ans.get("show_alert")),
                "url": ans.get("url") or "",
            })
            return

        m = re.match(r"^/api/chats/(-?\d+)/check_recent$", path)
        if m:
            chat_id = int(m.group(1))
            limit = int(body.get("limit") or 50)
            try:
                messages = TD.get_recent_messages(chat_id, limit=limit)
            except TdlibError as e:
                self._send_json(400, {"error": str(e)})
                return
            matched = 0
            enqueued = []
            for msg in messages:
                res = handle_message_rules(msg, "check")
                if res:
                    matched += 1
                    enqueued.extend(res)
            self._send_json(200, {
                "scanned": len(messages),
                "matched": matched,
                "enqueued": enqueued,
            })
            return

        self._send_json(404, {"error": "not found"})

    # ----- PUT -----
    def _handle_put(self):
        path, _ = self._path_and_query()
        body = self._read_json()
        m = re.match(r"^/api/rules/(\d+)$", path)
        if m:
            rid = int(m.group(1))
            existing = STORE.get_rule(rid)
            if not existing:
                self._send_json(404, {"error": "规则不存在"})
                return
            data = parse_rule_body(body)
            if data:
                STORE.update_rule(rid, **data)
            rule = STORE.get_rule(rid)
            sent = None
            if body.get("send_trigger") and rule.get("trigger_text"):
                try:
                    TD.send_message(rule["chat_id"], rule["trigger_text"])
                    sent = True
                except Exception as e:
                    sent = f"发送触发消息失败: {e}"
            self._send_json(200, {"rule": rule, "trigger_sent": sent})
            return
        self._send_json(404, {"error": "not found"})

    # ----- DELETE -----
    def _handle_delete(self):
        path, qs = self._path_and_query()
        m = re.match(r"^/api/rules/(\d+)$", path)
        if m:
            STORE.delete_rule(int(m.group(1)))
            self._send_json(200, {"ok": True})
            return
        delete_file = qs.get("file", ["0"])[0] in ("1", "true", "yes")
        if path == "/api/media":
            rp = safe_media_path(qs.get("path", [""])[0])
            if not rp or not os.path.isfile(rp):
                self._send_json(404, {"error": "文件不存在或不在媒体库目录内"})
                return
            try:
                file_deleted = safe_delete_file(rp, MEDIA_ROOTS)
            except Exception as e:
                self._send_json(400, {"error": str(e)})
                return
            # 同步清理下载记录/链接下载记录里指向该文件的条目，避免留下失效记录
            cleaned = 0
            try:
                rp_real = os.path.realpath(rp)
                for r in STORE.list_downloads(limit=5000):
                    lp = r.get("local_path") or ""
                    if lp and os.path.realpath(lp) == rp_real:
                        STORE.delete_download(int(r["id"]))
                        cleaned += 1
                for r in STORE.list_link_downloads(limit=5000):
                    lp = r.get("local_path") or ""
                    if lp and os.path.realpath(lp) == rp_real:
                        STORE.delete_link_download(int(r["id"]))
                        cleaned += 1
            except Exception:
                pass
            self._send_json(200, {"ok": True, "file_deleted": file_deleted, "records_cleaned": cleaned})
            return
        m = re.match(r"^/api/downloads/(\d+)$", path)
        if m:
            rid = int(m.group(1))
            rec = STORE.get_download(rid)
            file_deleted = False
            file_error = None
            if delete_file and rec and rec.get("local_path"):
                try:
                    file_deleted = safe_delete_file(rec["local_path"], [DOWNLOAD_DIR])
                except Exception as e:
                    file_error = str(e)
            STORE.delete_download(rid)
            self._send_json(200, {"ok": True, "file_deleted": file_deleted, "file_error": file_error})
            return
        m = re.match(r"^/api/link/downloads/(\d+)$", path)
        if m:
            rid = int(m.group(1))
            rec = STORE.get_link_download(rid)
            file_deleted = False
            file_error = None
            if delete_file and rec and rec.get("local_path"):
                try:
                    file_deleted = safe_delete_file(rec["local_path"], [LINK_DOWNLOAD_DIR])
                except Exception as e:
                    file_error = str(e)
            STORE.delete_link_download(rid)
            self._send_json(200, {"ok": True, "file_deleted": file_deleted, "file_error": file_error})
            return
        m = re.match(r"^/api/ai/jobs/(\d+)$", path)
        if m:
            AIP.delete(int(m.group(1)), delete_file=True)
            self._send_json(200, {"ok": True})
            return
        m = re.match(r"^/api/viral/jobs/(\d+)$", path)
        if m:
            rid = int(m.group(1))
            rec = STORE.get_viral_job(rid)
            file_deleted = False
            file_error = None
            if delete_file and rec and rec.get("output_path"):
                try:
                    file_deleted = safe_delete_file(rec["output_path"], [VIRAL_DIR])
                except Exception as e:
                    file_error = str(e)
            STORE.delete_viral_job(rid)
            self._send_json(200, {"ok": True, "file_deleted": file_deleted, "file_error": file_error})
            return
        m = re.match(r"^/api/hypit/projects/([^/]+)$", path)
        if m:
            name = urllib.parse.unquote(m.group(1))
            proj_dir = os.path.join(HYPIT_PROJECTS_DIR, name)
            if not os.path.isdir(proj_dir):
                self._send_json(404, {"error": "项目不存在"})
                return
            import shutil
            shutil.rmtree(proj_dir, ignore_errors=True)
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"error": "not found"})


def main():
    print(f"[boot] data_dir={DATA_DIR} download_dir={DOWNLOAD_DIR} lib={LIB_PATH}", flush=True)
    TD.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[boot] listening on http://{HOST}:{PORT}", flush=True)

    def _shutdown(signum, frame):
        print("[boot] shutting down...", flush=True)
        try:
            AIP.shutdown()
        except Exception:
            pass
        try:
            TD.stop()
        except Exception:
            pass
        os._exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
