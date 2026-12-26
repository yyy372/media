"""媒体库视频枚举。

与 tg-video-downloader「媒体库」页使用同一批目录（TG 下载、链接下载、上传素材、
爆款复刻、AI 流水线成品、AI 解说成品），并额外兼容 NarratoAI 自己的
resource/videos 目录。目录可通过 TGVD_* 环境变量覆盖，默认值与
tg-video-downloader 保持一致。
"""

import os

from app.utils import utils

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".ts", ".m4v", ".flv")
MIN_FILE_SIZE = 1024

# (source_key, i18n label key, env var, default path)
_BUILTIN_ROOTS = (
    ("tg", "Media Source TG Downloads", "TGVD_DOWNLOAD_DIR", "/data/downloads/tg-videos"),
    ("galaxy", "Media Source Link Downloads", "TGVD_LINK_DOWNLOAD_DIR", "/data/downloads/galaxy"),
    ("upload", "Media Source Uploaded", "TGVD_UPLOAD_DIR", "/data/downloads/uploads"),
    ("viral", "Media Source Viral Remake", "TGVD_VIRAL_DIR", "/data/downloads/viral"),
    ("ai", "Media Source AI Output", "TGVD_AI_OUTPUT_DIR", "/data/downloads/ai"),
)


def media_library_roots():
    """返回媒体库根目录列表，按展示优先级排序。"""
    roots = []
    for source, label_key, env_name, default_path in _BUILTIN_ROOTS:
        path = os.environ.get(env_name) or default_path
        roots.append({"source": source, "label_key": label_key, "path": path})
    roots.append({
        "source": "narratoai",
        "label_key": "Media Source NarratoAI Output",
        "path": utils.task_dir(),
    })
    roots.append({
        "source": "resource",
        "label_key": "Media Source Resource Directory",
        "path": utils.video_dir(),
    })
    return roots


def list_media_library_videos():
    """扫描媒体库，返回视频列表（按修改时间倒序）。

    同一 inode（硬链接，例如「AI 解说」送入 resource/videos 的文件）只保留
    首次出现的那条，避免重复。
    """
    items = []
    seen_paths = set()
    seen_inodes = set()

    for root in media_library_roots():
        root_path = root["path"]
        if not root_path or not os.path.isdir(root_path):
            continue
        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames.sort()
            for filename in sorted(filenames):
                if os.path.splitext(filename)[1].lower() not in VIDEO_EXTENSIONS:
                    continue
                full_path = os.path.join(dirpath, filename)
                try:
                    stat = os.stat(full_path)
                except OSError:
                    continue
                if not os.path.isfile(full_path) or stat.st_size < MIN_FILE_SIZE:
                    continue
                real_path = os.path.realpath(full_path)
                inode_key = (stat.st_dev, stat.st_ino)
                if real_path in seen_paths or inode_key in seen_inodes:
                    continue
                seen_paths.add(real_path)
                seen_inodes.add(inode_key)
                rel_dir = os.path.relpath(dirpath, root_path)
                if rel_dir == ".":
                    rel_dir = ""
                items.append({
                    "path": real_path,
                    "name": filename,
                    "rel_dir": rel_dir,
                    "source": root["source"],
                    "label_key": root["label_key"],
                    "size": stat.st_size,
                    "mtime": int(stat.st_mtime),
                })

    items.sort(key=lambda item: -item["mtime"])
    return items


def format_file_size(num_bytes):
    size = float(num_bytes or 0)
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
    return f"{size:.2f} TB"


def format_media_library_option(item, tr=lambda key: key):
    """格式化下拉选项显示名： [来源] 子目录/文件名 · 大小"""
    label_key = item.get("label_key") or ""
    label = tr(label_key) if label_key else item.get("source", "")
    name = item.get("name", "")
    rel_dir = item.get("rel_dir") or ""
    display_path = f"{rel_dir}/{name}" if rel_dir else name
    size = format_file_size(item.get("size", 0))
    return f"[{label}] {display_path} · {size}"
