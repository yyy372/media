"""爆款视频复刻引擎（v2）：镜头检测 + 彩色指纹匹配 + 分段独立编码拼接。

改进：
- 不再用一条超大 concat filter 一次渲染几百段（会把后续片段解码帧堆在内存里导致 OOM/极慢）
- 每段独立 -ss 快速定位编码成小 mp4，再用 concat demuxer 秒拼（内存恒定、速度可控）
- 彩色空间指纹减少情景剧室内场景的误匹配；镜像仅在显著更优时启用
- 支持限制只复刻参考前 N 分钟、展示阶段进度 message
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import numpy as np

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"


def probe(path):
    r = subprocess.run([
        FFPROBE, "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate",
        "-of", "json", path,
    ], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {(r.stderr or '')[:200]}")
    data = json.loads(r.stdout or "{}")
    duration = float((data.get("format") or {}).get("duration") or 0)
    width = height = 0
    fps = 0.0
    has_audio = False
    for st in data.get("streams") or []:
        if st.get("codec_type") == "video" and not width:
            width = int(st.get("width") or 0)
            height = int(st.get("height") or 0)
            rate = st.get("r_frame_rate") or "0/1"
            try:
                a, b = rate.split("/")
                fps = float(a) / float(b) if float(b) else 0.0
            except Exception:
                fps = 0.0
        elif st.get("codec_type") == "audio":
            has_audio = True
    if not duration or not width or not height:
        raise RuntimeError("无法获取视频时长/分辨率")
    return {"duration": duration, "width": width, "height": height,
            "fps": fps or 30.0, "has_audio": has_audio}


def extract_signatures(path, duration, limit_duration=0, progress_cb=None):
    dur = min(duration, limit_duration) if limit_duration and limit_duration > 0 else duration
    if dur > 1200:
        fps = 1.0
    elif dur > 400:
        fps = 1.5
    else:
        fps = 2.0
    W, H = 16, 12
    frame_bytes = W * H * 3
    cmd = [FFMPEG, "-v", "error"]
    if limit_duration and limit_duration > 0:
        cmd += ["-t", f"{limit_duration:.2f}"]
    cmd += [
        "-i", path, "-an",
        "-vf", f"fps={fps},scale={W}:{H},format=rgb24",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=600)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"抽帧失败: {(r.stderr or b'')[-200:].decode('utf-8', 'ignore')}")
    arr = np.frombuffer(r.stdout, dtype=np.uint8)
    n = arr.size // frame_bytes
    if n <= 0:
        raise RuntimeError("视频抽帧为空")
    arr = arr[:n * frame_bytes].reshape(n, H, W, 3).astype(np.float32)

    def norm_frames(frames):
        vec = frames.reshape(n, -1)
        mean = vec.mean(axis=1, keepdims=True)
        std = vec.std(axis=1, keepdims=True) + 1e-6
        z = (vec - mean) / std
        z = z / (np.linalg.norm(z, axis=1, keepdims=True) + 1e-6)
        return z.astype(np.float32)

    normal = norm_frames(arr)
    flipped = norm_frames(arr[:, :, ::-1, :])
    return normal, flipped, fps


def detect_cuts(path, duration, threshold=0.25):
    cmd = [
        FFMPEG, "-hide_banner", "-i", path, "-an",
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-f", "null", "-",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception:
        return []
    cuts = []
    for line in (r.stderr or "").splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            t = float(m.group(1))
            if 0.08 < t < duration - 0.08:
                cuts.append(round(t, 3))
    return sorted(set(cuts))


def analyze_segments(ref_path, src_path, ref_info=None, src_info=None, max_duration=0, progress_cb=None):
    ref_info = ref_info or probe(ref_path)
    src_info = src_info or probe(src_path)
    eff_dur = ref_info["duration"]
    if max_duration and max_duration > 0:
        eff_dur = min(eff_dur, max_duration)
    if progress_cb:
        progress_cb(5, "抽取参考视频画面指纹")
    ref_sig, ref_flip, ref_fps = extract_signatures(ref_path, ref_info["duration"], eff_dur)
    if progress_cb:
        progress_cb(12, "抽取原视频画面指纹（较长素材需几十秒）")
    src_sig, src_flip, src_fps = extract_signatures(src_path, src_info["duration"], 0)
    if progress_cb:
        progress_cb(20, "检测参考视频镜头切点并匹配片段")
    cuts = [c for c in detect_cuts(ref_path, eff_dur) if c < eff_dur - 0.1]
    bounds = [0.0] + cuts + [eff_dur]
    segments = []
    for i in range(len(bounds) - 1):
        rs, re_ = bounds[i], bounds[i + 1]
        # 合并过短碎片 (<0.25s) 到上一段，避免过度碎剪
        if segments and re_ - rs < 0.25:
            prev = segments[-1]
            prev["ref_end"] = round(re_, 3)
            prev["duration"] = round(re_ - prev["ref_start"], 3)
            continue
        idxs = [j for j in range(len(ref_sig)) if rs <= j / ref_fps < re_]
        if not idxs:
            idxs = [min(len(ref_sig) - 1, int((rs + re_) / 2 * ref_fps))]
        if len(idxs) > 16:
            idxs = [idxs[int(round(k * (len(idxs) - 1) / 15))] for k in range(16)]
        ref_vecs = ref_sig[idxs]
        m = len(idxs)
        max_start = max(0, len(src_sig) - m)

        def score_for(src_mat):
            scores = np.zeros(max_start + 1, dtype=np.float32)
            for k in range(m):
                scores += src_mat[k:k + max_start + 1] @ ref_vecs[k]
            return scores / m

        s_norm = score_for(src_sig)
        s_flip = score_for(src_flip)
        bn_i = int(np.argmax(s_norm)) if len(s_norm) else 0
        bf_i = int(np.argmax(s_flip)) if len(s_flip) else 0
        bn = float(s_norm[bn_i]) if len(s_norm) else 0.0
        bf = float(s_flip[bf_i]) if len(s_flip) else 0.0

        dur = re_ - rs
        flipped = False
        if bf > bn + 0.08 and bf >= 0.55:
            best_i, best_score, flipped = bf_i, bf, True
        else:
            best_i, best_score = bn_i, bn

        # 非镜像片段要求更高置信度，避免情景剧同场景误配到片头/固定镜头
        accept_thresh = 0.55 if flipped else 0.42
        if best_score >= accept_thresh:
            src_start = best_i / src_fps
            fallback = False
        else:
            ratio = (rs / eff_dur) if eff_dur else 0
            src_start = ratio * max(0.0, src_info["duration"] - dur)
            best_score = 0.0
            fallback = True
        src_start = max(0.0, min(src_start, max(0.0, src_info["duration"] - dur)))
        segments.append({
            "index": len(segments),
            "ref_start": round(rs, 3),
            "ref_end": round(re_, 3),
            "duration": round(dur, 3),
            "src_start": round(src_start, 3),
            "src_end": round(src_start + dur, 3),
            "score": round(best_score, 3),
            "flipped": flipped,
            "fallback": fallback,
        })
    if not segments:
        raise RuntimeError("没有可剪辑的片段")
    return segments, ref_info, src_info


def _encode_chunk(src_path, seg, out_chunk, W, H, fps, use_audio):
    ss = max(0.0, float(seg["src_start"]))
    d = max(0.08, float(seg["duration"]))
    vf = "scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={fps},format=yuv420p".format(W=W, H=H, fps=fps)
    if seg.get("flipped"):
        vf = "hflip," + vf
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{ss:.3f}", "-t", f"{d:.3f}", "-i", src_path,
           "-map", "0:v:0", "-vf", vf,
           "-c:v", "libx264", "-preset", "superfast", "-crf", "23",
           "-r", f"{fps:.3f}", "-g", "60", "-pix_fmt", "yuv420p",
           "-video_track_timescale", "15360"]
    if use_audio:
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += ["-avoid_negative_ts", "make_zero", out_chunk]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not os.path.isfile(out_chunk):
        raise RuntimeError(f"片段编码失败 ({ss:.1f}s): {(r.stderr or '')[-200:]}")


def render_replica(src_path, ref_info, src_info, segments, out_path, audio_mode="source",
                   progress_cb=None, ffmpeg=FFMPEG):
    if not segments:
        raise RuntimeError("没有可剪辑的片段")
    W = int(ref_info["width"]) // 2 * 2
    H = int(ref_info["height"]) // 2 * 2
    fps = round(float(ref_info.get("fps") or 30), 3) or 30.0
    use_audio = audio_mode == "source" and src_info.get("has_audio")

    tmp_dir = tempfile.mkdtemp(prefix="viral_chunks_", dir=os.path.dirname(out_path))
    try:
        chunk_paths = []
        n = len(segments)
        for i, seg in enumerate(segments):
            cp = os.path.join(tmp_dir, f"chunk_{i:05d}.mp4")
            _encode_chunk(src_path, seg, cp, W, H, fps, use_audio)
            chunk_paths.append(cp)
            if progress_cb:
                progress_cb((i + 1) / n * 0.92, f"分段渲染 {i + 1}/{n} 段")

        if progress_cb:
            progress_cb(0.95, "拼接片段合成成片")
        list_file = os.path.join(tmp_dir, "concat.txt")
        with open(list_file, "w", encoding="utf-8") as f:
            for cp in chunk_paths:
                f.write("file '" + cp.replace("'", "'\\''") + "'\n")

        tmp_out = out_path + ".concat.mp4"
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", list_file,
               "-c", "copy", "-movflags", "+faststart", tmp_out]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            # 兜底：重编码拼接
            cmd2 = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", list_file,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
            if use_audio:
                cmd2 += ["-c:a", "aac", "-b:a", "128k"]
            cmd2 += ["-movflags", "+faststart", tmp_out]
            r2 = subprocess.run(cmd2, capture_output=True, text=True, timeout=900)
            if r2.returncode != 0:
                raise RuntimeError("拼接成片失败: " + (r2.stderr or r.stderr or "")[-200:])
        os.replace(tmp_out, out_path)
        if progress_cb:
            progress_cb(1.0, "完成")
        return out_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


class ViralManager:
    def __init__(self, store, output_dir):
        self.store = store
        self.output_dir = output_dir
        os.makedirs(output_dir, exist_ok=True)
        self.queue = []
        self.current = None
        self.cond = threading.Condition()
        self.stop_flag = False
        threading.Thread(target=self._worker, daemon=True, name="viral-worker").start()

    def enqueue(self, data):
        rid = self.store.add_viral_job(data)
        with self.cond:
            self.queue.append(rid)
            self.cond.notify_all()
        return rid

    def retry(self, rid):
        rec = self.store.get_viral_job(rid)
        if not rec:
            return None
        if rec["status"] in ("queued", "running"):
            return rec
        self.store.update_viral_job(
            rid, status="queued", progress=0, error="", message="已重新加入队列",
            output_path="", segments_json="",
        )
        # 清理上次残留的临时文件
        try:
            stale = os.path.join(self.output_dir, f"*.part.mp4")
        except Exception:
            pass
        with self.cond:
            self.queue.append(rid)
            self.cond.notify_all()
        return self.store.get_viral_job(rid)

    def _worker(self):
        while not self.stop_flag:
            with self.cond:
                while not self.queue:
                    self.cond.wait(timeout=1.0)
                rid = self.queue.pop(0)
            rec = self.store.get_viral_job(rid)
            if not rec or rec["status"] != "queued":
                continue
            self.current = rid
            self.store.update_viral_job(rid, status="running", progress=0, error="", message="开始分析…")
            try:
                def aprog(p, msg=""):
                    self.store.update_viral_job(rid, progress=round(p * 0.3, 1), message=msg)

                max_dur = float(rec.get("max_duration") or 0)
                segments, ref_info, src_info = analyze_segments(
                    rec["reference_path"], rec["source_path"], max_duration=max_dur, progress_cb=aprog,
                )
                eff_dur = min(ref_info["duration"], max_dur) if max_dur > 0 else ref_info["duration"]
                ref_info_render = dict(ref_info, duration=eff_dur)
                self.store.update_viral_job(
                    rid, segments_json=json.dumps(segments, ensure_ascii=False),
                    progress=30, message=f"匹配完成，共 {len(segments)} 个片段",
                )
                safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", rec.get("name") or f"viral_{rid}")[:60] or f"viral_{rid}"
                out_path = os.path.join(self.output_dir, f"{safe_name}_{rid}.mp4")
                if os.path.exists(out_path):
                    out_path = os.path.join(self.output_dir, f"{safe_name}_{rid}_{int(time.time())}.mp4")

                def rprog(ratio, msg=""):
                    self.store.update_viral_job(rid, progress=round(30 + ratio * 68, 1), message=msg)

                render_replica(
                    rec["source_path"], ref_info_render, src_info, segments, out_path,
                    audio_mode=rec.get("audio_mode") or "source", progress_cb=rprog,
                )
                self.store.update_viral_job(
                    rid, status="done", progress=100, message="复刻完成",
                    output_path=out_path, error="",
                )
            except Exception as e:
                print(f"[viral] job {rid} failed: {e}", flush=True)
                self.store.update_viral_job(rid, status="failed", error=str(e), message="失败")
            finally:
                self.current = None
