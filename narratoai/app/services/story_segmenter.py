"""按剧情架构把一整集拆成多个故事段落，用于“分段解说、每段独立成片”。"""

import json
import re
from typing import Callable, Dict, List, Optional

from loguru import logger

from app.services.op_detector import parse_srt_blocks, parse_clock, fmt_clock


SPLIT_PROMPT = """你是影视解说策划。下面是一集电视剧/短剧带时间戳的字幕。请根据剧情架构（起承转合、事件单元、场景转换）把整集拆成 {part_hint} 个相对独立、各自有完整小高潮的故事段落，用于分段解说成片。

要求：
1. 每段覆盖连续的剧情时间，首尾相接，不重叠、不留大段空白；按时间顺序排列。
2. 切分点放在场景转换/事件结束/新矛盾开始处，不要切在一段连续对话中间。
3. 每段给出 part(序号从1开始)、title(短标题)、start、end、summary(40-80字，概括该段核心事件与悬念)。
4. 跳过片头曲/片尾曲/前情提要/下集预告/广告等非正片区间（如果字幕里有歌词或相关字幕）。
5. 只返回严格 JSON：{{"parts":[{{"part":1,"title":"...","start":"HH:MM:SS,mmm","end":"HH:MM:SS,mmm","summary":"..."}}]}}。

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


def _slice_text_for_llm(subtitle_content: str, max_chars: int = 24000) -> str:
    text = str(subtitle_content or "")
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n\n...（后续字幕已省略）..."


def _heuristic_split(blocks: List[Dict], part_count: int, video_duration: float = 0.0) -> List[Dict]:
    """启发式切分：按时间均分，切点尽量落在字幕空档（场景/对白间隙）处。"""
    if not blocks:
        return []
    start_t = blocks[0]["start"]
    end_t = blocks[-1]["end"]
    total = max(1.0, end_t - start_t)
    if part_count <= 0:
        part_count = max(2, min(6, int(round(total / 600.0)) or 2))
    part_count = max(1, min(8, part_count))
    if part_count == 1:
        return [{
            "part": 1, "title": "完整剧情",
            "start": start_t, "end": end_t,
            "summary": "整集完整剧情",
        }]
    # 预计算所有字幕间隙
    gaps = []
    for i in range(len(blocks) - 1):
        gs, ge = blocks[i]["end"], blocks[i + 1]["start"]
        gaps.append((ge - gs, gs, ge))
    cuts = [start_t]
    for k in range(1, part_count):
        target = start_t + total * k / part_count
        best = None
        for gap_len, gs, ge in gaps:
            dist = abs((gs + ge) / 2.0 - target)
            if dist <= 90.0 and (best is None or (gap_len, -dist) > (best[0], -best[1])):
                best = (gap_len, dist, ge)
        if best and best[2] > cuts[-1] + 30.0 and best[2] < end_t - 30.0:
            cuts.append(best[2])
        else:
            cuts.append(target)
    cuts.append(end_t)
    parts = []
    for idx in range(len(cuts) - 1):
        parts.append({
            "part": idx + 1,
            "title": f"第{idx + 1}段",
            "start": cuts[idx],
            "end": cuts[idx + 1],
            "summary": "",
        })
    return parts


def _normalize_parts(raw_parts, blocks: List[Dict], video_duration: float = 0.0) -> List[Dict]:
    if not isinstance(raw_parts, list):
        return []
    parsed: List[Dict] = []
    for it in raw_parts:
        if not isinstance(it, dict):
            continue
        s = parse_clock(it.get("start"))
        e = parse_clock(it.get("end"))
        if s is None or e is None or e <= s:
            continue
        parsed.append({
            "part": int(it.get("part") or (len(parsed) + 1)),
            "title": str(it.get("title") or f"第{len(parsed) + 1}段").strip(),
            "start": float(s),
            "end": float(e),
            "summary": str(it.get("summary") or "").strip(),
        })
    parsed.sort(key=lambda x: x["start"])
    # 去重叠、修复空洞
    cleaned: List[Dict] = []
    for p in parsed:
        if cleaned and p["start"] < cleaned[-1]["end"] - 0.05:
            # 与前一段重叠：从上一段结束处开始
            p["start"] = cleaned[-1]["end"]
        if p["end"] - p["start"] < 5.0:
            continue
        cleaned.append(p)
    # 相邻段首尾相接（小空洞并入前一段）
    for i in range(len(cleaned) - 1):
        if 0 <= cleaned[i + 1]["start"] - cleaned[i]["end"] <= 5.0:
            cleaned[i]["end"] = cleaned[i + 1]["start"]
    for i, p in enumerate(cleaned, 1):
        p["part"] = i
    return cleaned


def split_story_arcs(
    subtitle_content: str,
    *,
    llm_json_fn: Optional[Callable[[str], object]] = None,
    part_count: int = 0,
    video_duration: float = 0.0,
) -> List[Dict]:
    """按剧情架构切分整集字幕，返回 [{part,title,start,end,summary}]（秒）。"""
    blocks = parse_srt_blocks(subtitle_content or "")
    if not blocks:
        return []
    if llm_json_fn:
        try:
            part_hint = f"{int(part_count)}" if part_count and part_count > 0 else "3-5"
            prompt = SPLIT_PROMPT.replace("{part_hint}", part_hint).replace(
                "{subtitle}", _slice_text_for_llm(subtitle_content)
            )
            raw = llm_json_fn(prompt)
            data = _parse_json_loose(raw)
            parts = _normalize_parts((data or {}).get("parts") if isinstance(data, dict) else None, blocks, video_duration)
            if parts:
                # 覆盖范围校验：如果 LLM 漏掉首尾，补成覆盖整集
                if parts[0]["start"] > blocks[0]["start"] + 5:
                    parts[0]["start"] = blocks[0]["start"]
                if parts[-1]["end"] < blocks[-1]["end"] - 5:
                    parts[-1]["end"] = blocks[-1]["end"]
                return parts
        except Exception as exc:
            logger.warning(f"LLM 剧情分段失败，回退启发式切分: {exc}")
    return _heuristic_split(blocks, part_count, video_duration)


def slice_subtitle_content(subtitle_content: str, start: float, end: float) -> str:
    """截取落在 [start, end] 内的字幕块，保留原 SRT 时间戳格式。"""
    blocks = parse_srt_blocks(subtitle_content or "")
    if not blocks:
        return subtitle_content or ""
    kept = []
    for b in blocks:
        mid = (b["start"] + b["end"]) / 2.0
        if start - 0.05 <= mid <= end + 0.05:
            kept.append(b["raw"])
    return "\n\n".join(kept)


def part_duration_seconds(part: Dict) -> float:
    return max(1.0, float(part.get("end", 0)) - float(part.get("start", 0)))


def format_part_header(part: Dict) -> str:
    return (
        f"【本段剧情范围】第{part.get('part')}段《{part.get('title', '')}》"
        f"（{fmt_clock(part.get('start', 0))} - {fmt_clock(part.get('end', 0))}）：{part.get('summary', '')}"
    )
