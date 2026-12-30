"""按剧情架构把一整集拆成多个故事段落，用于“分段解说、每段独立成片”。"""

import json
import re
from typing import Callable, Dict, List, Optional

from loguru import logger

from app.services.op_detector import parse_srt_blocks, parse_clock, fmt_clock


SPLIT_PROMPT = """你是影视解说策划。下面是一集电视剧/短剧带时间戳的字幕。请根据剧情架构（起承转合、事件单元、场景转换）把整集拆成若干个相对独立、各自有完整小高潮的故事段落，用于分段解说成片。

分段数量要求：
{part_hint}

要求：
1. 每段覆盖连续的剧情时间，首尾相接，不重叠、不留大段空白；按时间顺序排列。
2. 切分点放在场景转换/事件结束/新矛盾开始处，不要切在一段连续对话中间；每段要有相对完整的事件起落，不要让观众觉得剧情被突兀截断。
3. 每段给出 part(序号从1开始)、title(短标题)、start、end、summary(40-80字，概括该段核心事件与悬念)。
4. 跳过片头曲/片尾曲/前情提要/下集预告/广告等非正片区间（如果字幕里有歌词或相关字幕）。
5. 只返回严格 JSON：{"parts":[{"part":1,"title":"...","start":"HH:MM:SS,mmm","end":"HH:MM:SS,mmm","summary":"..."}]}。

字幕：
{subtitle}"""


def build_split_prompt(subtitle_content: str, part_count: int = 0, target_duration_minutes: float = 0.0) -> str:
    """构造按剧情架构分段的提示词。part_count=0 时由 LLM 按剧情自行判断段数，不机械按时间均分。"""
    if part_count and int(part_count) > 0:
        part_hint = f"固定拆成 {int(part_count)} 段（切分点仍按剧情架构确定，不要按时间均分）。"
    else:
        part_hint = (
            "由你根据剧情架构自行判断分成几段：先理解整集讲了哪几个完整事件/起承转合，"
            "再在自然的故事节点切分；不要机械按时间均分，也不要为了凑时长硬切。"
        )
        if target_duration_minutes and float(target_duration_minutes) > 0:
            part_hint += (
                f"每段成片目标时长约 {float(target_duration_minutes):g} 分钟（软目标，可上下浮动约 20%~25%）；"
                "原片占比高时成片时长≈原片时长，因此每段的原片时间范围也要尽量接近这个目标时长。"
                "不要把开头切成几个很短的段落、最后留一个超长段落；段数和切点仍以剧情自然节点为准。"
            )
    return (
        SPLIT_PROMPT.replace("{part_hint}", part_hint)
        .replace("{subtitle}", _slice_text_for_llm(subtitle_content))
    )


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


def _heuristic_split(
    blocks: List[Dict],
    part_count: int,
    video_duration: float = 0.0,
    target_duration_minutes: float = 0.0,
) -> List[Dict]:
    """启发式切分：优先在字幕空档（场景/对白间隙）处切分，而不是机械均分。"""
    if not blocks:
        return []
    start_t = blocks[0]["start"]
    end_t = blocks[-1]["end"]
    total = max(1.0, end_t - start_t)
    if part_count <= 0:
        # 自动模式：按较大的字幕空档（更像场景转换）挑切点，段数由自然切点决定
        gaps = []
        for i in range(len(blocks) - 1):
            gs, ge = blocks[i]["end"], blocks[i + 1]["start"]
            gaps.append((ge - gs, gs, ge))
        if not gaps:
            return [{"part": 1, "title": "完整剧情", "start": start_t, "end": end_t, "summary": "整集完整剧情"}]
        min_part = max(120.0, min(600.0, float(target_duration_minutes or 0) * 60 * 0.6 or 180.0))
        cuts = [start_t, end_t]
        for glen, gs, ge in sorted(gaps, reverse=True):
            if len(cuts) >= 9:
                break
            if glen < 0.8:
                continue
            if any(abs(ge - c) < min_part for c in cuts):
                continue
            cuts.append(ge)
        cuts = sorted(cuts)
        if len(cuts) <= 2:
            return [{"part": 1, "title": "完整剧情", "start": start_t, "end": end_t, "summary": "整集完整剧情"}]
        return [
            {
                "part": idx + 1,
                "title": f"第{idx + 1}段",
                "start": cuts[idx],
                "end": cuts[idx + 1],
                "summary": "",
            }
            for idx in range(len(cuts) - 1)
        ]

    part_count = max(1, min(8, part_count))
    if part_count == 1:
        return [{
            "part": 1, "title": "完整剧情",
            "start": start_t, "end": end_t,
            "summary": "整集完整剧情",
        }]
    # 指定段数：仍把切点吸附到字幕空档，避免切在对话中间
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


def _split_part_at_gaps(part: Dict, blocks: List[Dict], target_sec: float) -> List[Dict]:
    """把一个过长段落按目标时长拆开，切点尽量落在字幕空档（场景转换）处。"""
    start = float(part.get("start", 0))
    end = float(part.get("end", 0))
    dur = max(1.0, end - start)
    n = max(2, int(round(dur / max(1.0, target_sec))))
    gaps = []
    for i in range(len(blocks) - 1):
        gs, ge = blocks[i]["end"], blocks[i + 1]["start"]
        mid = (gs + ge) / 2.0
        if start + 15.0 < mid < end - 15.0:
            gaps.append((ge - gs, gs, ge, mid))
    cuts = []
    for k in range(1, n):
        target = start + dur * k / n
        best = None
        for glen, gs, ge, mid in gaps:
            dist = abs(mid - target)
            if dist <= max(45.0, target_sec * 0.25) and (best is None or (glen, -dist) > (best[0], -best[1])):
                best = (glen, dist, ge)
        if best:
            cut = best[2]
        else:
            cut = target
        prev_cut = cuts[-1] if cuts else start
        if cut > prev_cut + target_sec * 0.45 and cut < end - target_sec * 0.45:
            cuts.append(cut)
    cuts = [start] + sorted(cuts) + [end]
    out = []
    for i in range(len(cuts) - 1):
        out.append({
            "part": 0,
            "title": part.get("title") or f"第{part.get('part', 1)}段",
            "start": cuts[i],
            "end": cuts[i + 1],
            "summary": part.get("summary", ""),
        })
    return out


def rebalance_parts(
    parts: List[Dict],
    blocks: List[Dict],
    target_duration_minutes: float = 0.0,
    min_ratio: float = 0.6,
    max_ratio: float = 1.5,
) -> List[Dict]:
    """按目标时长（软目标）平衡段落：过长段按字幕空档拆开，过短段与相邻段合并。

    只调整段落边界，不改变剧情顺序；切点仍优先落在字幕空档（场景/对白间隙）处。
    """
    target_sec = float(target_duration_minutes or 0.0) * 60.0
    if target_sec <= 0 or len(parts) <= 0:
        return parts
    parts = [dict(p) for p in parts]

    # 1) 拆开过长段落
    changed = True
    guard = 0
    while changed and guard < 6:
        changed = False
        guard += 1
        new_parts = []
        for p in parts:
            dur = float(p.get("end", 0)) - float(p.get("start", 0))
            if dur > target_sec * max_ratio and len(parts) < 12:
                subs = _split_part_at_gaps(p, blocks, target_sec)
                if len(subs) > 1:
                    new_parts.extend(subs)
                    changed = True
                    continue
            new_parts.append(p)
        parts = new_parts

    # 2) 合并过短段落
    guard = 0
    while len(parts) > 1 and guard < 24:
        guard += 1
        short_idx = [
            i for i, p in enumerate(parts)
            if (float(p.get("end", 0)) - float(p.get("start", 0))) < target_sec * min_ratio
        ]
        if not short_idx:
            break
        i = min(short_idx, key=lambda idx: float(parts[idx]["end"]) - float(parts[idx]["start"]))
        p = parts[i]
        candidates = []
        if i > 0:
            candidates.append((i - 1, float(p["end"]) - float(parts[i - 1]["start"])))
        if i < len(parts) - 1:
            candidates.append((i + 1, float(parts[i + 1]["end"]) - float(p["start"])))
        if not candidates:
            break
        candidates.sort(key=lambda x: (x[1] > target_sec * max_ratio * 1.2, x[1]))
        j, comb = candidates[0]
        if comb > target_sec * max_ratio * 1.35:
            # 合并后会过长，宁可不合并，避免把长段变得更大
            break
        if j < i:
            parts[j]["end"] = p["end"]
            parts[j]["summary"] = (str(parts[j].get("summary", "")) + " " + str(p.get("summary", ""))).strip()
            parts.pop(i)
        else:
            parts[j]["start"] = p["start"]
            parts[j]["summary"] = (str(p.get("summary", "")) + " " + str(parts[j].get("summary", ""))).strip()
            parts[j]["title"] = p.get("title") or parts[j].get("title")
            parts.pop(i)

    for idx, p in enumerate(parts, 1):
        p["part"] = idx
        p["title"] = p.get("title") or f"第{idx}段"
    return parts


def split_story_arcs(
    subtitle_content: str,
    *,
    llm_json_fn: Optional[Callable[[str], object]] = None,
    part_count: int = 0,
    video_duration: float = 0.0,
    target_duration_minutes: float = 0.0,
) -> List[Dict]:
    """按剧情架构切分整集字幕，返回 [{part,title,start,end,summary}]（秒）。

    part_count=0 时由 LLM 根据剧情架构自行判断分成几段；target_duration_minutes 只作软参考。
    """
    blocks = parse_srt_blocks(subtitle_content or "")
    if not blocks:
        return []
    if llm_json_fn:
        try:
            prompt = build_split_prompt(subtitle_content, part_count, target_duration_minutes)
            raw = llm_json_fn(prompt)
            data = _parse_json_loose(raw)
            parts = _normalize_parts((data or {}).get("parts") if isinstance(data, dict) else None, blocks, video_duration)
            if parts:
                # 覆盖范围校验：如果 LLM 漏掉首尾，补成覆盖整集
                if parts[0]["start"] > blocks[0]["start"] + 5:
                    parts[0]["start"] = blocks[0]["start"]
                if parts[-1]["end"] < blocks[-1]["end"] - 5:
                    parts[-1]["end"] = blocks[-1]["end"]
                return rebalance_parts(parts, blocks, target_duration_minutes)
        except Exception as exc:
            logger.warning(f"LLM 剧情分段失败，回退启发式切分: {exc}")
    return rebalance_parts(
        _heuristic_split(blocks, part_count, video_duration, target_duration_minutes),
        blocks,
        target_duration_minutes,
    )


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
