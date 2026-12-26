"""在线预览截取片段：把用户选好的起止时间裁成标准 H.264 MP4 落到媒体库上传目录。"""

import os
import re
import signal
import subprocess
import threading
import time

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"

# 常见分辨率档位：值为目标最长边像素上限（只缩小、不放大低清素材）
RESOLUTION_LIMITS = {
    "2160p": 3840,   # 4K 原分辨率上限
    "1080p": 1920,   # 1080P 全高清
    "720p": 1280,    # 720P 高清
    "480p": 854,     # 480P 流畅预览
}


def probe_duration(path):
    r = subprocess.run([
        FFPROBE, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", path,
    ], capture_output=True, text=True, timeout=30)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def format_hms(sec):
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    s = sec - m * 60
    return f"{m:02d}:{s:05.2f}"


def trim_video_clip(src_path, start, end, out_dir, name=None, scale_mode="1080p", timeout=900):
    """精确截取 [start, end] 区间并重新编码为 H.264 + AAC（帧级准确，前端可流式播放）。

    scale_mode: "1080p" 表示最长边不超过 1920（缩小 4K，不放大 720P）；其他值保持原分辨率。
    """
    if not src_path or not os.path.isfile(src_path):
        raise ValueError("源视频文件不存在")
    start = float(start)
    end = float(end)
    if start < 0:
        start = 0.0
    if end <= start:
        raise ValueError("终点时间必须大于起点时间")
    dur = end - start
    if dur < 0.5:
        raise ValueError("截取的片段太短（至少 0.5 秒）")
    if dur > 3600:
        raise ValueError("单次截取片段请控制在 60 分钟以内")

    src_dur = probe_duration(src_path)
    if src_dur > 0:
        if start >= src_dur - 0.1:
            raise ValueError(f"起点 {start:.2f}s 超出原片总时长 {src_dur:.2f}s")
        end = min(end, src_dur)
        dur = end - start

    os.makedirs(out_dir, exist_ok=True)
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip()).strip(" .")[:60]
    if not stem:
        base_stem = os.path.splitext(os.path.basename(src_path))[0][:40]
        stem = f"截取_{base_stem}_{int(start)}-{int(end)}s"
    if stem.lower().endswith(".mp4"):
        stem = stem[:-4]
    target = os.path.join(out_dir, stem + ".mp4")
    if os.path.exists(target):
        target = os.path.join(out_dir, f"{stem}_{int(time.time())}.mp4")

    cmd = [
        FFMPEG, "-y", "-v", "error",
        "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", src_path,
        "-map", "0:v:0", "-map", "0:a?",
    ]
    if scale_mode == "1080p":
        # 横屏最长边限 1920、竖屏高度限 1920；-2 保持比例且为偶数，不放大低分辨率素材
        cmd += ["-vf", "scale='if(gt(iw,ih),min(1920,iw),-2)':'if(gt(iw,ih),-2,min(1920,ih))',setsar=1"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", target,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0 or not os.path.isfile(target) or os.path.getsize(target) < 1024:
        raise RuntimeError("ffmpeg 截取失败: " + (r.stderr or "")[-300:])

    real_dur = probe_duration(target)
    return {
        "path": os.path.realpath(target),
        "name": os.path.basename(target),
        "size": os.path.getsize(target),
        "start": round(start, 2),
        "end": round(end, 2),
        "duration": round(real_dur or dur, 2),
        "scale_mode": scale_mode,
    }


def convert_web_compatible(src_path, out_dir, resolution="1080p", name=None, progress_cb=None, timeout=7200):
    """后台转码为网页通用 H.264 + AAC MP4（用于 H.265/HEVC 在浏览器黑屏的场景）。

    resolution: 2160p / 1080p / 720p / 480p（只缩小到对应最长边上限，不放大）。
    progress_cb(percent: float) 可选回调，按 ffmpeg out_time_us / 源时长 回报 0~99.5%。
    """
    if resolution not in RESOLUTION_LIMITS:
        raise ValueError(f"不支持的分辨率档位: {resolution}（可选 480p / 720p / 1080p / 2160p）")
    if not src_path or not os.path.isfile(src_path):
        raise ValueError("源视频文件不存在")

    src_dur = probe_duration(src_path)
    max_side = RESOLUTION_LIMITS[resolution]
    label_map = {"2160p": "4K", "1080p": "1080P", "720p": "720P", "480p": "480P"}
    label = label_map[resolution]

    os.makedirs(out_dir, exist_ok=True)
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip()).strip(" .")[:60]
    if not stem:
        base_stem = os.path.splitext(os.path.basename(src_path))[0][:40]
        stem = f"{base_stem}_网页版_{label}"
    if stem.lower().endswith(".mp4"):
        stem = stem[:-4]
    target = os.path.join(out_dir, stem + ".mp4")
    if os.path.exists(target):
        target = os.path.join(out_dir, f"{stem}_{int(time.time())}.mp4")

    # 临时文件后缀用 .tmp，避免转码中途被媒体库扫描出来；完成后原子改名为 .mp4
    tmp_out = os.path.join(out_dir, f".conv_{int(time.time())}_{os.getpid()}.tmp")
    tmp_log = tmp_out + ".log"
    cmd = [
        "nice", "-n", "10", FFMPEG, "-y", "-v", "error",
        "-progress", "pipe:1", "-nostats", "-i", src_path,
        "-map", "0:v:0", "-map", "0:a?",
        "-vf", f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))',setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-f", "mp4", tmp_out,
    ]

    timed_out = threading.Event()

    logf = open(tmp_log, "w", encoding="utf-8")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=logf, text=True, bufsize=1, start_new_session=True,
    )

    def _kill_tree():
        timed_out.set()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    timer = threading.Timer(timeout, _kill_tree)
    timer.start()
    try:
        for line in proc.stdout:
            if line.startswith("out_time_us="):
                try:
                    us = int(line.strip().split("=", 1)[1])
                    if progress_cb and src_dur > 0:
                        pct = max(0.0, min(99.5, us / 1e6 / src_dur * 100.0))
                        progress_cb(pct)
                except Exception:
                    pass
        rc = proc.wait()
    finally:
        timer.cancel()
        try:
            proc.stdout.close()
        except Exception:
            pass
        logf.close()

    if timed_out.is_set():
        try:
            os.remove(tmp_out)
        except OSError:
            pass
        raise RuntimeError(f"转码超过时间限制（{timeout}s），已终止清理")

    if rc != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) < 1024:
        err_tail = ""
        try:
            with open(tmp_log, "r", encoding="utf-8", errors="ignore") as f:
                err_tail = f.read()[-400:]
        except OSError:
            pass
        try:
            os.remove(tmp_out)
        except OSError:
            pass
        raise RuntimeError("网页版转码失败: " + (err_tail or f"ffmpeg 退出码 {rc}"))

    os.replace(tmp_out, target)
    try:
        os.remove(tmp_log)
    except OSError:
        pass
    if progress_cb:
        progress_cb(100.0)

    real_dur = probe_duration(target)
    return {
        "path": os.path.realpath(target),
        "name": os.path.basename(target),
        "size": os.path.getsize(target),
        "duration": round(real_dur or src_dur or 0, 2),
        "resolution": resolution,
    }
