"""镜头边界检测与片段时长适配（防止按 TTS 时长硬裁穿帮/重画/越界）。"""

import hashlib
import json
import os
import subprocess
from typing import Dict, List, Optional

from loguru import logger

CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "storage", "cache", "scenes",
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


def _cache_path(video_path: str, threshold: float) -> str:
    try:
        st = os.stat(video_path)
        sig = f"{os.path.abspath(video_path)}|{st.st_size}|{int(st.st_mtime)}|{threshold}"
    except OSError:
        sig = f"{os.path.abspath(video_path)}|{threshold}"
    return os.path.join(CACHE_DIR, hashlib.md5(sig.encode("utf-8")).hexdigest() + ".json")


def detect_scene_cuts(video_path: str, threshold: float = 0.3) -> List[float]:
    """用 ffmpeg scene 分数检测镜头切点（带磁盘缓存）。"""
    cache_file = _cache_path(video_path, threshold)
    if os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return sorted(float(x) for x in data)
        except Exception:
            pass
    cuts: List[float] = []
    try:
        cmd = [
            "ffmpeg", "-hide_banner", "-i", video_path, "-an",
            "-vf", f"select='gt(scene,{threshold})',showinfo",
            "-f", "null", "-",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        import re
        for line in (r.stderr or "").splitlines():
            m = re.search(r"pts_time:([0-9.]+)", line)
            if m:
                cuts.append(round(float(m.group(1)), 3))
    except Exception as e:
        logger.warning(f"镜头切点检测失败（将退化为仅按下一段起点约束）: {video_path} -> {e}")
    cuts = sorted(set(cuts))
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(cuts, f)
    except Exception:
        pass
    return cuts


def _next_scene_cut(scene_cuts: List[float], start: float, min_len: float = 0.35) -> Optional[float]:
    for c in scene_cuts:
        if c > start + min_len:
            return c
    return None


def _next_cut_within(scene_cuts: List[float], after: float, limit: float) -> Optional[float]:
    """返回 (after, limit] 区间内最近的镜头切点，用于避免把完整镜头从中间剪断。"""
    if limit <= after:
        return None
    for c in scene_cuts:
        if after + 0.02 < c <= limit + 1e-6:
            return float(c)
    return None


def plan_clip_window(
    *,
    start: float,
    script_end: float,
    tts_duration: Optional[float],
    ost: int,
    video_duration: float,
    scene_cuts: List[float],
    next_start: Optional[float] = None,
    max_slowdown_ratio: float = 1.25,
    max_tts_speedup: float = 1.6,
    breathing_pause: float = 0.18,
    bridge_max_gap: float = 6.0,
    cut_snap_tolerance: float = 1.5,
) -> Dict:
    """计算一个片段的安全裁剪窗口与音画适配策略。

    返回:
        clip_duration: 成片片段时长
        end: 原片裁剪结束时间
        video_speed: 画面播放速度（<1 表示轻微减速）
        tts_speed: TTS 语速倍率（>1 表示加速配音）
        fit_tts: 是否需要把 TTS 音频变速裁到 clip_duration
    """
    start = max(0.0, float(start))
    if video_duration <= 0:
        video_duration = max(script_end, start + 0.1)

    if ost == 1 or not tts_duration or tts_duration <= 0:
        end = min(max(start + 0.1, float(script_end)), video_duration)
        return {
            "clip_duration": max(0.1, end - start),
            "end": end,
            "video_speed": 1.0,
            "tts_speed": 1.0,
            "fit_tts": False,
            "reason": "original_or_no_tts",
        }

    tts_duration = float(tts_duration)
    hard_limits = [video_duration]
    nxt_scene = _next_scene_cut(scene_cuts, start)
    if nxt_scene is not None:
        hard_limits.append(nxt_scene)
    if next_start is not None and next_start > start + 0.25:
        hard_limits.append(float(next_start))
    hard_end = min(hard_limits)
    avail = max(0.25, hard_end - start)

    # 脚本自然终点（不超过下一段起点/视频结尾）：用于补齐相邻片段之间的空洞
    next_limit = (
        float(next_start)
        if (next_start is not None and next_start > start + 0.25)
        else video_duration
    )
    natural_end = min(max(start + 0.1, float(script_end)), next_limit, video_duration)

    if tts_duration <= avail + 0.05:
        # 画面还有余量时多留 0.18s 呼吸停顿（音轨末尾自然留白），避免连珠炮听感
        pause = breathing_pause if avail >= tts_duration + breathing_pause + 0.08 else 0.0
        desired = tts_duration + pause
        target = desired
        fill_limit = min(natural_end, hard_end)
        fill_dur = max(0.1, fill_limit - start)
        # 1) 相邻片段之间是连续剧情时，补到脚本终点/下一段起点，避免中间被挖掉一截；
        # 2) 否则靠近镜头切点时吸附到切点，避免把完整镜头从中间剪断。
        if fill_dur > desired + 0.02 and (fill_dur - desired) <= bridge_max_gap:
            target = fill_dur
        else:
            snap = _next_cut_within(scene_cuts, start + desired, min(hard_end, start + desired + cut_snap_tolerance))
            if snap is not None and (snap - start) > target:
                target = snap - start
        target = min(max(0.1, target), avail)
        extended = target > desired + 0.02
        if extended:
            reason = f"fits_extend+{target - desired:.2f}s"
        else:
            reason = "fits_with_pause" if pause else "fits"
        return {
            "clip_duration": target,
            "end": start + target,
            "video_speed": 1.0,
            "tts_speed": 1.0,
            "fit_tts": False,
            "reason": reason,
        }

    # 画面轻微减速（最多 1.25 倍时长）来覆盖配音，不越界
    if tts_duration <= avail * max_slowdown_ratio and avail >= 0.6:
        slow_factor = avail / tts_duration  # < 1
        return {
            "clip_duration": tts_duration,
            "end": start + avail,
            "video_speed": round(slow_factor, 4),
            "tts_speed": 1.0,
            "fit_tts": False,
            "reason": f"slow_video_{slow_factor:.2f}x",
        }

    # 加快配音并裁到可用画面长度
    speed = tts_duration / avail
    speed = max(1.0, min(max_tts_speedup, speed))
    return {
        "clip_duration": avail,
        "end": start + avail,
        "video_speed": 1.0,
        "tts_speed": round(speed, 4),
        "fit_tts": True,
        "reason": f"speedup_tts_{speed:.2f}x",
    }


def fit_audio_to_duration(src_audio: str, dst_audio: str, target_duration: float) -> str:
    """用 atempo 保调变速 + apad/atrim 把音频精确适配到目标时长，输出 wav。"""
    if target_duration <= 0:
        raise ValueError("target_duration 必须大于 0")
    if not os.path.isfile(src_audio):
        raise FileNotFoundError(src_audio)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src_audio],
        capture_output=True, text=True, timeout=60,
    )
    src_dur = float((probe.stdout or "").strip() or 0.0)
    ratio = src_dur / target_duration if src_dur > 0 else 1.0
    filters = []
    a = max(0.5, min(2.0, ratio))
    while a > 2.0:
        filters.append("atempo=2.0")
        a /= 2.0
    if abs(a - 1.0) > 0.005:
        filters.append(f"atempo={a:.4f}")
    filters.append("apad")
    filters.append(f"atrim=0:{target_duration:.4f}")
    filters.append("asetpts=PTS-STARTPTS")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src_audio,
        "-af", ",".join(filters), "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", dst_audio,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not os.path.isfile(dst_audio):
        raise RuntimeError(f"TTS 时长适配失败: {(r.stderr or '')[-200:]}")
    return dst_audio
