"""脚本片段排序归一化：保留开场钩子，其余片段按视频时间顺序排列。"""

import re
from typing import Any, Dict, List, Tuple

TIMESTAMP_RANGE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*[-–~]\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def parse_timestamp_range(timestamp: Any):
    match = TIMESTAMP_RANGE_RE.search(str(timestamp or ""))
    if not match:
        return None
    values = [int(match.group(i)) for i in range(1, 9)]
    start_ms = values[0] * 3_600_000 + values[1] * 60_000 + values[2] * 1000 + values[3]
    end_ms = values[4] * 3_600_000 + values[5] * 60_000 + values[6] * 1000 + values[7]
    return start_ms, end_ms


def format_timestamp_range(start_ms: int, end_ms: int) -> str:
    def _fmt(ms: int) -> str:
        ms = max(0, int(round(ms)))
        hours, ms = divmod(ms, 3_600_000)
        minutes, ms = divmod(ms, 60_000)
        seconds, millis = divmod(ms, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

    return f"{_fmt(start_ms)}-{_fmt(end_ms)}"


def _video_sort_value(item: Dict[str, Any]) -> int:
    try:
        return int(item.get("video_id", 1) or 1)
    except (TypeError, ValueError):
        return 1


def normalize_script_item_order(items, keep_hook_first: bool = True):
    """Keep the first item as opening hook, sort the rest chronologically.

    Returns (items, stats) where stats = {"reordered": bool, "dropped": int, "trimmed": int}.
    """
    if not isinstance(items, list) or len(items) <= 1:
        return items, {"reordered": False, "dropped": 0, "trimmed": 0, "overlap_warnings": 0}

    entries: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        entries.append({
            "original_index": idx,
            "item": copy,
            "range": parse_timestamp_range(copy.get("timestamp")),
        })
    if not entries:
        return items, {"reordered": False, "dropped": 0, "trimmed": 0}

    role_mode = any(
        str(item.get("role") or "").strip().lower() in ("hook", "flashback", "main")
        for item in items if isinstance(item, dict)
    )

    if role_mode:
        # 角色模式：hook / flashback 保持原位置与原顺序，只对 main 内部按时间排序；
        # 重叠只告警不强行删除/裁切，避免锁死短视频叙事（Hook/倒叙/闪回）。
        ordered = [None] * len(entries)
        fixed_slots = []
        main_entries = []
        for idx, entry in enumerate(entries):
            role = str(entry["item"].get("role") or "").strip().lower()
            if role in ("hook", "flashback"):
                ordered[idx] = entry
                fixed_slots.append(idx)
            else:
                main_entries.append(entry)

        def main_key(entry):
            rng = entry["range"]
            video_id = _video_sort_value(entry["item"])
            if not rng:
                return (1, video_id, 0, entry["original_index"])
            return (0, video_id, rng[0], entry["original_index"])

        main_sorted = sorted(main_entries, key=main_key)
        free_slots = [i for i in range(len(entries)) if i not in set(fixed_slots)]
        for slot, entry in zip(free_slots, main_sorted):
            ordered[slot] = entry
        ordered = [e for e in ordered if e is not None]

        reordered = [entry["item"].get("_id") for entry in ordered] != [
            entry["item"].get("_id") for entry in entries
        ]

        # 仅检查 main 片段之间的时间重叠，做告警不修改
        overlap_warnings = 0
        by_video: Dict[int, List[Dict[str, Any]]] = {}
        for entry in ordered:
            role = str(entry["item"].get("role") or "main").strip().lower()
            if role == "flashback" or not entry["range"]:
                continue
            by_video.setdefault(_video_sort_value(entry["item"]), []).append(entry)
        for video_entries in by_video.values():
            video_entries.sort(key=lambda e: (e["range"][0], e["original_index"]))
            prev_end = None
            for entry in video_entries:
                start_ms, end_ms = entry["range"]
                if prev_end is not None and start_ms < prev_end:
                    overlap_warnings += 1
                prev_end = max(prev_end or 0, end_ms)

        final_entries = ordered
        dropped_ids = set()
        trimmed = 0
    else:
        hook = entries[0] if keep_hook_first else None
        rest = entries[1:] if keep_hook_first else entries[:]

        def sort_key(entry):
            rng = entry["range"]
            video_id = _video_sort_value(entry["item"])
            if not rng:
                return (1, video_id, 0, entry["original_index"])
            return (0, video_id, rng[0], entry["original_index"])

        rest_sorted = sorted(rest, key=sort_key)
        ordered = ([hook] if hook else []) + rest_sorted

        reordered = [entry["item"].get("_id") for entry in ordered] != [
            entry["item"].get("_id") for entry in entries
        ]

        # Resolve overlaps within the same video: trim the later segment's start.
        dropped_ids = set()
        trimmed = 0
        by_video: Dict[int, List[Dict[str, Any]]] = {}
        for entry in ordered:
            if not entry["range"]:
                continue
            by_video.setdefault(_video_sort_value(entry["item"]), []).append(entry)

        for video_entries in by_video.values():
            video_entries.sort(key=lambda e: (e["range"][0], e["original_index"]))
            prev_end = None
            for entry in video_entries:
                start_ms, end_ms = entry["range"]
                if prev_end is not None and start_ms < prev_end:
                    new_start = prev_end
                    if end_ms - new_start < 300:
                        dropped_ids.add(id(entry))
                        continue
                    entry["range"] = (new_start, end_ms)
                    entry["item"]["timestamp"] = format_timestamp_range(new_start, end_ms)
                    trimmed += 1
                prev_end = max(prev_end or 0, entry["range"][1])

        final_entries = [entry for entry in ordered if id(entry) not in dropped_ids]
        overlap_warnings = 0

    final_items = []
    for new_id, entry in enumerate(final_entries, start=1):
        item = entry["item"]
        item["_id"] = new_id
        if item.get("OST") == 1:
            narration = str(item.get("narration", "") or "").strip()
            if not narration or narration.startswith("播放原片"):
                item["narration"] = f"播放原片+{new_id}"
        final_items.append(item)

    stats = {
        "reordered": bool(reordered),
        "dropped": len(dropped_ids),
        "trimmed": trimmed,
        "overlap_warnings": overlap_warnings,
    }
    return final_items, stats
