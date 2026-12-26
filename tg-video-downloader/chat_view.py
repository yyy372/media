"""把 TDLib 消息格式化成前端「聊天记录」页可直接渲染的气泡数据（纯函数，方便测试）。"""

import re
from rules import media_item

CONTENT_LABELS = {
    "messagePhoto": "图片",
    "messageAnimation": "动图/GIF",
    "messageSticker": "贴纸",
    "messageVoiceNote": "语音消息",
    "messageVideoNote": "视频消息",
    "messageAudio": "音频",
    "messageDocument": "文件",
    "messageLocation": "位置",
    "messageContact": "联系人",
}


def extract_buttons(msg):
    rows = []
    rm = msg.get("reply_markup")
    if not isinstance(rm, dict) or rm.get("@type") != "replyMarkupInlineKeyboard":
        return rows
    for r in rm.get("rows") or []:
        row_items = []
        for b in r or []:
            if not isinstance(b, dict):
                continue
            btype = b.get("type") or {}
            bt = btype.get("@type")
            item = {"text": b.get("text") or "按钮", "kind": "other", "data": "", "url": ""}
            if bt == "inlineKeyboardButtonTypeCallback":
                item["kind"] = "callback"
                item["data"] = btype.get("data") or ""
            elif bt == "inlineKeyboardButtonTypeUrl":
                item["kind"] = "url"
                item["url"] = btype.get("url") or ""
            elif bt == "inlineKeyboardButtonTypeSwitchInline":
                item["kind"] = "other"
            row_items.append(item)
        if row_items:
            rows.append(row_items)
    return rows


def _safe_link_url(url):
    u = (url or "").strip()
    if u.startswith("http://") or u.startswith("https://") or u.startswith("tg://"):
        return u
    return ""


def extract_segments(text, entities):
    """把 formattedText 的 text + entities 拆成纯文本与可点击链接片段。

    注意 TDLib 的 entity offset/length 以 UTF-16 code unit 计数（emoji 占 2 个单位），
    这里先建立 UTF-16 offset → Python 字符下标的安全映射，避免含 emoji 时切片错位。
    """
    text = text or ""
    if not text:
        return []

    total_u16 = 0
    pos_map = []
    for idx, ch in enumerate(text):
        ulen = 2 if ord(ch) > 0xFFFF else 1
        for _ in range(ulen):
            pos_map.append(idx)
        total_u16 += ulen
    pos_map.append(len(text))

    def to_py(off):
        off = int(off or 0)
        if off <= 0:
            return 0
        if off >= total_u16:
            return len(text)
        return pos_map[off]

    links = []
    for e in entities or []:
        if not isinstance(e, dict):
            continue
        etype = e.get("type") or {}
        t = etype.get("@type")
        start = to_py(e.get("offset"))
        end = to_py(int(e.get("offset") or 0) + int(e.get("length") or 0))
        if end <= start:
            continue
        seg_txt = text[start:end]
        url = ""
        if t == "textEntityTypeTextUrl":
            url = _safe_link_url(etype.get("url"))
        elif t == "textEntityTypeUrl":
            url = _safe_link_url(seg_txt)
        elif t == "textEntityTypeMention":
            uname = seg_txt.lstrip("@").strip()
            if uname and re.match(r"^[A-Za-z0-9_]{3,64}$", uname):
                url = "https://t.me/" + uname
        if url:
            links.append((start, end, url))

    links.sort(key=lambda x: x[0])
    segments = []
    cursor = 0
    for s, e, u in links:
        if s < cursor or s >= e:
            continue
        if s > cursor:
            segments.append({"type": "text", "text": text[cursor:s]})
        segments.append({"type": "link", "text": text[s:e], "url": u})
        cursor = e
    if cursor < len(text):
        segments.append({"type": "text", "text": text[cursor:]})

    # 兜底：如果实体里没有任何链接，尝试用正则把裸 http(s) 地址标成链接
    if not any(s["type"] == "link" for s in segments):
        segments = []
        last = 0
        for m in re.finditer(r"https?://[^\s<>()]+", text):
            if m.start() > last:
                segments.append({"type": "text", "text": text[last:m.start()]})
            segments.append({"type": "link", "text": m.group(0), "url": m.group(0)})
            last = m.end()
        if last < len(text):
            segments.append({"type": "text", "text": text[last:]})

    return [s for s in segments if s.get("text")]


def format_chat_message(msg, chat_title=""):
    if not isinstance(msg, dict):
        return None
    content = msg.get("content") or {}
    ctype = content.get("@type") or ""

    media = media_item(msg, chat_title)
    text = ""
    entities = None
    if ctype == "messageText":
        txt = content.get("text") or {}
        text = txt.get("text") or ""
        entities = txt.get("entities")
    else:
        txt = content.get("text")
        if isinstance(txt, dict) and txt.get("text"):
            text = txt["text"]
            entities = txt.get("entities")
        elif media and media.get("caption"):
            text = media["caption"]
            cap = content.get("caption") or {}
            entities = cap.get("entities")
        else:
            cap = content.get("caption")
            if isinstance(cap, dict) and cap.get("text"):
                text = cap["text"]
                entities = cap.get("entities")

    if not text and not media:
        if ctype == "messageDocument":
            fname = ((content.get("document") or {}).get("file_name")) or ""
            text = "[文件] " + (fname or "")
        else:
            label = CONTENT_LABELS.get(ctype)
            text = f"[{label}]" if label else ""

    return {
        "message_id": int(msg.get("id") or 0),
        "chat_id": int(msg.get("chat_id") or 0),
        "date": int(msg.get("date") or 0),
        "outgoing": bool(msg.get("is_outgoing")),
        "text": text,
        "segments": extract_segments(text, entities),
        "content_type": ctype,
        "media": media,
        "buttons": extract_buttons(msg),
    }
