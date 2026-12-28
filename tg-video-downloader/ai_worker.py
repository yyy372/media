#!/usr/bin/env python3
"""AI 流水线 worker（使用 NarratoAI 的 Python 环境运行，便于直接调用 NarratoAI 内部任务与 ASR/TTS 库）。

模式：
- narratoai：视觉 LLM 看原片写文案（或用户直接粘贴文案） → 调 NarratoAI start_subclip_unified 无头引擎
             （TTS 配音 + 按配音裁原片 + 字幕样式/遮罩 + 合成）
- reference：本地 faster-whisper 提取参考片解说文案 → LLM 仿写（可选） → TTS AI 配音 →
             按配音时长在原片匹配对齐画面 → Hypit 精编（样式字幕/底色框/描边/配音轨/转场动效）渲染成片
"""

import asyncio
import base64
import gc
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

NARRATOAI_DIR = "/data/apps/narratoai"
TGVD_DIR = "/data/apps/tg-video-downloader"
HYPIT_DIR = "/data/apps/hypit"
HYPIT_BIN = os.path.join(HYPIT_DIR, "node_modules", ".bin", "hypit")
FONT_SRC = os.path.join(NARRATOAI_DIR, "resource", "fonts", "SourceHanSansCN-Regular.otf")
FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"

HYPIT_HTML_CONFIG = {
    "ffmpegPath": FFMPEG,
    "ffprobePath": FFPROBE,
    "browserGpu": "software",
    "workers": 1,
    "maxPendingFrameBytes": 33554432,       # 32 MB（原默认 256 MB）
    "maxDecodedSourceBytes": 134217728,     # 128 MB（原默认 1 GB）
    "artifactStagingConcurrency": 1,
}
HYPIT_BATCH_MAX_DUR = 15.0
HYPIT_BATCH_MAX_SEGS = 3

sys.path.insert(0, TGVD_DIR)


def load_spec(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class JobContext:
    def __init__(self, spec):
        self.spec = spec
        self.work_dir = spec["work_dir"]
        os.makedirs(self.work_dir, exist_ok=True)
        self.status_path = os.path.join(self.work_dir, "status.json")
        self.ai_cfg = spec.get("ai_cfg") or {}
        # 启动即重置 status.json，避免上次失败任务的 status/error 残留
        with open(self.status_path, "w", encoding="utf-8") as f:
            json.dump({"status": "running", "progress": 0, "message": "初始化…", "error": ""}, f, ensure_ascii=False)

    def status(self, progress=None, message=None, **extra):
        data = {}
        if os.path.exists(self.status_path):
            try:
                with open(self.status_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        if progress is not None:
            data["progress"] = round(float(progress), 1)
        if message is not None:
            data["message"] = message
        data.update(extra)
        data["status"] = extra.get("status", "running")
        data["error"] = extra.get("error", "")
        data["updated"] = int(time.time())
        tmp = self.status_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.status_path)
        return data


def ffprobe_duration(path):
    r = subprocess.run([
        FFPROBE, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", path,
    ], capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def ffprobe_video(path):
    r = subprocess.run([
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "json", path,
    ], capture_output=True, text=True, timeout=60)
    d = json.loads(r.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    return int(st.get("width") or 1280), int(st.get("height") or 720)


def has_audio(path):
    r = subprocess.run([
        FFPROBE, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", path,
    ], capture_output=True, text=True, timeout=30)
    return "audio" in (r.stdout or "")


def fmt_ts(sec):
    sec = max(0.0, float(sec))
    ms = int(round(sec * 1000))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def write_srt(path, text, dur):
    text = (text or "").strip()
    lines = [text[i:i + 22] for i in range(0, len(text), 22)] or [""]
    content = f"1\n00:00:00,000 --> {fmt_ts(max(0.2, dur))}\n" + "\n".join(lines) + "\n\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def parse_json_loose(text):
    if not text:
        raise ValueError("模型返回为空")
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    for a, b in (("[", "]"), ("{", "}")):
        i = s.find(a)
        j = s.rfind(b)
        if i != -1 and j > i:
            try:
                return json.loads(s[i:j + 1])
            except Exception:
                continue
    raise ValueError("无法从模型返回中解析 JSON: " + s[:200])


def openai_url(base_url, endpoint):
    b = (base_url or "").strip().rstrip("/")
    if not b:
        return ""
    if b.endswith(endpoint):
        return b
    if b.endswith("/chat/completions") and endpoint == "/chat/completions":
        return b
    return b + endpoint


def llm_chat(ai_cfg, messages, model=None, max_tokens=4096, temperature=0.8, timeout=180):
    url = openai_url(ai_cfg.get("llm_base_url") or "", "/chat/completions")
    key = ai_cfg.get("llm_api_key") or ""
    if not url or not key:
        raise RuntimeError("未配置 LLM Base URL 或 API Key（请在控制台「AI 接口配置」里填写）")
    body = {
        "model": model or ai_cfg.get("llm_model") or "gpt-4o-mini",
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
    }
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "OpenAI/Python 1.58.1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"LLM 接口返回 HTTP {e.code}: {detail}")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("LLM 接口没有返回 choices")
    return (choices[0].get("message") or {}).get("content") or ""


def tts_synth(ai_cfg, text, out_wav):
    """合成语音并统一转换为 44.1kHz 单声道 wav，返回实际时长秒。"""
    text = (text or "").strip()
    if not text:
        raise RuntimeError("配音文本为空")
    provider = ai_cfg.get("tts_provider") or "openai"
    _tts_base = (ai_cfg.get("tts_base_url") or "").strip()
    if provider == "openai" and ("voice.cn-beijing.volces.com" in _tts_base or "/api/v3/text-to-speech" in _tts_base):
        provider = "doubaotts"
    os.makedirs(os.path.dirname(out_wav), exist_ok=True)
    tmp_raw = out_wav + ".raw.mp3"

    if provider == "openai":
        base = (ai_cfg.get("tts_base_url") or ai_cfg.get("llm_base_url") or "").strip().rstrip("/")
        url = openai_url(base, "/audio/speech")
        key = ai_cfg.get("tts_api_key") or ai_cfg.get("llm_api_key") or ""
        if not url or not key:
            raise RuntimeError("未配置 TTS Base URL / API Key（请在「AI 接口配置」填写）")
        body = {
            "model": ai_cfg.get("tts_model") or "tts-1",
            "voice": ai_cfg.get("tts_voice") or "alloy",
            "input": text,
        }
        spd = ai_cfg.get("tts_speed")
        if spd:
            body["speed"] = float(spd)
        req = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": "OpenAI/Python 1.58.1"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                audio_bytes = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise RuntimeError(f"TTS 接口返回 HTTP {e.code}: {detail}")
        if not audio_bytes:
            raise RuntimeError("TTS 接口返回了空音频")
        with open(tmp_raw, "wb") as f:
            f.write(audio_bytes)
    elif provider == "doubaotts":
        import base64
        import uuid
        base = (ai_cfg.get("tts_base_url") or "https://voice.cn-beijing.volces.com").strip().rstrip("/")
        if not base.startswith("http"):
            base = "https://" + base
        voice = (ai_cfg.get("tts_voice") or "multi_male_taocheng_v3_uranus_bigtts").strip()
        if not re.match(r"^[A-Za-z0-9_\-]+$", voice):
            voice = "multi_male_taocheng_v3_uranus_bigtts"
        if "/text-to-speech/" in base and base.endswith("/streaming"):
            url = base.replace("{voice_id}", voice)
        elif base.endswith("/api/v3"):
            url = f"{base}/text-to-speech/{voice}/streaming"
        else:
            url = f"{base}/api/v3/text-to-speech/{voice}/streaming"
        key = (ai_cfg.get("tts_api_key") or "").strip()
        if not key:
            raise RuntimeError("未配置豆包语音 TTS API Key（X-Api-Key）")
        try:
            speed = float(max(0.5, min(2.0, float(ai_cfg.get("tts_speed") or 1.0))))
        except (TypeError, ValueError):
            speed = 1.0
        payload = {
            "text": text,
            "model_id": (ai_cfg.get("tts_model") or "doubao-seed-tts-3.0").strip().lower(),
            "enable_subtitle": True,
            "output_format": {"format": "mp3", "sample_rate": 24000},
            "voice_settings": {"speed": speed, "volume": 1.0, "pitch": 0},
        }
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "X-Api-Key": key, "Content-Type": "application/json",
                "X-Request-Id": str(uuid.uuid4()),
            },
            method="POST",
        )
        chunks = []
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                for raw_line in r:
                    line = raw_line.decode("utf-8", "ignore").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    et = event.get("event")
                    if et == "audio":
                        b64 = event.get("audio")
                        if b64:
                            try:
                                chunks.append(base64.b64decode(b64))
                            except Exception:
                                pass
                    elif et == "error":
                        err = event.get("error") or {}
                        raise RuntimeError(f"豆包 TTS 返回错误: {err.get('code')} - {err.get('message')}")
                    elif et == "final":
                        break
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")[:300]
            raise RuntimeError(f"TTS 接口返回 HTTP {e.code}: {detail}")
        if not chunks:
            raise RuntimeError("豆包 TTS 返回了空音频")
        with open(tmp_raw, "wb") as f:
            f.write(b"".join(chunks))
    elif provider == "edge_tts":
        import edge_tts
        voice = ai_cfg.get("tts_voice") or "zh-CN-XiaoyiNeural"
        rate_val = ai_cfg.get("tts_speed") or 1.0
        pct = int(round((float(rate_val) - 1.0) * 100))
        rate_str = f"{pct:+d}%"
        tmp_edge = out_wav + ".edge.mp3"
        asyncio.run(edge_tts.Communicate(text, voice=voice, rate=rate_str).save(tmp_edge))
        if not os.path.isfile(tmp_edge) or os.path.getsize(tmp_edge) < 100:
            raise RuntimeError("Edge-TTS 未生成音频（服务器 IP 可能被微软风控，建议改用 OpenAI 兼容 TTS 接口）")
        os.replace(tmp_edge, tmp_raw)
    else:
        raise RuntimeError(f"未知 TTS 引擎: {provider}")

    r = subprocess.run([
        FFMPEG, "-y", "-v", "error", "-i", tmp_raw,
        "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", out_wav,
    ], capture_output=True, text=True, timeout=120)
    try:
        os.remove(tmp_raw)
    except OSError:
        pass
    if r.returncode != 0 or not os.path.isfile(out_wav):
        raise RuntimeError("音频转码失败: " + (r.stderr or "")[:200])
    dur = ffprobe_duration(out_wav)
    if dur <= 0:
        raise RuntimeError("合成的音频时长为 0")
    return dur


def grab_keyframe_b64(video_path, t, work_dir):
    out = os.path.join(work_dir, f"kf_{int(t * 100)}_{len(os.listdir(work_dir))}.jpg")
    subprocess.run([
        FFMPEG, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", video_path,
        "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "3", out,
    ], capture_output=True, timeout=60)
    if os.path.isfile(out):
        with open(out, "rb") as f:
            return base64.b64encode(f.read()).decode()
    return ""


def build_narratoai_script_from_llm(spec, work_dir):
    ai_cfg = spec["ai_cfg"]
    video_path = spec["source_path"]
    src_dur = ffprobe_duration(video_path)
    eff_dur = min(src_dur, spec["max_duration"]) if spec.get("max_duration") else src_dur
    count = max(1, min(30, int(spec.get("segment_count") or 8)))

    # 抽取 scene 切点来辅助选镜头
    cuts = []
    try:
        r = subprocess.run([
            FFMPEG, "-hide_banner", "-i", video_path, "-an",
            "-vf", "select='gt(scene,0.25)',showinfo", "-f", "null", "-",
        ], capture_output=True, text=True, timeout=120)
        for line in (r.stderr or "").splitlines():
            m = re.search(r"pts_time:([0-9.]+)", line)
            if m:
                t = float(m.group(1))
                if 0.2 < t < eff_dur - 0.2:
                    cuts.append(t)
    except Exception:
        pass
    bounds = [0.0] + sorted(set(cuts)) + [eff_dur]
    scenes = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1) if bounds[i + 1] - bounds[i] >= 0.5]
    if not scenes:
        scenes = [(0.0, eff_dur)]
    # 均匀选出 count 个镜头
    selected = []
    if len(scenes) <= count:
        selected = scenes
    else:
        for k in range(count):
            idx = min(len(scenes) - 1, int(round(k * (len(scenes) - 1) / max(1, count - 1))))
            selected.append(scenes[idx])
        # 去重
        uniq = []
        for s in selected:
            if s not in uniq:
                uniq.append(s)
        selected = uniq

    content = [{
        "type": "text",
        "text": (
            f"你是爆款影视解说编剧。下面是从一部无水印原视频按时间顺序抽取的 {len(selected)} 个镜头截图，"
            "每个镜头标注了它在原片中的起止秒数。请为每个镜头写一段自然口语化的影视解说文案（每段约30~80字），"
            "可以串联剧情、制造悬念。用户补充提示：" + (spec.get("prompt") or "无") + "\n"
            "严格只返回 JSON 数组，不要多余文字，格式：[{\"start\": 起始秒数字, \"end\": 结束秒数字, \"narration\": \"解说文案\"}]，"
            "数组长度等于镜头数，start/end 必须在对应镜头区间内（可适当微调）。"
        ),
    }]
    for i, (s, e) in enumerate(selected):
        t = (s + e) / 2
        b64 = grab_keyframe_b64(video_path, t, work_dir)
        content.append({"type": "text", "text": f"镜头{i + 1}（原片 {s:.2f}s ~ {e:.2f}s）："})
        if b64:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    raw = llm_chat(ai_cfg, [{"role": "user", "content": content}],
                   model=ai_cfg.get("llm_vision_model") or ai_cfg.get("llm_model"),
                   max_tokens=4096, temperature=0.85)
    data = parse_json_loose(raw)
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                data = v
                break
    if not isinstance(data, list) or not data:
        raise RuntimeError("LLM 没有返回有效的解说脚本数组")

    items = []
    for i, d in enumerate(data):
        if not isinstance(d, dict):
            continue
        narration = str(d.get("narration") or "").strip()
        if not narration:
            continue
        ref_s, ref_e = selected[min(i, len(selected) - 1)]
        try:
            s = max(0.0, min(eff_dur - 1.0, float(d.get("start", ref_s))))
            e = float(d.get("end", ref_e))
            if e <= s + 0.3:
                e = min(eff_dur, ref_e)
            if e <= s + 0.3:
                e = min(eff_dur, s + 2.0)
        except Exception:
            s, e = ref_s, max(ref_s + 1.0, ref_e)
        items.append({
            "_id": f"n_{len(items) + 1}",
            "narration": narration,
            "OST": int(d.get("OST", 0)) if int(d.get("OST", 0)) in (0, 1, 2) else 0,
            "timestamp": f"{fmt_ts(s)}-{fmt_ts(e)}",
        })
    if not items:
        raise RuntimeError("生成的解说脚本为空")
    return items


def build_items_from_custom_text(spec):
    from narratoai_items import build_manual_script_items
    cs = spec.get("custom_script")
    if isinstance(cs, str):
        lines = [x.strip() for x in cs.splitlines() if x.strip()]
    else:
        lines = [str(x).strip() for x in (cs or []) if str(x).strip()]
    video_path = spec["source_path"]
    src_dur = ffprobe_duration(video_path)
    eff_dur = min(src_dur, spec["max_duration"]) if spec.get("max_duration") else src_dur
    return build_manual_script_items(
        lines, eff_dur,
        ost_mode=spec.get("ost_mode") or "all_narration",
        default_orig_dur=float(spec.get("orig_segment_dur") or 60.0),
    )


def ffmpeg_color(c, default="0xffffff"):
    c = (c or "").strip()
    if c.startswith("#") and len(c) in (4, 7, 9):
        if len(c) == 4:
            c = "#" + "".join(ch * 2 for ch in c[1:])
        return "0x" + c[1:].upper()
    return c or default


def run_narratoai_headless(ctx, items):
    spec = ctx.spec
    ai_cfg = ctx.ai_cfg
    work_dir = ctx.work_dir
    video_path = spec["source_path"]

    ctx.status(16, "正在准备 NarratoAI 脚本与 TTS 引擎…")
    script_path = os.path.join(work_dir, "video_clip_script.json")
    with open(script_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    with open(os.path.join(work_dir, "script_display.json"), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)

    # 同步 LLM 到 NarratoAI 内存 config（以防字幕翻译等内部调用）
    sys.path.insert(0, NARRATOAI_DIR)
    cwd0 = os.getcwd()
    os.chdir(NARRATOAI_DIR)
    try:
        from app.config import config as na_cfg
        if ai_cfg.get("llm_api_key"):
            na_cfg.app["vision_openai_provider"] = "openai"
            na_cfg.app["vision_openai_api_key"] = ai_cfg["llm_api_key"]
            na_cfg.app["vision_openai_base_url"] = ai_cfg.get("llm_base_url") or ""
            na_cfg.app["vision_openai_model_name"] = ai_cfg.get("llm_vision_model") or ai_cfg.get("llm_model") or ""
            na_cfg.app["text_llm_provider"] = "openai"
            na_cfg.app["text_openai_api_key"] = ai_cfg["llm_api_key"]
            na_cfg.app["text_openai_base_url"] = ai_cfg.get("llm_base_url") or ""
            na_cfg.app["text_openai_model_name"] = ai_cfg.get("llm_model") or ""

        from app.services import task as task_mod
        from app.models.schema import VideoClipParams
        from app.utils import utils as na_utils

        # 若用户选了 OpenAI 兼容 TTS，替换 NarratoAI 的 TTS 函数（接口结构保持一致）
        if (ai_cfg.get("tts_provider") or "openai") == "openai":
            def custom_tts_multiple(task_id, list_script, voice_name, voice_rate, voice_pitch, tts_engine="edge_tts"):
                out_dir = na_utils.task_dir(task_id)
                results = []
                tts_segs = [s for s in list_script if s.get("OST") in (0, 2)]
                total = len(tts_segs)
                for idx, item in enumerate(tts_segs, 1):
                    safe_ts = item["timestamp"].replace(":", "_")
                    audio_file = os.path.join(out_dir, f"oaudio_{safe_ts}_{item['_id']}.wav")
                    sub_file = os.path.join(out_dir, f"subtitle_{safe_ts}_{item['_id']}.srt")
                    ctx.status(20, f"NarratoAI AI 配音合成中 {idx}/{total}…")
                    dur = tts_synth(ai_cfg, item["narration"], audio_file)
                    write_srt(sub_file, item["narration"], dur)
                    results.append({
                        "_id": item["_id"],
                        "timestamp": item["timestamp"],
                        "audio_file": audio_file,
                        "subtitle_file": sub_file,
                        "duration": dur,
                        "text": item["narration"],
                    })
                return results
            task_mod.voice.tts_multiple = custom_tts_multiple

        orig_update = task_mod._update_video_generation_task

        def wrapped_update(task_id, progress, message, *args, **kwargs):
            try:
                orig_update(task_id, progress, message, *args, **kwargs)
            except Exception:
                pass
            try:
                ctx.status(20 + float(progress) * 0.78, f"NarratoAI: {message}")
            except Exception:
                pass
        task_mod._update_video_generation_task = wrapped_update

        sub = spec.get("subtitle") or {}
        aspect = spec.get("aspect") or "9:16"
        if aspect == "source":
            w, h = ffprobe_video(video_path)
            aspect = "16:9" if w >= h else "9:16"
        valid_aspects = ("16:9", "4:3", "9:16", "3:4", "1:1")
        if aspect not in valid_aspects:
            aspect = "9:16"

        tts_voice = ai_cfg.get("tts_voice") or ("alloy" if (ai_cfg.get("tts_provider") == "openai") else "zh-CN-XiaoyiNeural")
        params = VideoClipParams(
            video_clip_json=items,
            video_clip_json_path=script_path,
            video_origin_path=video_path,
            video_origin_paths=[video_path],
            video_aspect=aspect,
            voice_name=tts_voice,
            voice_volume=1.0,
            voice_rate=float(ai_cfg.get("tts_speed") or 1.0),
            voice_pitch=1.0,
            tts_engine="edge_tts" if (ai_cfg.get("tts_provider") == "edge_tts") else "edge_tts",
            bgm_name="random",
            bgm_volume=0.0 if not spec.get("bgm_enabled") else 0.15,
            original_volume=0.15 if spec.get("keep_original_sound") else 0.0,
            subtitle_enabled=True,
            subtitle_mask_enabled=bool(sub.get("mask_original")),
            font_name="SourceHanSansCN-Regular.otf",
            font_size=int(sub.get("font_size") or 40),
            text_fore_color=ffmpeg_color(sub.get("fill") or "#ffffff", "0xffffff"),
            stroke_color=ffmpeg_color(sub.get("stroke") or "#000000", "0x000000"),
            stroke_width=1.5,
            subtitle_position=sub.get("y_pos") if sub.get("y_pos") in ("top", "center", "bottom", "custom") else "bottom",
            custom_position=float(sub.get("custom_y", 80)),
            n_threads=4,
        )
        task_id = f"ai_job_{spec.get('job_id', 0)}_{int(time.time())}"
        res = task_mod.start_subclip_unified(task_id, params)
        videos = (res or {}).get("videos") or []
        videos = [v for v in videos if v and os.path.isfile(v)]
        if not videos:
            raise RuntimeError("NarratoAI 任务结束但没有产出视频文件")
        return videos[0], script_path
    finally:
        os.chdir(cwd0)


def group_asr_segments(raw_segs, max_segments=30):
    groups = []
    cur = None
    for s in raw_segs:
        st = float(s["start"])
        en = float(s["end"])
        txt = (s["text"] or "").strip()
        if not txt:
            continue
        if cur is None:
            cur = {"start": st, "end": en, "text": txt}
            continue
        span = en - cur["start"]
        should_break = (len(cur["text"]) >= 36) or span >= 10.0 or (re.search(r"[。！？!?]$", cur["text"]) and len(cur["text"]) >= 12)
        if should_break and cur["text"]:
            groups.append(cur)
            cur = {"start": st, "end": en, "text": txt}
            if len(groups) >= max_segments:
                cur = None
                break
        else:
            cur["end"] = en
            cur["text"] = cur["text"] + txt
    if cur is not None and cur["text"] and len(groups) < max_segments:
        groups.append(cur)
    return groups


def rewrite_script_with_llm(ai_cfg, texts):
    prompt = (
        "以下是某爆款解说视频文案的分段。请保留它的爆款节奏、悬念钩子与口语风格，进行原创仿写改写"
        "（不要整句照抄，每段字数与原文相近，0.8~1.2倍）。\n"
        f"严格只返回 JSON 字符串数组，数组长度必须等于 {len(texts)}，不要加序号或解释。\n原文：\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    raw = llm_chat(ai_cfg, [{"role": "user", "content": prompt}],
                   model=ai_cfg.get("llm_model") or ai_cfg.get("llm_vision_model"),
                   max_tokens=6000, temperature=0.85)
    data = parse_json_loose(raw)
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                data = v
                break
    if isinstance(data, list) and len(data) == len(texts):
        out = [str(x).strip() or t for x, t in zip(data, texts)]
        return out
    raise RuntimeError("LLM 改写返回格式不匹配，已回退为原文案")


def match_source_start(ref_sig, ref_fps, rs, re_, src_sig, src_fps):
    idxs = [j for j in range(len(ref_sig)) if rs <= j / ref_fps < re_]
    if not idxs:
        idxs = [min(len(ref_sig) - 1, int((rs + re_) / 2 * ref_fps))]
    if len(idxs) > 12:
        idxs = [idxs[int(round(k * (len(idxs) - 1) / 11))] for k in range(12)]
    ref_vecs = ref_sig[idxs]
    m = len(ref_vecs)
    max_start = max(0, len(src_sig) - m)
    scores = np.zeros(max_start + 1, dtype=np.float32)
    for k in range(m):
        scores += src_sig[k:k + max_start + 1] @ ref_vecs[k]
    scores /= m
    bi = int(np.argmax(scores)) if len(scores) else 0
    return bi / src_fps, float(scores[bi]) if len(scores) else 0.0


def link_or_copy(src, dst):
    if os.path.lexists(dst):
        os.remove(dst)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def build_hypit_project_for_segments(proj_dir, segs, canvas_w, canvas_h, sub_cfg, transition, fit):
    import html as _html
    os.makedirs(os.path.join(proj_dir, "assets"), exist_ok=True)
    os.makedirs(os.path.join(proj_dir, ".hypit"), exist_ok=True)
    link_or_copy(FONT_SRC, os.path.join(proj_dir, "assets", "font.otf"))
    nm = os.path.join(proj_dir, "node_modules")
    if not os.path.lexists(nm):
        os.symlink(os.path.join(HYPIT_DIR, "node_modules"), nm)

    with open(os.path.join(proj_dir, "package.json"), "w", encoding="utf-8") as f:
        json.dump({"name": os.path.basename(proj_dir).lower().replace("_", "-"), "private": True,
                   "type": "module", "hypit": {"project": True}}, f)
    runtime = {
        "format": "hypit.runtime-local@1",
        "dataRoot": ".hypit/runtimes/local",
        "credentials": {"local": {"use": "@hypit/credential-store-local"}},
        "endpoints": {
            "media.local": {"use": "@hypit/media-local"},
            "html.local": {
                "use": "@hypit/provider-html-local",
                "config": dict(HYPIT_HTML_CONFIG),
            },
        },
    }
    with open(os.path.join(proj_dir, "hypit.runtime.json"), "w", encoding="utf-8") as f:
        json.dump(runtime, f, ensure_ascii=False, indent=2)
    with open(os.path.join(proj_dir, ".hypit", "runtime"), "w", encoding="utf-8") as f:
        f.write("hypit.runtime.json\n")

    fsize = max(16, min(120, int(sub_cfg.get("font_size") or 38)))
    with open(os.path.join(proj_dir, "style.svs"), "w", encoding="utf-8") as f:
        f.write(f'<?svml using="@hypit/recipe@1"?>\n<sheet version="1">\n  film.main {{ background: #000000; }}\n  sub.title {{ size: {fsize}; weight: 700; }}\n</sheet>\n')

    cum = 0.0
    windows = []
    lines_asset = ['  <asset:Font id="font" src="./assets/font.otf" weight="700" style="normal"/>']
    lines_norm = []
    lines_win = []
    lines_visual = []
    lines_audio = []
    lines_sub = []
    lines_track = ["    <film:Track source={picture.visual}/>", "    <film:Track source={mix.audio}/>"]

    y_pos = sub_cfg.get("y_pos") or "bottom"
    if y_pos == "top":
        top_pct, bot_pct = 5, 22
    elif y_pos == "center":
        top_pct, bot_pct = 42, 60
    else:
        top_pct, bot_pct = 78, 95

    fill = sub_cfg.get("fill") or "#ffffff"
    stroke = sub_cfg.get("stroke") or "#000000"
    box_color = sub_cfg.get("box_color") or "#00000099"
    use_box = sub_cfg.get("box", True)

    fps_v = 30
    total_f = int(round(sum(s["dur"] for s in segs) * fps_v))
    cum_f = 0

    for i, s in enumerate(segs):
        f_i = max(8, int(round(s["dur"] * fps_v)))
        start_f = cum_f
        vf_i = min(f_i, max(5, int(round(s["voice_dur"] * fps_v))))
        cum_f += f_i

        lines_asset.append(f'  <asset:Video id="vsrc{i}" src="./assets/v_{i}.mp4"/>')
        lines_norm.append(f'  <mediaop:Normalize id="vm{i}" source={{vsrc{i}}} video="primary-moving" audio="none" span-authority="video" clock={{clock}}/>')
        lines_win.append(f'    <time:Window id="w{i}" from="{start_f}f" for="{f_i}f"/>')

        motion_attr = " motion={fadein}" if transition == "fade" else ""
        lines_visual.append(f'    <visual:Clip id="c{i}" media={{vm{i}.media}} during={{timeline.w{i}}} frame={{full-frame}} z="0" fit="{fit}"{motion_attr}/>')

        if s.get("voice_dur", 0) > 0:
            lines_asset.append(f'  <asset:Audio id="asrc{i}" src="./assets/voice_{i}.wav"/>')
            lines_norm.append(f'  <mediaop:Normalize id="am{i}" source={{asrc{i}}} video="none" audio="default" span-authority="audio" clock={{clock}}/>')
            lines_win.append(f'    <time:Window id="vw{i}" from="{start_f}f" for="{vf_i}f"/>')
            lines_audio.append(f'    <audio:Clip id="v{i}" source={{am{i}.media}} during={{timeline.vw{i}}}/>')

        if s.get("keep_original") and s.get("src_has_audio"):
            # 原声低音量混入（片段本身带原声轨）
            lines_norm.append(f'  <mediaop:Normalize id="om{i}" source={{vsrc{i}}} video="none" audio="default" span-authority="video" clock={{clock}}/>')
            lines_audio.append(f'    <audio:Clip id="oa{i}" source={{om{i}.media}} during={{timeline.w{i}}} gain="0.2"/>')

        txt = _html.escape(s["text"], quote=False)
        txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)
        if txt:
            lines_sub.append(f'  <copy:Value id="sc{i}">{txt}</copy:Value>')
            lines_sub.append(f'  <typo:Flow id="sub{i}" timeline={{timeline.timeline}} within={{sub-frame}} style={{sub-style}} z="40" align="center" block-align="center" during={{timeline.w{i}}} content={{sc{i}}}/>')
            lines_track.append(f'    <film:Track source={{sub{i}.visual}}/>')

    motion_block = ""
    if transition == "fade":
        motion_block = '''  <visual:Motion id="fadein">
    <visual:Pose at="start" opacity="0" easing="ease-out"/>
    <visual:Pose at="6f" opacity="1"/>
    <visual:Pose at="end" opacity="1"/>
  </visual:Motion>'''

    box_xml = f'    <typo:Box target="line" continuity="isolated" color="{box_color}" padding="6 12" radius="10"/>' if use_box else ""

    svml = f'''<?svml using="@hypit/markup@1"?>
<svml>
  <import as="asset" from="@hypit/media@1"/>
  <import as="mediaop" from="@hypit/media-operations@1"/>
  <import as="time" from="@hypit/timeline-author@1"/>
  <import as="space" from="@hypit/spatial@1"/>
  <import as="visual" from="@hypit/visual-track@1"/>
  <import as="audio" from="@hypit/audio-track@1"/>
  <import as="typo" from="@hypit/text-fine@1"/>
  <import as="copy" from="@hypit/text@1"/>
  <import as="film" from="@hypit/film@1"/>
  <import as="html" from="@hypit/html-video@1"/>
  <import as="style" source="./style.svs"/>

{chr(10).join(lines_asset)}

  <time:Clock id="clock" frame-rate="30"/>
{chr(10).join(lines_norm)}

  <time:Timeline id="timeline" clock={{clock}} end="{total_f}f">
{chr(10).join(lines_win)}
  </time:Timeline>

  <space:Canvas id="canvas" width="{canvas_w}" height="{canvas_h}"/>
  <space:Frame id="full-frame" within={{canvas.bounds}} left="0%" top="0%" right="100%" bottom="100%"/>
  <space:Frame id="sub-frame" within={{canvas.bounds}} left="6%" top="{top_pct}%" right="94%" bottom="{bot_pct}%"/>

{motion_block}

  <typo:Style id="sub-style" recipe={{style.sub.title}} font={{font}}>
{box_xml}
    <typo:Stroke color="{stroke}" width="3" placement="outside"/>
    <typo:Fill color="{fill}"/>
  </typo:Style>

  <visual:Track id="picture" timeline={{timeline.timeline}}>
{chr(10).join(lines_visual)}
  </visual:Track>

  <audio:Track id="mix" timeline={{timeline.timeline}}>
{chr(10).join(lines_audio)}
  </audio:Track>

{chr(10).join(lines_sub)}

  <film:Film id="main" canvas={{canvas.canvas}} timeline={{timeline.timeline}} appearance={{style.film.main}}>
{chr(10).join(lines_track)}
  </film:Film>

  <html:Video id="final" composition={{main.composition}} timeline={{timeline.timeline}}/>
</svml>
'''
    with open(os.path.join(proj_dir, "main.svml"), "w", encoding="utf-8") as f:
        f.write(svml)
    with open(os.path.join(proj_dir, "build.svrun"), "w", encoding="utf-8") as f:
        f.write('<?svml using="@hypit/markup/run@1"?>\n\n<svrun version="1">\n  <author source="./main.svml"/>\n  <target output="final.video"/>\n</svrun>\n')


def run_hypit_cli(args, proj_dir, timeout=900):
    """运行 Hypit CLI：临时文件放到 /data 下的独立目录（避开 2GB /tmp 内存盘），
    使用 nice 降低 CPU 优先级，超时时杀掉整个进程组以防 Chromium 残留。"""
    tmp_local = os.path.join(proj_dir, ".tmp_hypit")
    os.makedirs(tmp_local, exist_ok=True)
    env = dict(os.environ, TMPDIR=tmp_local, TMP=tmp_local, TEMP=tmp_local)
    proc = subprocess.Popen(
        ["nice", "-n", "10", HYPIT_BIN] + args + ["--project", proj_dir],
        cwd=proj_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()
        out, err = proc.communicate()
        raise RuntimeError(f"Hypit 命令超时（{timeout}s）已清理进程树: {args[0]} {(err or out or '')[-200:]}")


def run_reference_mode(ctx):
    spec = ctx.spec
    ai_cfg = ctx.ai_cfg
    work_dir = ctx.work_dir
    ref_path = spec["reference_path"]
    src_path = spec["source_path"]
    max_dur = float(spec.get("max_duration") or 0)
    max_segs = int(spec.get("max_segments") or 30)

    from faster_whisper import WhisperModel
    ctx.status(3, "加载本地语音识别模型 faster-whisper（首次运行）…")
    asr_size = ai_cfg.get("asr_model") or "base"
    model = WhisperModel(asr_size, device="cpu", compute_type="int8", cpu_threads=4)
    ctx.status(6, "正在识别参考片解说文案…")
    cmd = [FFMPEG, "-v", "error"]
    if max_dur > 0:
        cmd += ["-t", f"{max_dur:.2f}"]
    cmd += ["-i", ref_path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    pcm = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    if not pcm:
        raise RuntimeError("参考视频没有可识别的音频轨")
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    lang = ai_cfg.get("asr_language") or "zh"
    segs_it, _ = model.transcribe(audio, language=lang, beam_size=5, vad_filter=True)
    raw_segs = [{"start": s.start, "end": s.end, "text": s.text} for s in segs_it if (s.text or "").strip()]
    groups = group_asr_segments(raw_segs, max_segments=max_segs)
    # 识别完成后立即释放 Whisper 模型与音频数组，避免带几百 MB 内存进入渲染阶段
    del model, pcm, audio, segs_it
    gc.collect()
    if not groups:
        raise RuntimeError("没有识别到参考片的解说语音（可能是纯音乐或音量太小）")
    with open(os.path.join(work_dir, "transcript.json"), "w", encoding="utf-8") as f:
        json.dump(groups, f, ensure_ascii=False, indent=2)
    ctx.status(18, f"识别到 {len(groups)} 段解说文案")

    texts = [g["text"] for g in groups]
    do_rewrite = spec.get("rewrite") and bool(ai_cfg.get("llm_api_key"))
    if do_rewrite:
        ctx.status(20, "LLM 正在仿写改写解说文案…")
        texts = rewrite_script_with_llm(ai_cfg, texts)
    elif spec.get("rewrite") and not ai_cfg.get("llm_api_key"):
        ctx.status(21, "未填 LLM Key，使用提取的参考原文案")

    # TTS 合成
    tts_items = []
    for i, g in enumerate(groups):
        ctx.status(25 + int(20 * i / len(groups)), f"AI 配音合成中 {i + 1}/{len(groups)}…")
        voice_wav = os.path.join(work_dir, f"voice_{i}.wav")
        vdur = tts_synth(ai_cfg, texts[i], voice_wav)
        tts_items.append({"text": texts[i], "voice_wav": voice_wav, "voice_dur": round(vdur, 3),
                          "ref_start": round(g["start"], 3), "ref_end": round(g["end"], 3)})

    # 原片画面匹配
    from viral_replicator import extract_signatures
    ctx.status(48, "正在抽取参考与原片的画面指纹进行对齐…")
    ref_sig, _, ref_fps = extract_signatures(ref_path, ffprobe_duration(ref_path), max_dur)
    src_sig, _, src_fps = extract_signatures(src_path, ffprobe_duration(src_path), 0)
    src_dur = ffprobe_duration(src_path)

    # 画幅尺寸
    aspect = spec.get("aspect") or "source"
    sw, sh = ffprobe_video(src_path)
    if aspect == "9:16":
        cw, ch = 720, 1280
    elif aspect == "16:9":
        cw, ch = 1280, 720
    elif aspect == "1:1":
        cw, ch = 1080, 1080
    else:
        cw, ch = sw // 2 * 2, sh // 2 * 2
    max_side = 1920 if (spec.get("resolution") or "720p") == "1080p" else 1280
    ratio = min(1.0, max_side / float(max(cw, ch)))
    cw = max(2, int(round(cw * ratio)) // 2 * 2)
    ch = max(2, int(round(ch * ratio)) // 2 * 2)
    fit = spec.get("fit") or "cover"

    proj_dir = os.path.join(work_dir, "hypit_project")
    segs_for_hypit = []
    for i, t in enumerate(tts_items):
        d = max(0.5, round((t["voice_dur"] + 0.12) * 30) / 30.0)
        s_start, score = match_source_start(ref_sig, ref_fps, t["ref_start"], t["ref_end"], src_sig, src_fps)
        if score < 0.35:
            # 低置信度时按顺序往后推进
            if i > 0 and i - 1 < len(tts_items):
                prev_end = tts_items[i - 1].get("src_start", 0) + tts_items[i - 1].get("dur", 0)
                s_start = max(s_start * 0, prev_end)
            else:
                s_start = (t["ref_start"] / max(1.0, ffprobe_duration(ref_path))) * src_dur
        s_start = max(0.0, min(s_start, max(0.0, src_dur - d)))
        if d > src_dur:
            d = max(0.4, src_dur)
            s_start = 0.0
        chunk = os.path.join(work_dir, f"v_{i}.mp4")
        ctx.status(50 + int(20 * i / len(tts_items)), f"原片画面裁剪对齐 {i + 1}/{len(tts_items)}…")
        keep_orig = spec.get("voice_mix") == "mix" and has_audio(src_path)
        cmd_chunk = [
            FFMPEG, "-y", "-v", "error", "-ss", f"{s_start:.3f}", "-t", f"{d:.3f}",
            "-i", src_path, "-map", "0:v:0",
        ]
        if keep_orig:
            cmd_chunk += ["-map", "0:a:0"]
        cmd_chunk += [
            "-vf", f"scale={cw}:{ch}:force_original_aspect_ratio=increase,crop={cw}:{ch},setsar=1,fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-r", "30", "-g", "60",
        ]
        if keep_orig:
            cmd_chunk += ["-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2"]
        else:
            cmd_chunk += ["-an"]
        cmd_chunk.append(chunk)
        subprocess.run(cmd_chunk, capture_output=True, timeout=120, check=True)
        segs_for_hypit.append({
            "text": t["text"], "dur": round(d, 3), "voice_dur": t["voice_dur"],
            "src_start": round(s_start, 3), "score": round(score, 3),
            "voice_wav": t["voice_wav"], "keep_original": spec.get("voice_mix") == "mix",
            "src_has_audio": has_audio(src_path), "chunk_path": chunk,
        })
    # 全部片段匹配裁剪完毕，释放画面指纹数组再进入 Chromium 渲染
    del ref_sig, src_sig
    gc.collect()

    ctx.status(70, "画面与配音准备完成，开始 Hypit 分段精编渲染…")
    out_path = render_hypit_segmented(
        ctx, work_dir, segs_for_hypit, cw, ch,
        spec.get("subtitle") or {}, spec.get("transition") or "fade", fit,
    )
    return out_path, segs_for_hypit


def split_hypit_batches(segs, max_dur=HYPIT_BATCH_MAX_DUR, max_segs=HYPIT_BATCH_MAX_SEGS):
    """按每批最多 ~15 秒或最多 max_segs 段切分（单段超时也独立成批）。"""
    batches = []
    cur = []
    cur_dur = 0.0
    for s in segs:
        d = float(s["dur"])
        if cur and (cur_dur + d > max_dur or len(cur) >= max_segs):
            batches.append(cur)
            cur = []
            cur_dur = 0.0
        cur.append(s)
        cur_dur += d
    if cur:
        batches.append(cur)
    return batches


def _parse_hypit_build_id(text):
    text = (text or "").strip()
    idx = text.find("{")
    while idx != -1:
        try:
            cand = json.loads(text[idx:])
            if isinstance(cand, dict) and (cand.get("build") or {}).get("id"):
                return cand
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return None


def render_hypit_segmented(ctx, work_dir, segs, cw, ch, sub_cfg, transition, fit):
    """将整片拆成若干短批次分别交给 Hypit 渲染（每批独立进程，跑完释放 Chromium 内存），
    最后视频轨 -c:v copy 无损直拼，音轨统一拼接重编码以保证段间无缝。"""
    batches = split_hypit_batches(segs)
    root = os.path.join(work_dir, "hypit_batches")
    os.makedirs(root, exist_ok=True)
    part_mp4s = []

    for bi, batch_segs in enumerate(batches, 1):
        batch_dir = os.path.join(root, f"batch_{bi:03d}")
        assets_dir = os.path.join(batch_dir, "assets")
        os.makedirs(assets_dir, exist_ok=True)

        # 把全局片段文件链接到当前批工程的 assets/v_j.mp4 与 voice_j.wav
        for j, s in enumerate(batch_segs):
            link_or_copy(s["chunk_path"], os.path.join(assets_dir, f"v_{j}.mp4"))
            if s.get("voice_dur", 0) > 0:
                link_or_copy(s["voice_wav"], os.path.join(assets_dir, f"voice_{j}.wav"))

        build_hypit_project_for_segments(
            batch_dir, batch_segs, cw, ch, sub_cfg, transition, fit,
        )
        dur_sum = sum(float(s["dur"]) for s in batch_segs)
        ctx.status(72 + int(20 * (bi - 1) / len(batches)),
                   f"Hypit 分段渲染中 {bi}/{len(batches)} 批（{len(batch_segs)} 段 / 约 {dur_sum:.0f}s，分辨率 {cw}x{ch}）…")

        run_hypit_cli(["runtime", "up"], batch_dir, timeout=180)
        rc = run_hypit_cli(["check", "./main.svml", "--json"], batch_dir, timeout=90)
        if rc.returncode != 0 or ('"ok": true' not in (rc.stdout or "") and '"ok":true' not in (rc.stdout or "")):
            raise RuntimeError(f"Hypit 第 {bi} 批工程校验失败: " + ((rc.stdout or "") + (rc.stderr or ""))[-300:])

        build_id = ""
        last_err = ""
        for attempt in range(1, 5):
            r = run_hypit_cli(["build", "./build.svrun", "--follow", "--json"], batch_dir, timeout=900)
            obj = _parse_hypit_build_id(r.stdout)
            if r.returncode == 0 and obj and (obj.get("build") or {}).get("work", {}).get("outcome") == "complete":
                build_id = obj["build"]["id"]
                break
            if obj:
                last_err = str((obj.get("build") or {}).get("failure") or (obj.get("build") or {}).get("work") or "")[:300]
            else:
                last_err = (r.stderr or r.stdout or "hypit build failed")[-300:]
            # 清理上一次失败尝试的临时帧，避免占满磁盘
            shutil.rmtree(os.path.join(batch_dir, ".tmp_hypit"), ignore_errors=True)
            os.makedirs(os.path.join(batch_dir, ".tmp_hypit"), exist_ok=True)
            if attempt < 4:
                ctx.status(72 + int(20 * (bi - 1) / len(batches)),
                           f"Hypit 第 {bi}/{len(batches)} 批重试 {attempt}/3…（{last_err[:60]}）")
                time.sleep(3)
        if not build_id:
            raise RuntimeError(f"Hypit 第 {bi}/{len(batches)} 批渲染失败（已重试 4 次）：{last_err}")

        out_dir = os.path.join(batch_dir, "output")
        os.makedirs(out_dir, exist_ok=True)
        part_out = os.path.join(out_dir, f"part_{bi:03d}.mp4")
        g = run_hypit_cli(["get", build_id, "--output", "final.video", "--to", part_out], batch_dir, timeout=300)
        if g.returncode != 0 or not os.path.isfile(part_out) or os.path.getsize(part_out) == 0:
            raise RuntimeError(f"Hypit 第 {bi} 批导出失败: " + (g.stderr or g.stdout or "")[-200:])

        part_mp4s.append(part_out)
        # 该批成片已导出，立即删除它的 Hypit 缓存与临时文件释放磁盘
        shutil.rmtree(os.path.join(batch_dir, ".hypit"), ignore_errors=True)
        shutil.rmtree(os.path.join(batch_dir, ".tmp_hypit"), ignore_errors=True)
        gc.collect()

    # 合并：视频轨无损直拼，音轨逐批统一为 44.1kHz 双声道 WAV 后拼接重编码为 AAC
    ctx.status(94, f"Hypit 全部分批渲染完成（{len(batches)} 批），正在无损拼接视频与音频…")
    concat_dir = os.path.join(work_dir, "concat_final")
    os.makedirs(concat_dir, exist_ok=True)
    vlist = os.path.join(concat_dir, "vlist.txt")
    with open(vlist, "w", encoding="utf-8") as fv:
        for p in part_mp4s:
            fv.write(f"file '{p}'\n")
    concat_v = os.path.join(concat_dir, "concat_v.mp4")
    r = subprocess.run([
        FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", vlist,
        "-map", "0:v:0", "-c:v", "copy", "-an", concat_v,
    ], capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not os.path.isfile(concat_v):
        raise RuntimeError("分段视频拼接失败: " + (r.stderr or "")[-300:])

    alist = os.path.join(concat_dir, "alist.txt")
    wavs = []
    for bi, p in enumerate(part_mp4s, 1):
        w = os.path.join(concat_dir, f"part_{bi:03d}.wav")
        if has_audio(p):
            cmd_a = [FFMPEG, "-y", "-v", "error", "-i", p, "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", w]
        else:
            d = max(0.1, ffprobe_duration(p))
            cmd_a = [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-t", f"{d:.3f}",
                     "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                     "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", w]
        ra = subprocess.run(cmd_a, capture_output=True, text=True, timeout=120)
        if ra.returncode != 0:
            raise RuntimeError(f"分段音频提取失败（第 {bi} 批）: " + (ra.stderr or "")[-200:])
        wavs.append(w)
    with open(alist, "w", encoding="utf-8") as fa:
        for w in wavs:
            fa.write(f"file '{w}'\n")
    concat_a = os.path.join(concat_dir, "concat_a.wav")
    ra2 = subprocess.run([
        FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", alist,
        "-c:a", "pcm_s16le", concat_a,
    ], capture_output=True, text=True, timeout=120)
    if ra2.returncode != 0:
        raise RuntimeError("分段音频拼接失败: " + (ra2.stderr or "")[-200:])

    final_out = os.path.join(work_dir, "hypit_merged.mp4")
    video_dur = ffprobe_duration(concat_v)
    rm = subprocess.run([
        FFMPEG, "-y", "-v", "error", "-i", concat_v, "-i", concat_a,
        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
        "-t", f"{video_dur:.3f}", "-movflags", "+faststart", final_out,
    ], capture_output=True, text=True, timeout=300)
    if rm.returncode != 0 or not os.path.isfile(final_out):
        raise RuntimeError("最终音画封装失败: " + (rm.stderr or "")[-300:])
    return final_out


def cleanup_reference_workdir(work_dir):
    """任务成功后清理中间大文件（保留 transcript.json / script_display.json / status.json 供页面展示）。"""
    import glob as _glob
    for sub in ("hypit_batches", "hypit_project", "concat_final"):
        shutil.rmtree(os.path.join(work_dir, sub), ignore_errors=True)
    for pat in ("v_*.mp4", "voice_*.wav", "kf_*.jpg", "a_pad_*.wav", "hypit_merged.mp4", "ffmpeg_out.mp4", "ffmpeg_fallback_out.mp4"):
        for p in _glob.glob(os.path.join(work_dir, pat)):
            try:
                os.remove(p)
            except OSError:
                pass


def run_narratoai_mode(ctx):
    spec = ctx.spec
    cs = spec.get("custom_script")
    has_cs = bool([x for x in (cs.splitlines() if isinstance(cs, str) else (cs or [])) if str(x).strip()])
    ctx.status(3, "正在准备解说文案…")
    if spec.get("ost_mode") == "intro_only":
        if not has_cs:
            raise RuntimeError("选择「开头解说+后面原声」时，请在手动粘贴解说文案框里写一句开头解说词")
        items = build_items_from_custom_text(spec)
    elif has_cs:
        items = build_items_from_custom_text(spec)
    else:
        items = build_narratoai_script_from_llm(spec, ctx.work_dir)
    ctx.status(14, f"解说文案共 {len(items)} 段，交给 NarratoAI 后台引擎生成视频…")
    raw_video, script_path = run_narratoai_headless(ctx, items)
    with open(os.path.join(ctx.work_dir, "script_display.json"), "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    summary = [{"text": it["narration"], "timestamp": it["timestamp"], "dur": 0} for it in items]
    return raw_video, summary


def _proofread_clauses(ai_cfg, clauses):
    """用 LLM 只修正 ASR 谐音错别字，保持句数和原意基本不变。"""
    items = [c for c in clauses if c.get("kind") == "narration"]
    batch_size = 20
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        texts = [c["text"] for c in batch]
        prompt = (
            "下面是从解说视频语音识别得到的文案，可能存在谐音错别字或少量英文误识。"
            "请只修正明显的错别字和误识别词（例如把“路播”改成“录播”、“独新树”改成“读心术”），"
            "保持每一条的原意、语气和长度基本不变，不要改写句子，不要增删内容，不要合并或拆分条目。"
            "只返回与输入等长的 JSON 字符串数组，不要任何解释。\n"
            + json.dumps(texts, ensure_ascii=False)
        )
        try:
            res = llm_chat(ai_cfg, [
                {"role": "system", "content": "你是严谨的中文字幕校对员，只做最小必要纠错。"},
                {"role": "user", "content": prompt},
            ], temperature=0.1, max_tokens=2048, timeout=90)
            arr = parse_json_loose(res)
            if isinstance(arr, dict) and "items" in arr:
                arr = arr["items"]
            if isinstance(arr, list) and len(arr) == len(batch):
                for c, t in zip(batch, arr):
                    t = str(t or "").strip()
                    if t and len(t) >= max(2, int(len(c["text"]) * 0.5)) and len(t) <= int(len(c["text"]) * 2.0 + 10):
                        c["asr_text"] = c["text"]
                        c["text"] = t
        except Exception:
            continue
    return clauses


def run_commentary_mode(ctx):
    """复刻参考解说视频：按参考镜头切点与解说时间轴重新生成成片。"""
    from commentary_replica import (
        align_segments_audio, build_timeline_audio, classify_clauses, match_reference_shots,
        mux_final, probe, render_shots_video, transcribe_reference, write_replica_srt, write_wav,
    )

    spec = ctx.spec
    ai_cfg = ctx.ai_cfg
    work_dir = ctx.work_dir
    ref_path = spec["reference_path"]
    src_path = spec["source_path"]
    max_dur = float(spec.get("max_duration") or 0)

    ctx.status(2, "分析参考视频与素材信息…")
    ref_info = probe(ref_path)
    src_info = probe(src_path)
    ref_dur = float(ref_info["duration"])
    src_dur = float(src_info["duration"])
    eff_dur = min(ref_dur, max_dur) if max_dur > 0 else ref_dur

    shots = match_reference_shots(
        ref_path, src_path, ref_dur, src_dur, max_dur=max_dur,
        progress_cb=lambda p, m: ctx.status(2 + int(max(0.0, p - 2) * 36 / 40), m),
    )
    ctx.status(38, "音频包络对齐镜头时间轴…")
    shots = align_segments_audio(
        ref_path, src_path, shots, eff_dur,
        progress_cb=lambda p, m: ctx.status(38 + int(max(0.0, p - 10) * 4 / 90), m),
    )
    clauses = transcribe_reference(
        ref_path, eff_dur, ai_cfg, work_dir,
        progress_cb=lambda p, m: ctx.status(42 + int(max(0.0, p - 10) * 6 / 90), m),
    )
    ctx.status(48, "区分参考片中的解说与原声片段…")
    clauses = classify_clauses(
        ref_path, src_path, clauses, shots, eff_dur,
        progress_cb=lambda p, m: ctx.status(48 + int(max(0.0, p - 10) * 8 / 90), m),
    )
    if spec.get("proofread", True) and ai_cfg.get("llm_api_key"):
        ctx.status(56, "LLM 正在校对解说文案错别字…")
        try:
            _proofread_clauses(ai_cfg, clauses)
        except Exception as e:
            ctx.status(57, f"文案校对失败，保留识别原文: {str(e)[:60]}")
    if spec.get("rewrite") and ai_cfg.get("llm_api_key"):
        ctx.status(58, "LLM 正在仿写解说文案…")
        try:
            texts = rewrite_script_with_llm(ai_cfg, [c["text"] for c in clauses])
            for c, t in zip(clauses, texts):
                if t:
                    c["tts_text"] = t
        except Exception as e:
            ctx.status(58, f"LLM 改写失败，改用参考原文案: {str(e)[:80]}")
    plan_path = os.path.join(work_dir, "replica_plan.json")
    with open(plan_path, "w", encoding="utf-8") as f:
        json.dump({"shots": shots, "clauses": clauses}, f, ensure_ascii=False, indent=2)

    W = int(ref_info["width"]) // 2 * 2
    H = int(ref_info["height"]) // 2 * 2
    fps = round(float(ref_info.get("fps") or 30), 3) or 30.0
    video_path = os.path.join(work_dir, "replica_video.mp4")
    ctx.status(59, "逐段渲染画面（精确帧对齐）…")
    render_shots_video(
        shots, src_path, video_path, W, H, fps, work_dir,
        progress_cb=lambda p, m: ctx.status(59 + int(max(0.0, p - 5) * 23 / 90), m),
    )

    ctx.status(82, "合成解说配音并对齐到参考时间轴…")
    timeline = build_timeline_audio(
        shots, clauses, src_path, eff_dur, ai_cfg, work_dir, tts_synth,
        progress_cb=lambda p, m: ctx.status(82 + int(max(0.0, p - 10) * 8 / 90), m),
    )
    audio_wav = os.path.join(work_dir, "replica_audio.wav")
    write_wav(audio_wav, timeline)

    srt_path = ""
    if (spec.get("subtitle") or {}).get("enabled", True):
        srt_path = os.path.join(work_dir, "replica_subtitle.srt")
        write_replica_srt(clauses, srt_path)

    ctx.status(92, "合成最终成片…")
    final_out = os.path.join(work_dir, "replica_final.mp4")
    mux_final(video_path, audio_wav, final_out, srt_path, fps=fps, font_size=max(16, int(round(H * 0.028))))
    summary = [
        {
            "text": c.get("tts_text") or c["text"],
            "timestamp": f"{c['start']:.2f}s-{c['end']:.2f}s",
            "dur": round(c["end"] - c["start"], 2),
            "kind": c.get("kind"),
            "src_start": c.get("src_time"),
        }
        for c in clauses
    ]
    return final_out, summary


def main():
    spec_path = sys.argv[1]
    spec = load_spec(spec_path)
    ctx = JobContext(spec)
    mode = spec.get("mode")
    out_dir = spec["output_dir"]
    os.makedirs(out_dir, exist_ok=True)
    safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", spec.get("name") or f"ai_{mode}")[:50].strip(" .") or f"ai_{mode}"
    final_path = os.path.join(out_dir, f"{safe_name}_{spec.get('job_id', 0)}.mp4")

    try:
        ctx.status(1, "开始执行…")
        if mode == "narratoai":
            raw_video, summary = run_narratoai_mode(ctx)
        elif mode == "reference":
            raw_video, summary = run_reference_mode(ctx)
        elif mode == "commentary":
            raw_video, summary = run_commentary_mode(ctx)
        else:
            raise RuntimeError(f"未知流水线模式: {mode}")
        shutil.copy2(raw_video, final_path)
        if mode == "reference":
            try:
                cleanup_reference_workdir(ctx.work_dir)
            except Exception:
                pass
        ctx.status(100, "全部完成 ✅", status="done", output_path=final_path, segments=summary)
    except Exception as e:
        ctx.status(None, "执行失败", status="failed", error=str(e)[:800])
        raise


if __name__ == "__main__":
    main()
