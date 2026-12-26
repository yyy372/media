"""规则匹配与消息媒体解析（纯函数，方便测试）"""

import os
import re

VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".m4v",
    ".ts", ".3gp", ".wmv", ".mpeg", ".mpg", ".mts", ".m2ts",
}


def caption_text(content):
    cap = content.get("caption")
    if isinstance(cap, dict):
        return cap.get("text") or ""
    return ""


def extract_media(msg):
    """从 TDLib message 对象提取视频类媒体，不是视频返回 None。"""
    content = msg.get("content") or {}
    t = content.get("@type")
    if t == "messageVideo":
        v = content.get("video") or {}
        f = v.get("video") or {}
        if not f.get("id"):
            return None
        local = f.get("local") or {}
        return {
            "kind": "video",
            "file_id": f.get("id"),
            "size": f.get("size") or f.get("expected_size") or 0,
            "duration": v.get("duration") or 0,
            "width": v.get("width") or 0,
            "height": v.get("height") or 0,
            "file_name": v.get("file_name") or "",
            "mime": v.get("mime_type") or "",
            "caption": caption_text(content),
            "downloaded": bool(local.get("is_downloading_completed")),
            "local_path": local.get("path") or "",
        }
    if t == "messageDocument":
        d = content.get("document") or {}
        f = d.get("document") or {}
        if not f.get("id"):
            return None
        mime = d.get("mime_type") or ""
        fname = d.get("file_name") or ""
        ext = os.path.splitext(fname)[1].lower()
        if not (mime.startswith("video/") or ext in VIDEO_EXTS):
            return None
        local = f.get("local") or {}
        return {
            "kind": "document",
            "file_id": f.get("id"),
            "size": f.get("size") or f.get("expected_size") or 0,
            "duration": 0,
            "width": 0,
            "height": 0,
            "file_name": fname,
            "mime": mime,
            "caption": caption_text(content),
            "downloaded": bool(local.get("is_downloading_completed")),
            "local_path": local.get("path") or "",
        }
    return None


def media_item(msg, chat_title=""):
    media = extract_media(msg)
    if not media:
        return None
    media.update({
        "message_id": msg.get("id"),
        "chat_id": msg.get("chat_id"),
        "date": msg.get("date") or 0,
        "can_be_saved": msg.get("can_be_saved", True),
        "chat_title": chat_title,
    })
    return media


def _split_terms(s):
    if not s:
        return []
    return [x.strip().lower() for x in re.split(r"[,，\n;；]+", str(s)) if x.strip()]


def match_rule(rule, media):
    """判断一条媒体是否命中规则。rule 为 dict/Row。"""
    if media.get("kind") == "document" and not rule.get("include_documents", 1):
        return False

    text = ((media.get("caption") or "") + " " + (media.get("file_name") or "")).lower()

    kws = _split_terms(rule.get("keywords"))
    if kws and not any(k in text for k in kws):
        return False

    ex = _split_terms(rule.get("exclude_keywords"))
    if ex and any(k in text for k in ex):
        return False

    size = int(media.get("size") or 0)
    try:
        min_mb = float(rule.get("min_size_mb") or 0)
        max_mb = float(rule.get("max_size_mb") or 0)
    except (TypeError, ValueError):
        min_mb = max_mb = 0
    if min_mb > 0 and size < min_mb * 1024 * 1024:
        return False
    if max_mb > 0 and size > max_mb * 1024 * 1024:
        return False

    dur = int(media.get("duration") or 0)
    try:
        min_d = int(rule.get("min_duration") or 0)
        max_d = int(rule.get("max_duration") or 0)
    except (TypeError, ValueError):
        min_d = max_d = 0
    if min_d > 0 and dur < min_d:
        return False
    if max_d > 0 and dur > max_d:
        return False

    return True


def find_inline_callback(msg, text_contains):
    """在消息的内联键盘中找文本包含指定关键词的回调按钮，返回 data（TDLib 已是 base64 字符串）。"""
    if not text_contains:
        return None
    rm = msg.get("reply_markup")
    if not isinstance(rm, dict) or rm.get("@type") != "replyMarkupInlineKeyboard":
        return None
    needle = text_contains.strip().lower()
    for row in rm.get("rows") or []:
        for btn in row or []:
            btext = (btn.get("text") or "").strip().lower()
            btype = btn.get("type") or {}
            if needle in btext and btype.get("@type") == "inlineKeyboardButtonTypeCallback":
                return btype.get("data")
    return None
