"""AI 流水线配置与任务管理（控制台侧，运行在 tg-video-downloader venv）"""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

NARRATOAI_DIR = "/data/apps/narratoai"
NARRATOAI_PY = os.path.join(NARRATOAI_DIR, ".venv", "bin", "python")
NARRATOAI_CONFIG_TOML = os.path.join(NARRATOAI_DIR, "config.toml")

DEFAULT_AI_CONFIG = {
    "llm_base_url": "",
    "llm_api_key": "",
    "llm_model": "",
    "llm_vision_model": "",
    "tts_provider": "openai",
    "tts_base_url": "",
    "tts_api_key": "",
    "tts_model": "tts-1",
    "tts_voice": "alloy",
    "tts_speed": 1.0,
    "asr_model": "small",
    "asr_language": "zh",
    "subtitle_font_size": 38,
    "subtitle_fill": "#ffffff",
    "subtitle_stroke": "#000000",
    "subtitle_box": True,
    "subtitle_y_pos": "bottom",
    "transition": "fade",
    "aspect": "source",
    "fit": "cover",
}


class AIConfigStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def load(self):
        d = dict(DEFAULT_AI_CONFIG)
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for k in d:
                    if k in saved:
                        d[k] = saved[k]
        except Exception:
            pass
        return d

    def save(self, patch):
        with self.lock:
            cur = self.load()
            for k, v in patch.items():
                if k in DEFAULT_AI_CONFIG and v is not None:
                    cur[k] = v
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            return cur

    def sync_narratoai(self):
        cfg = self.load()
        snippet = (
            "import sys, json, os, toml; p=sys.argv[1]; d=json.loads(sys.argv[2]); "
            "t=toml.load(p); app=t.setdefault('app', {}); "
            "app.update({'vision_llm_provider':'openai','text_llm_provider':'openai'}); "
            "[app.__setitem__(k, d[k]) for k in ('llm_api_key',) if False]; "
            "setattr_src=None; "
            "app['vision_openai_api_key']=d['llm_api_key']; app['text_openai_api_key']=d['llm_api_key']; "
            "app['vision_openai_base_url']=d['llm_base_url']; app['text_openai_base_url']=d['llm_base_url']; "
            "app['text_openai_model_name']=d['llm_model'] or app.get('text_openai_model_name',''); "
            "app['vision_openai_model_name']=d['llm_vision_model'] or d['llm_model'] or app.get('vision_openai_model_name',''); "
            "open(p,'w').write(toml.dumps(t)); os.chmod(p, 0o600); print('synced')"
        )
        payload = json.dumps({
            "llm_api_key": cfg.get("llm_api_key") or "",
            "llm_base_url": cfg.get("llm_base_url") or "",
            "llm_model": cfg.get("llm_model") or "",
            "llm_vision_model": cfg.get("llm_vision_model") or "",
        }, ensure_ascii=False)
        if not cfg.get("llm_api_key") and not cfg.get("llm_base_url"):
            return False, "LLM 未配置，跳过同步 NarratoAI"
        r = subprocess.run([NARRATOAI_PY, "-c", snippet, NARRATOAI_CONFIG_TOML, payload],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout or r.stderr or "").strip()[:200]


def openai_endpoint(base_url, suffix):
    b = (base_url or "").strip().rstrip("/")
    if not b:
        return ""
    if b.endswith(suffix):
        return b
    return b + suffix


def test_llm_connection(cfg):
    url = openai_endpoint(cfg.get("llm_base_url"), "/chat/completions")
    key = cfg.get("llm_api_key") or ""
    model = cfg.get("llm_model") or cfg.get("llm_vision_model") or ""
    if not url or not key:
        return {"ok": False, "error": "请先填写 LLM Base URL 和 API Key"}
    if not model:
        return {"ok": False, "error": "请填写模型名（文本或视觉模型）"}
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "Reply with just OK"}],
        "max_tokens": 5,
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "OpenAI/Python 1.58.1",
    })
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            data = json.loads(r.read().decode("utf-8"))
        msg = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return {"ok": True, "message": f"LLM 连接成功（模型 {model} 返回: {msg[:30]}）"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}"}
    except Exception as e:
        return {"ok": False, "error": f"连接失败: {e}"}


def test_tts_connection(cfg):
    provider = cfg.get("tts_provider") or "openai"
    _tts_base = (cfg.get("tts_base_url") or "").strip()
    if provider == "openai" and ("voice.cn-beijing.volces.com" in _tts_base or "/api/v3/text-to-speech" in _tts_base):
        provider = "doubaotts"
    if provider == "doubaotts":
        import base64
        import uuid
        base = (cfg.get("tts_base_url") or "https://voice.cn-beijing.volces.com").strip().rstrip("/")
        if not base.startswith("http"):
            base = "https://" + base
        voice = (cfg.get("tts_voice") or "multi_male_taocheng_v3_uranus_bigtts").strip()
        if not re.match(r"^[A-Za-z0-9_\-]+$", voice):
            voice = "multi_male_taocheng_v3_uranus_bigtts"
        if "/text-to-speech/" in base and base.endswith("/streaming"):
            url = base.replace("{voice_id}", voice)
        elif base.endswith("/api/v3"):
            url = f"{base}/text-to-speech/{voice}/streaming"
        else:
            url = f"{base}/api/v3/text-to-speech/{voice}/streaming"
        key = (cfg.get("tts_api_key") or "").strip()
        if not key:
            return {"ok": False, "error": "请填写豆包语音 TTS API Key（X-Api-Key）"}
        body = json.dumps({
            "text": "配音测试",
            "model_id": (cfg.get("tts_model") or "doubao-seed-tts-3.0").strip().lower(),
            "enable_subtitle": True,
            "output_format": {"format": "mp3", "sample_rate": 24000},
            "voice_settings": {"speed": 1.0, "volume": 1.0, "pitch": 0},
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "X-Api-Key": key, "Content-Type": "application/json", "X-Request-Id": str(uuid.uuid4()),
        })
        try:
            total = 0
            with urllib.request.urlopen(req, timeout=40) as r:
                for raw_line in r:
                    line = raw_line.decode("utf-8", "ignore").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("event") == "audio" and ev.get("audio"):
                        total += len(base64.b64decode(ev["audio"]))
                    elif ev.get("event") == "error":
                        err = ev.get("error") or {}
                        return {"ok": False, "error": f"豆包 TTS 错误: {err.get('code')} - {err.get('message')}"}
                    elif ev.get("event") == "final":
                        break
            if total < 100:
                return {"ok": False, "error": "豆包 TTS 返回空音频"}
            return {"ok": True, "message": f"豆包语音 TTS 3.0 连接成功（收到 {total} 字节音频）"}
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}"}
        except Exception as e:
            return {"ok": False, "error": f"连接失败: {e}"}

    if provider == "edge_tts":
        out = os.path.join(tempfile.gettempdir(), f"edge_tts_test_{int(time.time())}.mp3")
        code = f"import asyncio, edge_tts; asyncio.run(edge_tts.Communicate('配音测试成功', voice={json.dumps(cfg.get('tts_voice') or 'zh-CN-XiaoyiNeural')}).save({json.dumps(out)}))"
        r = subprocess.run([NARRATOAI_PY, "-c", code], capture_output=True, text=True, timeout=35)
        size = os.path.getsize(out) if os.path.exists(out) else 0
        if os.path.exists(out):
            try:
                os.remove(out)
            except OSError:
                pass
        if r.returncode == 0 and size > 200:
            return {"ok": True, "message": f"Edge-TTS 可用（生成 {size} 字节音频）"}
        return {"ok": False, "error": "Edge-TTS 失败（本 VPS 可能被微软 403 风控，建议选 OpenAI 兼容 TTS）: " + (r.stderr or "")[-200:]}

    base = (cfg.get("tts_base_url") or cfg.get("llm_base_url") or "").strip()
    key = (cfg.get("tts_api_key") or cfg.get("llm_api_key") or "").strip()
    url = openai_endpoint(base, "/audio/speech")
    if not url or not key:
        return {"ok": False, "error": "请填写 TTS Base URL 和 API Key（或留空 Base/Key 复用 LLM 的）"}
    body = json.dumps({
        "model": cfg.get("tts_model") or "tts-1",
        "voice": cfg.get("tts_voice") or "alloy",
        "input": "配音测试",
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "OpenAI/Python 1.58.1",
    })
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            raw = r.read()
            ct = r.headers.get("Content-Type") or ""
        if len(raw) < 100 or raw[:1] == b"{":
            return {"ok": False, "error": "返回内容不像音频: " + raw[:150].decode("utf-8", "ignore")}
        return {"ok": True, "message": f"TTS 连接成功（收到 {len(raw)} 字节音频，类型 {ct}）"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')[:200]}"}
    except Exception as e:
        return {"ok": False, "error": f"连接失败: {e}"}


class AIPipelineManager:
    def __init__(self, store, config_store, base_dir, output_dir):
        self.store = store
        self.config_store = config_store
        self.base_dir = base_dir
        self.work_root = os.path.join(base_dir, "data", "ai_jobs")
        self.output_dir = output_dir
        os.makedirs(self.work_root, exist_ok=True)
        os.makedirs(self.output_dir, exist_ok=True)
        self.queue = []
        self.cond = threading.Condition()
        self.proc = None
        self.current_id = None
        self.stop_flag = False
        self.worker_script = os.path.join(base_dir, "ai_worker.py")
        self.thread = threading.Thread(target=self._loop, daemon=True, name="ai-pipeline-loop")
        self.thread.start()

    def enqueue(self, spec):
        name = (spec.get("name") or "").strip() or (spec.get("mode") + "_" + str(int(time.time())))
        rid = self.store.add_ai_job({
            "mode": spec["mode"], "name": name,
            "reference_path": spec.get("reference_path") or "",
            "source_path": spec.get("source_path") or "",
            "status": "queued", "progress": 0, "message": "排队中",
        })
        work_dir = os.path.join(self.work_root, f"job_{rid}")
        os.makedirs(work_dir, exist_ok=True)
        spec = dict(spec)
        spec.update({
            "job_id": rid, "name": name, "work_dir": work_dir,
            "output_dir": self.output_dir, "ai_cfg": self.config_store.load(),
        })
        spec_path = os.path.join(work_dir, "spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False, indent=2)
        self.store.update_ai_job(rid, spec_json=json.dumps(spec, ensure_ascii=False))
        with self.cond:
            self.queue.append(rid)
            self.cond.notify_all()
        return rid

    def retry(self, rid):
        rec = self.store.get_ai_job(rid)
        if not rec:
            return None
        if rec["status"] in ("queued", "running"):
            return rec
        try:
            spec = json.loads(rec.get("spec_json") or "{}")
        except Exception:
            return None
        if not spec:
            return None
        old_out = rec.get("output_path") or ""
        if old_out and os.path.isfile(old_out) and os.path.realpath(old_out).startswith(os.path.realpath(self.output_dir)):
            try:
                os.remove(old_out)
            except OSError:
                pass
        spec["ai_cfg"] = self.config_store.load()
        work_dir = os.path.join(self.work_root, f"job_{rid}")
        os.makedirs(work_dir, exist_ok=True)
        with open(os.path.join(work_dir, "spec.json"), "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False, indent=2)
        st_file = os.path.join(work_dir, "status.json")
        if os.path.exists(st_file):
            try:
                os.remove(st_file)
            except OSError:
                pass
        self.store.update_ai_job(rid, status="queued", progress=0, message="重新排队", error="", output_path="")
        with self.cond:
            self.queue.append(rid)
            self.cond.notify_all()
        return self.store.get_ai_job(rid)

    def delete(self, rid, delete_file=True):
        self.store.get_ai_job(rid)
        rec = self.store.get_ai_job(rid)
        if not rec:
            return
        if self.current_id == rid and self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            with self.cond:
                try:
                    self.queue.remove(rid)
                except ValueError:
                    pass
        if delete_file:
            op = rec.get("output_path") or ""
            if op and os.path.realpath(op).startswith(os.path.realpath(self.output_dir)) and os.path.isfile(op):
                try:
                    os.remove(op)
                except OSError:
                    pass
            wdir = os.path.join(self.work_root, f"job_{rid}")
            if os.path.isdir(wdir):
                shutil.rmtree(wdir, ignore_errors=True)
        self.store.delete_ai_job(rid)

    def shutdown(self):
        self.stop_flag = True
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                time.sleep(1)
                if self.proc.poll() is None:
                    os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                pass

    def _read_status(self, work_dir):
        p = os.path.join(work_dir, "status.json")
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _loop(self):
        while not self.stop_flag:
            with self.cond:
                while not self.queue and not self.stop_flag:
                    self.cond.wait(timeout=1.0)
                if self.stop_flag:
                    return
                rid = self.queue.pop(0)
            rec = self.store.get_ai_job(rid)
            if not rec or rec["status"] != "queued":
                continue
            work_dir = os.path.join(self.work_root, f"job_{rid}")
            os.makedirs(work_dir, exist_ok=True)
            old_status = os.path.join(work_dir, "status.json")
            if os.path.exists(old_status):
                try:
                    os.remove(old_status)
                except OSError:
                    pass
            spec_path = os.path.join(work_dir, "spec.json")
            log_path = os.path.join(work_dir, "worker.log")
            self.store.update_ai_job(rid, status="running", progress=0.5, message="启动 worker…", error="")
            logf = open(log_path, "ab")
            try:
                self.proc = subprocess.Popen(
                    [NARRATOAI_PY, self.worker_script, spec_path],
                    cwd=self.base_dir, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                )
                self.current_id = rid
                last_sig = None
                while self.proc.poll() is None:
                    time.sleep(1.5)
                    st = self._read_status(work_dir)
                    sig = (st.get("progress"), st.get("message"), st.get("status"))
                    if sig != last_sig:
                        last_sig = sig
                        if st.get("status") == "failed":
                            self.store.update_ai_job(rid, status="failed", progress=st.get("progress") or 0,
                                                     message=st.get("message") or "失败", error=st.get("error") or "")
                        else:
                            self.store.update_ai_job(rid, progress=st.get("progress", 0), message=st.get("message") or "", error="")
                rc = self.proc.returncode
                st = self._read_status(work_dir)
                if st.get("status") == "done" and st.get("output_path") and os.path.isfile(st["output_path"]):
                    self.store.update_ai_job(
                        rid, status="done", progress=100, message=st.get("message") or "完成",
                        output_path=st["output_path"], script_json=json.dumps(st.get("segments") or [], ensure_ascii=False),
                        error="",
                    )
                else:
                    err = st.get("error") or ""
                    if not err:
                        try:
                            with open(log_path, "rb") as lf:
                                lf.seek(max(0, os.path.getsize(log_path) - 4000))
                                tail = lf.read().decode("utf-8", "ignore")
                            lines = [l.strip() for l in tail.splitlines() if "Traceback" not in l and not l.strip().startswith("File ")]
                            err = " | ".join(lines[-6:])[-400:] or f"worker 异常退出 (rc={rc})"
                        except Exception:
                            err = f"worker 异常退出 (rc={rc})"
                    self.store.update_ai_job(rid, status="failed", message="执行失败", error=err)
            except Exception as e:
                self.store.update_ai_job(rid, status="failed", message="异常", error=str(e))
            finally:
                logf.close()
                self.proc = None
                self.current_id = None
