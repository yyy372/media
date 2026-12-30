"""片头曲 / 片尾曲 / 歌词 / 前情提要 / 广告等“非正片剧情区间”的检测与排除。

片头曲（OP）常见位置：
- 开头直接放片头曲；
- 冷开场：先放 1~3 分钟本集剧情，再在中间插入片头曲（最容易误剪进成片）；
- 部分剧集片尾曲、下集预告、广告也会被 ASR 识别成字幕。

因此这里采用分层检测：
1. 手动排除区间（配置/UI 填写，最高优先级）；
2. LLM 阅读字幕识别歌词/片头曲/片尾曲/预告/广告区间（能处理中段片头曲，即使字幕是歌词）；
3. 字幕空档 + 音频非静音启发式（兜底处理没有字幕的片头曲/片尾曲）；
4. 检测结果落盘缓存，脚本生成阶段和裁剪阶段都能复用，避免把片头曲剪进成片。
"""

import hashlib
import json
import os
import re
import subprocess
from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger

CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "storage", "cache", "op",
)

_TIME_LINE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?(?:[,.](\d{1,3}))?$")
_RANGE_SEP_RE = re.compile(r"\s*(?:-|~|—|–|到|至)\s*")

_TYPE_LABELS = {
    "op": "片头曲",
    "ed": "片尾曲",
    "recap": "前情提要",
    "preview": "下集预告",
    "ad": "广告/推广",
    "credits": "演职员表",
}


def _hms_to_sec(h: str, m: str, s: str, ms: str = "0") -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int((ms or "0").ljust(3, "0")[:3]) / 1000.0


def fmt_clock(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    total_ms = int(round(seconds * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_clock(value) -> Optional[float]:
    """解析 "mm:ss" / "hh:mm:ss" / "hh:mm:ss,mmm" / 纯秒数 为秒。"""
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").strip()
    if not s:
        return None
    m = _CLOCK_RE.match(s)
    if m:
        a, b, c, ms = m.group(1), m.group(2), m.group(3), m.group(4)
        if c is not None:
            return _hms_to_sec(a, b, c, ms or "0")
        # "mm:ss" 或 "ss"
        return int(a) * 60 + int(b) + (int((ms or "0").ljust(3, "0")[:3]) / 1000.0 if ms else 0.0)
    try:
        return float(s)
    except Exception:
        return None


def parse_srt_blocks(content: str) -> List[Dict]:
    """把 SRT 文本拆成带起止秒数的块列表。"""
    blocks: List[Dict] = []
    if not content:
        return blocks
    text = str(content).replace("\r\n", "\n").replace("\r", "\n")
    for raw in re.split(r"\n\s*\n", text.strip()):
        lines = [ln for ln in raw.split("\n") if ln.strip()]
        if len(lines) < 2:
            continue
        time_idx = None
        match = None
        for i, ln in enumerate(lines[:3]):
            m = _TIME_LINE_RE.search(ln)
            if m:
                time_idx = i
                match = m
                break
        if not match:
            continue
        start = _hms_to_sec(match.group(1), match.group(2), match.group(3), match.group(4))
        end = _hms_to_sec(match.group(5), match.group(6), match.group(7), match.group(8))
        body = "\n".join(lines[time_idx + 1:]).strip()
        blocks.append({
            "start": start,
            "end": max(start, end),
            "text": body,
            "raw": raw.strip(),
        })
    blocks.sort(key=lambda b: b["start"])
    return blocks


def parse_manual_ranges(value) -> List[Dict]:
    """解析手动排除区间：支持 "00:01:20-00:02:10, 00:05:00-00:05:30" 或列表。"""
    ranges: List[Dict] = []
    if not value:
        return ranges
    items = value if isinstance(value, (list, tuple)) else re.split(r"[,，;；\n]+", str(value))
    for item in items:
        if isinstance(item, dict):
            s = parse_clock(item.get("start"))
            e = parse_clock(item.get("end"))
            rtype = str(item.get("type") or "op")
        else:
            text = str(item or "").strip()
            if not text:
                continue
            parts = _RANGE_SEP_RE.split(text, maxsplit=1)
            if len(parts) != 2:
                continue
            s = parse_clock(parts[0])
            e = parse_clock(parts[1])
            rtype = "manual"
        if s is None or e is None or e <= s:
            continue
        ranges.append({
            "start": float(s),
            "end": float(e),
            "type": rtype,
            "reason": "手动排除区间",
            "confidence": 1.0,
        })
    return ranges


def probe_duration(video_path: str) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=60,
        )
        return float((r.stdout or "").strip() or 0.0)
    except Exception:
        return 0.0


def _audio_has_sound(video_path: str, start: float, end: float) -> bool:
    """粗略判断区间内是否有声音（避免把字幕空档但完全静音的区间当片头曲）。"""
    try:
        dur = max(0.5, min(float(end) - float(start), 120.0))
        r = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-ss", f"{max(0.0, float(start)):.3f}",
                "-t", f"{dur:.3f}", "-i", video_path, "-vn",
                "-af", "volumedetect", "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=120,
        )
        m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", r.stderr or "")
        if not m:
            return False
        return float(m.group(1)) > -50.0
    except Exception:
        return False


def _detect_gap_candidates(
    blocks: List[Dict],
    video_duration: float,
    *,
    video_path: Optional[str] = None,
    scan_limit: float = 1200.0,
    min_gap: float = 15.0,
    max_gap: float = 180.0,
) -> List[Dict]:
    """字幕空档 + 音频非静音：兜底识别没有字幕的片头曲/片尾曲。"""
    if not blocks:
        return []
    gaps: List[Tuple[float, float]] = []
    first = blocks[0]["start"]
    if first >= min_gap:
        gaps.append((0.0, first))
    for i in range(len(blocks) - 1):
        s = blocks[i]["end"]
        e = blocks[i + 1]["start"]
        if e - s >= min_gap:
            gaps.append((s, e))
    if video_duration > 0:
        last_gap = video_duration - blocks[-1]["end"]
        if last_gap >= min_gap:
            gaps.append((blocks[-1]["end"], video_duration))

    out: List[Dict] = []
    for s, e in gaps:
        if e - s < min_gap or e - s > max_gap:
            continue
        if s > scan_limit and video_duration and (video_duration - e) > 300:
            continue
        if video_path and not _audio_has_sound(video_path, s, min(e, s + 60.0)):
            continue
        is_tail = video_duration > 0 and e >= video_duration - 2.0
        out.append({
            "start": float(s),
            "end": float(e),
            "type": "ed" if is_tail else "op",
            "reason": "字幕长时间空档且区间内有声音（疑似无字幕片头曲/片尾曲）",
            "confidence": 0.55,
        })
    return out


def _build_scan_text(blocks: List[Dict], video_duration: float = 0.0) -> str:
    """控制送给 LLM 的字幕长度：前段（片头曲常出现）+ 结尾段（片尾曲/预告）。"""
    if not blocks:
        return ""
    max_chars = 24000
    parts = [b["raw"] for b in blocks]
    full = "\n\n".join(parts)
    if len(full) <= max_chars:
        return full
    head_limit = max(900.0, video_duration * 0.45 if video_duration else 1200.0)
    head = [b["raw"] for b in blocks if b["start"] <= head_limit]
    tail = [b["raw"] for b in blocks if b["start"] >= max(0.0, (video_duration or blocks[-1]["end"]) - 240.0)]
    text = "\n\n".join(head)
    if len(text) > int(max_chars * 0.75):
        text = text[: int(max_chars * 0.75)]
    tail_text = "\n\n".join(tail)
    if tail_text and tail_text not in text:
        text += "\n\n...（中间省略）...\n\n" + tail_text
    return text[:max_chars]


_OP_DETECT_PROMPT = """下面是一部影视剧某一集带时间戳的字幕文本（可能包含片头曲/片尾曲歌词、前情提要、下集预告、广告、演职员表）。
请找出所有“非正片剧情”的时间区间，类型包括：
- op：片头曲/主题曲（经常插在开头一小段本集剧情之后的中段，歌词字幕往往连续多行短句、语义像歌词、与前后对白剧情不连贯）
- ed：片尾曲/片尾字幕
- recap：前情提要
- preview：下集预告
- ad：广告/赞助口播/平台推广
- credits：演职员表

判断要点：
1. 连续多行歌词式短句（押韵、抒情、重复、没有对话对象）大概率是片头曲/片尾曲，即使字幕没有写“片头曲”三个字，也要识别出来。
2. 区间尽量完整覆盖整段歌词/片头曲：从第一句歌词式短句开始，到最后一句歌词结束（即使中间夹着一两句对白/旁白，也要整体包含；前后可各多留 1-2 秒）。
3. 片头曲经常插在开头一小段本集剧情之后的中段，不要只识别片头 0 秒附近的区间。
4. 只返回真正非正片剧情的区间，不要误伤正常对白。

只返回严格 JSON：
{"ranges": [{"type": "op|ed|recap|preview|ad|credits", "start": "HH:MM:SS,mmm", "end": "HH:MM:SS,mmm", "confidence": 0.0, "reason": "..."}]}
没有则返回 {"ranges": []}。

字幕：
{subtitle}"""


def _parse_json_loose(raw) -> Optional[Dict]:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def _detect_llm_candidates(
    blocks: List[Dict],
    llm_json_fn: Callable[[str], object],
    video_duration: float = 0.0,
) -> List[Dict]:
    if not blocks or not llm_json_fn:
        return []
    scan_text = _build_scan_text(blocks, video_duration)
    if not scan_text:
        return []
    try:
        raw = llm_json_fn(_OP_DETECT_PROMPT.replace("{subtitle}", scan_text))
        data = _parse_json_loose(raw)
        items = (data or {}).get("ranges") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        out: List[Dict] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            s = parse_clock(it.get("start"))
            e = parse_clock(it.get("end"))
            if s is None or e is None or e <= s:
                continue
            try:
                conf = float(it.get("confidence", 0.8))
            except Exception:
                conf = 0.8
            if conf < 0.45:
                continue
            rtype = str(it.get("type") or "op").strip().lower()
            if rtype not in _TYPE_LABELS:
                rtype = "op"
            out.append({
                "start": float(s),
                "end": float(e),
                "type": rtype,
                "reason": str(it.get("reason") or "LLM 识别为非正片剧情区间"),
                "confidence": conf,
            })
        return out
    except Exception as exc:
        logger.warning(f"LLM 识别片头曲/非剧情区间失败（忽略）: {exc}")
        return []


def _snap_ranges_to_blocks(ranges: List[Dict], blocks: List[Dict], pad: float = 0.3) -> List[Dict]:
    """把区间边界吸附到相邻字幕块，尽量完整覆盖歌词，前后各留一点余量。"""
    if not blocks:
        return ranges
    out = []
    for r in ranges:
        s, e = float(r["start"]), float(r["end"])
        new_s, new_e = s, e
        # 如果区间边界落在某个字幕块中间，扩展到该块起点/终点（只基于原始边界判断一次，避免连锁扩张）
        for b in blocks:
            if b["start"] < s < b["end"]:
                new_s = min(s, b["start"])
            if b["start"] < e < b["end"]:
                new_e = max(e, b["end"])
        new_s = max(0.0, new_s - pad)
        new_e = new_e + pad
        out.append({**r, "start": new_s, "end": new_e})
    return out


def merge_ranges(ranges: List[Dict], max_gap: float = 1.5) -> List[Dict]:
    """合并重叠/相邻区间，保留最高置信度与主要类型。"""
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda r: (r["start"], r["end"]))
    merged: List[Dict] = []
    for r in ordered:
        if not merged:
            merged.append(dict(r))
            continue
        last = merged[-1]
        if r["start"] <= last["end"] + max_gap:
            last["end"] = max(last["end"], r["end"])
            if r.get("confidence", 0) > last.get("confidence", 0):
                last["confidence"] = r.get("confidence", 0)
                last["type"] = r.get("type", last.get("type"))
            if r.get("reason") and r["reason"] not in str(last.get("reason", "")):
                last["reason"] = f"{last.get('reason', '')}；{r['reason']}".strip("；")
        else:
            merged.append(dict(r))
    return merged


def _cache_key(video_path: Optional[str], subtitle_sig: str) -> str:
    sig = f"{os.path.abspath(video_path) if video_path else 'novideo'}|{subtitle_sig}"
    try:
        if video_path and os.path.isfile(video_path):
            st = os.stat(video_path)
            sig += f"|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        pass
    return hashlib.md5(sig.encode("utf-8")).hexdigest()


def _latest_path(video_path: str) -> str:
    try:
        st = os.stat(video_path)
        sig = f"{os.path.abspath(video_path)}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        sig = os.path.abspath(video_path)
    return os.path.join(CACHE_DIR, "latest_" + hashlib.md5(sig.encode("utf-8")).hexdigest() + ".json")


def _save_cache(cache_file: str, ranges: List[Dict], video_path: Optional[str] = None) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        payload = [{"start": r["start"], "end": r["end"], "type": r.get("type", "op"),
                    "reason": r.get("reason", ""), "confidence": r.get("confidence", 0.8)} for r in ranges]
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        if video_path:
            with open(_latest_path(video_path), "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
    except Exception as exc:
        logger.debug(f"保存片头曲检测缓存失败: {exc}")


def _load_cache_file(path: str) -> Optional[List[Dict]]:
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return None
        return [r for r in data if isinstance(r, dict) and "start" in r and "end" in r]
    except Exception:
        return None


def detect_non_story_ranges(
    subtitle_content: Optional[str] = None,
    *,
    video_path: Optional[str] = None,
    video_duration: Optional[float] = None,
    llm_json_fn: Optional[Callable[[str], object]] = None,
    manual_ranges: Optional[List[Dict]] = None,
    use_cache: bool = True,
) -> List[Dict]:
    """检测片头曲/片尾曲/歌词/广告等非剧情区间。

    返回 [{start, end, type, reason, confidence}]（秒）。
    """
    manual = list(manual_ranges or []) + get_manual_ranges_from_config()
    if video_duration is None and video_path:
        video_duration = probe_duration(video_path)
    video_duration = float(video_duration or 0.0)

    blocks = parse_srt_blocks(subtitle_content or "")
    sub_sig = hashlib.md5(str(subtitle_content or "").encode("utf-8")).hexdigest() if subtitle_content else "nosub"
    cache_file = os.path.join(CACHE_DIR, _cache_key(video_path, sub_sig) + ".json")

    detected: List[Dict] = []
    cache_hit = False
    if use_cache:
        cached = _load_cache_file(cache_file)
        if cached is not None:
            detected = cached
            cache_hit = True
    if not cache_hit and (blocks or video_path):
        candidates: List[Dict] = []
        candidates.extend(_detect_llm_candidates(blocks, llm_json_fn, video_duration) if llm_json_fn else [])
        candidates.extend(_detect_gap_candidates(blocks, video_duration, video_path=video_path))
        candidates = _snap_ranges_to_blocks(candidates, blocks)
        detected = merge_ranges(candidates)
        if detected:
            _save_cache(cache_file, detected, video_path)
    elif detected and video_path:
        _save_cache(cache_file, detected, video_path)

    combined = merge_ranges(manual + detected)
    # 过滤异常区间
    return [
        r for r in combined
        if float(r.get("end", 0)) - float(r.get("start", 0)) >= 5.0
    ]


def get_manual_ranges_from_config() -> List[Dict]:
    try:
        from app.config import config
        raw = config.app.get("op_exclude_ranges", "")
        return parse_manual_ranges(raw)
    except Exception:
        return []


def load_latest_video_ranges(video_path: str) -> List[Dict]:
    """读取某视频最近一次检测结果（不重新调用 LLM，用于裁剪阶段兜底防护）。"""
    ranges = get_manual_ranges_from_config()
    if not video_path:
        return ranges
    cached = _load_cache_file(_latest_path(video_path))
    if cached:
        ranges = ranges + cached
    return merge_ranges(ranges)


def format_ranges_note(ranges: List[Dict]) -> str:
    if not ranges:
        return ""
    lines = ["【需要排除的非剧情区间（片头曲/片尾曲/歌词/广告等，禁止用于解说或原声片段）】"]
    for r in ranges:
        label = _TYPE_LABELS.get(str(r.get("type") or "op"), "片头曲")
        lines.append(f"- {fmt_clock(r['start'])} - {fmt_clock(r['end'])} {label}：{r.get('reason', '')}")
    lines.append("以上区间内的字幕即使是歌词/对白，也不得作为解说依据或剪辑画面。")
    return "\n".join(lines)


def strip_subtitle_ranges(subtitle_content: str, ranges: List[Dict]) -> str:
    """从 SRT 文本中删除落在排除区间内的字幕块（避免 LLM 把片头曲歌词写进解说）。"""
    if not subtitle_content or not ranges:
        return subtitle_content or ""
    blocks = parse_srt_blocks(subtitle_content)
    if not blocks:
        return subtitle_content
    kept = []
    for b in blocks:
        mid = (b["start"] + b["end"]) / 2.0
        if any(r["start"] - 0.05 <= mid <= r["end"] + 0.05 for r in ranges):
            continue
        kept.append(b["raw"])
    return "\n\n".join(kept)


_TS_RANGE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*(?:-->|-|~|—|–)\s*"
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _parse_ts_range(timestamp: str) -> Optional[Tuple[float, float]]:
    m = _TS_RANGE_RE.search(str(timestamp or ""))
    if not m:
        return None
    s = _hms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
    e = _hms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
    return s, e


def _overlaps(s: float, e: float, r: Dict) -> float:
    return max(0.0, min(e, float(r["end"])) - max(s, float(r["start"])))


def filter_script_items(items: List[Dict], ranges: List[Dict]) -> Tuple[List[Dict], List[Dict]]:
    """过滤掉与片头曲等非剧情区间重叠的脚本片段；部分重叠时裁掉重叠部分。"""
    if not items or not ranges:
        return list(items or []), []
    filtered: List[Dict] = []
    removed: List[Dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rng = _parse_ts_range(item.get("timestamp", ""))
        if not rng:
            filtered.append(item)
            continue
        s, e = rng
        hit = [r for r in ranges if _overlaps(s, e, r) > 0.4]
        if not hit:
            filtered.append(item)
            continue
        new_s, new_e = s, e
        for r in sorted(hit, key=lambda x: x["start"]):
            rs, re_ = float(r["start"]), float(r["end"])
            # 整段都在排除区间内：删除
            if new_s >= rs - 0.05 and new_e <= re_ + 0.05:
                new_s, new_e = new_e, new_e
                break
            # 去掉区间覆盖的部分
            if new_s < rs < new_e:
                new_e = min(new_e, rs)
            if new_s < re_ < new_e:
                new_s = max(new_s, re_)
        if new_e - new_s <= 1.0:
            removed.append({
                "item": item,
                "reason": f"与片头曲/非剧情区间重叠（{fmt_clock(hit[0]['start'])}-{fmt_clock(hit[0]['end'])}）",
            })
            continue
        if abs(new_s - s) > 0.05 or abs(new_e - e) > 0.05:
            item = dict(item)
            item["timestamp"] = f"{fmt_clock(new_s)}-{fmt_clock(new_e)}"
        filtered.append(item)
    return filtered, removed
