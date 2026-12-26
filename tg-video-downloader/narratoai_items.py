"""把用户手动输入的解说文案解析成 NarratoAI 支持的 OST 脚本列表（纯函数，方便测试）。

OST 含义（NarratoAI 原生约定）：
- OST=0：纯 AI 解说段（生成 TTS、按配音时长裁画面、烧解说字幕）
- OST=1：纯原声段（严格按 timestamp 区间裁画面、保留原声、不生成 TTS/不烧解说字幕）
- OST=2：解说+原声混合段（同时保留原声和 TTS 配音）

手动文案语法：
- 普通一行文字                         -> AI 解说（OST=0）
- 「原声 30秒」或「原声」               -> 接上一段往后放 N 秒电视剧原话（默认 default_orig_dur）
- 「原声 00:20-01:00」                  -> 精确放原片第 20s~60s 的原声原话
- 「混音 他这时还不知道……」            -> 该段解说和原声一起放（OST=2，文案部分可带时长）
"""

import re


def fmt_ts(sec):
    sec = max(0.0, float(sec))
    ms = int(round(sec * 1000))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def parse_timecode(val):
    """解析 30 / 30秒 / 30s / 01:30 / 00:01:30 为秒数，失败返回 None。"""
    s = str(val or "").strip().lower()
    if not s:
        return None
    s = re.sub(r"(秒|s)$", "", s).strip()
    try:
        if ":" in s:
            parts = [float(p) for p in s.split(":")]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            return None
        return float(s)
    except Exception:
        return None


def classify_line(line):
    s = (line or "").strip()
    m = re.match(r"^[\[【]?(原声|混音|解说)[\]】]?\s*[:：]?\s*(.*)$", s)
    if not m:
        return None, s
    label, rest = m.group(1), m.group(2)
    kind = {"原声": "orig", "混音": "mix", "解说": "narr"}[label]
    return kind, rest.strip()


def _split_range_prefix(text):
    """若开头是 时间-时间（如 00:20-01:00），返回 (s, e, 剩余文字)，否则返回 (None, None, text)。"""
    m = re.match(r"^(\d[\d:.\s]*?(?:秒|s)?)\s*[-~—～]{1,2}\s*(\d[\d:.\s]*?(?:秒|s)?)(?:\s+|$)(.*)$", text.strip(), flags=re.S)
    if not m:
        return None, None, text.strip()
    a = parse_timecode(m.group(1))
    b = parse_timecode(m.group(2))
    if a is None or b is None:
        return None, None, text.strip()
    return a, b, m.group(3).strip()


def _est_voice_dur(text):
    # 中文 TTS 约 4.5~5 字/秒（与 NarratoAI 官方提示词 字数/5 估算接近）
    return max(2.0, round(len(text) / 4.8 + 0.4, 2))


def _make_item(idx, ost, narration, s, e, eff_dur):
    s = max(0.0, min(float(s), max(0.0, eff_dur - 0.5)))
    e = max(s + 0.5, min(float(e), eff_dur)) if eff_dur >= 0.5 else s + max(0.5, e - s)
    return {
        "_id": f"c_{idx}",
        "narration": narration,
        "OST": ost,
        "timestamp": f"{fmt_ts(s)}-{fmt_ts(e)}",
    }


def parse_manual_script_items(lines, eff_dur, default_orig_dur=60.0, start_cursor=0.0):
    """按行解析成 OST 列表；eff_dur 为可用原片时长上限。"""
    eff_dur = max(0.5, float(eff_dur or 0.0))
    default_orig_dur = max(2.0, float(default_orig_dur or 60.0))
    items = []
    cursor = max(0.0, float(start_cursor or 0.0))

    for raw in lines:
        line = (raw or "").strip()
        if not line:
            continue
        kind, rest = classify_line(line)

        if kind in ("orig", "mix"):
            s_rng, e_rng, after = _split_range_prefix(rest)
            if s_rng is not None:
                # 精确区间模式：原声 00:20-01:00 [可选解说词]
                s, e = s_rng, e_rng
                cursor = e
            else:
                # 相对时长模式：原声 30秒 / 原声 30（默认秒）/ 原声（用默认时长）
                dur = default_orig_dur
                text_part = rest
                m_dur = re.match(r"^(\d+(?:\.\d+)?)\s*(?:秒|s)?(?:\s+|$)(.*)$", rest, flags=re.S)
                m_colon_dur = re.match(r"^(\d{1,2}:\d{2}(?::\d{2})?)(?:\s+|$)(.*)$", rest, flags=re.S)
                if m_dur:
                    v = parse_timecode(m_dur.group(1))
                    if v and v > 0:
                        dur = v
                    text_part = m_dur.group(2).strip()
                elif m_colon_dur:
                    v = parse_timecode(m_colon_dur.group(1))
                    if v and v > 0:
                        dur = v
                    text_part = m_colon_dur.group(2).strip()
                s = cursor
                e = s + dur
                cursor = e
                after = text_part

            idx = len(items) + 1
            if kind == "orig":
                items.append(_make_item(idx, 1, f"播放原片{idx}", s, e, eff_dur))
            else:
                if not after:
                    raise ValueError(f"第 {idx} 行「混音」需要写上要一起播放的解说词，例如：混音 他这时还不知道…")
                items.append(_make_item(idx, 2, after, s, e, eff_dur))
            continue

        # AI 解说段（OST=0）：NarratoAI 会按实际 TTS 时长从 timestamp 起点裁剪画面
        narration = rest if kind == "narr" else line
        est = _est_voice_dur(narration)
        s = cursor
        if s >= eff_dur - 0.5:
            s = max(0.0, eff_dur - est)
        win = max(est + 2.0, 12.0)
        e = min(eff_dur, s + win)
        if e <= s + 0.5:
            e = s + 0.6
        idx = len(items) + 1
        items.append(_make_item(idx, 0, narration, s, e, eff_dur))
        cursor = s + est

    return items


def build_manual_script_items(lines, eff_dur, ost_mode="all_narration", default_orig_dur=60.0):
    """根据前端选的 ost_mode 生成完整 OST 列表。"""
    clean_lines = [str(x).strip() for x in (lines or []) if str(x).strip()]
    if ost_mode != "intro_only":
        items = parse_manual_script_items(clean_lines, eff_dur, default_orig_dur)
        if not items:
            raise ValueError("手动解说文案为空")
        return items

    # intro_only：只在开头放一段 AI 解说，后面全是电视剧原声原话
    text_parts = []
    orig_lines = []
    for ln in clean_lines:
        kind, _ = classify_line(ln)
        if kind in ("orig", "mix"):
            orig_lines.append(ln)
        else:
            # 去掉用户可能加的「解说」前缀，合并成一段完整开场解说
            _, body = classify_line(ln) if kind == "narr" else (None, ln)
            text_parts.append(body)
    intro_text = " ".join(x for x in text_parts if x).strip()
    if not intro_text:
        raise ValueError("选择「开头解说+后面原声」时，请在文案框里写一句开头解说词")

    eff_dur = max(0.5, float(eff_dur or 0.0))
    est = _est_voice_dur(intro_text)
    win = max(est + 2.0, 12.0)
    intro = _make_item(1, 0, intro_text, 0.0, min(eff_dur, win), eff_dur)

    if orig_lines:
        rest_items = parse_manual_script_items(orig_lines, eff_dur, default_orig_dur, start_cursor=est)
    else:
        orig_dur = max(2.0, float(default_orig_dur or 60.0))
        s = est
        if s >= eff_dur - 0.5:
            s = max(0.0, eff_dur - orig_dur)
        rest_items = [_make_item(2, 1, "播放原片2", s, min(eff_dur, s + orig_dur), eff_dur)]
    # 重新编号 _id，确保唯一连续
    out = [intro] + rest_items
    for i, it in enumerate(out, 1):
        it["_id"] = f"c_{i}"
    return out
