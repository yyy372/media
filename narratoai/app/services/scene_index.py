"""多模态镜头索引：镜头切点 + 关键帧 + 轻量 VLM 画面摘要，供脚本匹配参考无台词高光镜头。"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List

from loguru import logger

from app.config import config
from app.services.segment_guard import detect_scene_cuts

CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "storage", "cache", "scene_index",
)


def _probe_duration(video_path: str) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=60,
        )
        return float((r.stdout or "").strip() or 0.0)
    except Exception:
        return 0.0


def _cache_file(video_path: str, max_scenes: int, use_vision: bool) -> str:
    try:
        st = os.stat(video_path)
        sig = f"{os.path.abspath(video_path)}|{st.st_size}|{int(st.st_mtime)}|{max_scenes}|{use_vision}"
    except OSError:
        sig = f"{os.path.abspath(video_path)}|{max_scenes}|{use_vision}"
    return os.path.join(CACHE_DIR, hashlib.md5(sig.encode("utf-8")).hexdigest() + ".json")


def _build_scene_bounds(video_path: str, duration: float, max_scenes: int):
    cuts = detect_scene_cuts(video_path)
    bounds = [0.0] + [c for c in cuts if 0.3 < c < duration - 0.3] + [duration]
    scenes = [[bounds[i], bounds[i + 1]] for i in range(len(bounds) - 1) if bounds[i + 1] - bounds[i] > 0.3]
    if not scenes:
        scenes = [[0.0, duration]]
    # 合并最短的相邻镜头，控制数量避免视觉模型 token 爆炸
    while len(scenes) > max_scenes:
        idx = min(range(len(scenes) - 1), key=lambda i: scenes[i][1] - scenes[i][0])
        scenes[idx][1] = scenes[idx + 1][1]
        scenes.pop(idx + 1)
    return scenes


def _extract_frame(video_path: str, t: float, out_path: str) -> bool:
    r = subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", video_path,
        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", out_path,
    ], capture_output=True, timeout=60)
    return r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0


def _parse_desc_array(text: str, expected: int) -> List[str]:
    s = str(text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S).strip()
    try:
        arr = json.loads(s)
        if isinstance(arr, list):
            return [str(x).strip() for x in arr][:expected]
        if isinstance(arr, dict):
            for k in ("items", "descriptions", "results"):
                if isinstance(arr.get(k), list):
                    return [str(x).strip() for x in arr[k]][:expected]
    except Exception:
        pass
    lines = [re.sub(r"^\s*[-*\d.、)）]+\s*", "", ln).strip() for ln in s.splitlines() if ln.strip()]
    return lines[:expected]


def _describe_frames(frames: List[str]) -> List[str]:
    """调用已配置的视觉模型为关键帧生成简短描述；失败返回空列表。"""
    if not frames:
        return []
    try:
        from app.services.llm.migration_adapter import create_vision_analyzer
        provider = config.app.get("vision_llm_provider", "openai")
        api_key = config.app.get(f"vision_{provider}_api_key")
        model_name = config.app.get(f"vision_{provider}_model_name")
        base_url = config.app.get(f"vision_{provider}_base_url", "")
        if not api_key or not model_name:
            logger.warning("未配置视觉模型，镜头索引仅包含时间切点")
            return []
        analyzer = create_vision_analyzer(provider, api_key, model_name, base_url)
        prompt = (
            "以下是按时间顺序排列的视频关键帧，请为每一帧写一句简短中文画面摘要（15~30字），"
            "关注人物动作、场景、情绪、是否有字幕/文字，便于剪辑时挑无台词高光镜头。"
            "只返回与图片数量相同的 JSON 字符串数组，不要解释。"
        )
        results = asyncio.run(analyzer.analyze_images(frames, prompt, batch_size=len(frames), max_concurrency=1))
        texts = []
        for item in results or []:
            if isinstance(item, dict):
                texts.append(str(item.get("response") or ""))
            else:
                texts.append(str(item or ""))
        merged = "\n".join(texts)
        arr = _parse_desc_array(merged, len(frames))
        if len(arr) < len(frames):
            # 单批多图模型可能只回一段描述，按行/均分兜底
            arr = (arr + [""] * len(frames))[:len(frames)]
        return arr
    except Exception as e:
        logger.warning(f"视觉镜头摘要生成失败（将仅使用镜头时间切点）: {e}")
        return []


def build_scene_index(video_paths, max_scenes: int = 60, use_vision: bool = True) -> List[Dict]:
    if isinstance(video_paths, str):
        video_paths = [video_paths]
    result: List[Dict] = []
    tmp_dir = tempfile.mkdtemp(prefix="narratoai_scene_index_")
    try:
        for vid, vp in enumerate(video_paths or [], start=1):
            if not vp or not os.path.isfile(vp):
                continue
            cache_path = _cache_file(vp, max_scenes, use_vision)
            if os.path.isfile(cache_path):
                try:
                    cached = json.load(open(cache_path, "r", encoding="utf-8"))
                    if isinstance(cached, list):
                        result.extend(cached)
                        continue
                except Exception:
                    pass
            duration = _probe_duration(vp)
            if duration <= 0:
                continue
            bounds = _build_scene_bounds(vp, duration, max_scenes)
            scenes = []
            frames = []
            for idx, (s, e) in enumerate(bounds):
                frame_path = os.path.join(tmp_dir, f"v{vid}_s{idx}.jpg")
                ok = _extract_frame(vp, (s + e) / 2.0, frame_path)
                scenes.append({
                    "video_id": vid,
                    "video_name": os.path.basename(vp),
                    "start": round(s, 2),
                    "end": round(e, 2),
                    "description": "",
                    "_frame": frame_path if ok else "",
                })
                if ok:
                    frames.append(frame_path)
            if use_vision and frames:
                descs = _describe_frames(frames)
                if descs:
                    it = iter(descs)
                    for sc in scenes:
                        if sc.get("_frame"):
                            sc["description"] = next(it, "")
            for sc in scenes:
                sc.pop("_frame", None)
            result.extend(scenes)
            try:
                os.makedirs(CACHE_DIR, exist_ok=True)
                json.dump(scenes, open(cache_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            except Exception:
                pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return result


def _fmt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    m, s = divmod(int(round(sec)), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_scene_index_text(scenes: List[Dict]) -> str:
    lines = []
    for sc in scenes or []:
        desc = str(sc.get("description") or "").strip() or "（无画面摘要）"
        lines.append(
            f"- [V{sc.get('video_id')} {_fmt_time(sc.get('start', 0))}-{_fmt_time(sc.get('end', 0))}] {desc}"
        )
    return "\n".join(lines)


def build_scene_index_text(video_paths, max_scenes: int = 60, use_vision: bool = True) -> str:
    scenes = build_scene_index(video_paths, max_scenes=max_scenes, use_vision=use_vision)
    return format_scene_index_text(scenes)
