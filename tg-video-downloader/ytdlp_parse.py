"""自建解析：使用 yt-dlp 在 VPS 本机解析链接（不依赖 galaxy 公共 API）"""

import os
import re

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")


def _clean_error(msg):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg or ""))
    msg = re.sub(r"^ERROR:\s*", "", msg.strip())
    return msg.strip()


def _hint_for(url, msg):
    low = (msg or "").lower()
    if "412" in low and ("bilibili" in url.lower() or "bilibili" in low or "bili" in low):
        return ("B 站对服务器 IP 返回 412 风控。可以把浏览器导出的 cookies 放到 "
                "data/cookies.txt（Netscape 格式）后重试，或临时切回 galaxy 公共 API 解析。")
    if "cookies" in low or "logged-in" in low or "login" in low or "sign in" in low:
        return ("该平台需要登录态，可以把浏览器导出的 cookies 放到 data/cookies.txt（Netscape 格式）后重试，"
                "或临时切回 galaxy 公共 API 解析。")
    if "unsupported url" in low:
        return "yt-dlp 暂不支持这个链接，可以临时切回 galaxy 公共 API 解析试试。"
    return ""


def parse_with_ytdlp(url, cookie_file=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "cachedir": False,
        "http_headers": {"User-Agent": UA},
    }
    if cookie_file and os.path.isfile(cookie_file):
        opts["cookiefile"] = cookie_file

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as e:
        msg = _clean_error(str(e))
        return {"success": False, "error": msg, "hint": _hint_for(url, msg)}
    except Exception as e:
        msg = _clean_error(str(e))
        return {"success": False, "error": msg, "hint": ""}

    if not info:
        return {"success": False, "error": "yt-dlp 没有返回解析结果", "hint": ""}

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            return {"success": False, "error": "播放列表为空", "hint": ""}
        info = entries[0]

    formats = info.get("formats") or []
    heights = sorted({
        int(f.get("height"))
        for f in formats
        if f.get("height") and (f.get("vcodec") or "none") != "none"
    }, reverse=True)

    options = []
    has_video = any((f.get("vcodec") or "none") != "none" for f in formats)
    has_audio = any((f.get("acodec") or "none") != "none" for f in formats)

    if has_video:
        options.append({
            "label": "最佳视频（自动最高画质）",
            "format": "bestvideo*+bestaudio/best",
            "kind": "video",
        })
        for h in heights[:6]:
            options.append({
                "label": f"{h}p",
                "format": f"bestvideo[height<={h}]+bestaudio/best[height<={h}]",
                "kind": "video",
            })
    if has_audio or not has_video:
        options.append({
            "label": "仅音频",
            "format": "bestaudio/best",
            "kind": "audio",
        })

    return {
        "success": True,
        "data": {
            "platform": info.get("extractor_key") or info.get("extractor") or "ytdlp",
            "title": info.get("title") or "",
            "url": info.get("webpage_url") or url,
            "cover": info.get("thumbnail") or "",
            "desc": info.get("description") or "",
            "duration": info.get("duration") or 0,
            "uploader": info.get("uploader") or info.get("channel") or "",
            "options": options,
            "format_count": len(formats),
            "source": "ytdlp",
        },
    }
