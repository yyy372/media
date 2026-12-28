"""解说视频复刻引擎 v2：全局轨迹匹配 + 帧级精对齐 + 连续段合并 + 音频包络原声区分。"""

import gc
import json
import math
import os
import shutil
import subprocess
import tempfile
import wave

import numpy as np

from viral_replicator import FFMPEG, FFPROBE, probe

SR = 44100


def decode_audio_mono(path, start=0.0, dur=None, sr=SR, timeout=900, atempo=None):
    cmd = [FFMPEG, "-v", "error", "-ss", f"{max(0.0, float(start)):.3f}"]
    if dur is not None:
        cmd += ["-t", f"{max(0.05, float(dur)):.3f}"]
    cmd += ["-i", path, "-vn"]
    if atempo and abs(float(atempo) - 1.0) > 0.005:
        a = float(atempo)
        chain = []
        while a > 2.0:
            chain.append("atempo=2.0")
            a /= 2.0
        if a < 0.5:
            chain.append("atempo=0.5")
            a /= 0.5
        chain.append(f"atempo={a:.4f}")
        cmd += ["-filter:a", ",".join(chain)]
    cmd += ["-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=timeout).stdout
    if not raw:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _extract_sigs(path, fps, limit=0, match_ar=None, start=0.0, timeout=1800):
    W, H = 20, 14
    filters = [f"fps={fps:.3f}"]
    if match_ar:
        filters.append(f"crop='min(iw,ih*{match_ar:.6f})':'min(ih,iw/{match_ar:.6f})'")
    filters.append("crop=iw*0.84:ih*0.66:iw*0.08:ih*0.10")
    filters.append(f"scale={W}:{H},format=rgb24")
    cmd = [FFMPEG, "-v", "error", "-skip_loop_filter", "all"]
    if start and start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if limit and limit > 0:
        cmd += ["-t", f"{limit:.3f}"]
    cmd += ["-i", path, "-an", "-vf", ",".join(filters), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=timeout).stdout
    frame_bytes = W * H * 3
    n = len(raw) // frame_bytes
    if n <= 0:
        raise RuntimeError("视频抽帧为空")
    arr = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, H, W, 3).astype(np.float32)

    def norm(frames):
        vec = frames.reshape(n, -1)
        vec = (vec - vec.mean(axis=1, keepdims=True)) / (vec.std(axis=1, keepdims=True) + 1e-6)
        vec = vec / (np.linalg.norm(vec, axis=1, keepdims=True) + 1e-6)
        return vec.astype(np.float32)

    return norm(arr), norm(arr[:, :, ::-1, :])


def extract_center_signatures(path, fps, limit=0, match_ar=None):
    return _extract_sigs(path, fps, limit=limit, match_ar=match_ar)


def _viterbi_global(ref_sig, src_sig, src_flip):
    S0 = ref_sig @ src_sig.T
    S1 = ref_sig @ src_flip.T
    S = np.stack([S0, S1], axis=0).astype(np.float32)
    T, M = S0.shape
    if T <= 0 or M <= 0:
        raise RuntimeError("画面指纹为空，无法匹配")
    jump_pen, drift_pen, flip_bias = 1.6, 0.15, 0.05
    dp = np.empty((2, M), dtype=np.float32)
    dp[0] = S[0, 0]
    dp[1] = S[1, 0] - flip_bias
    back_j = np.zeros((T, 2, M), dtype=np.int32)
    back_f = np.zeros((T, 2, M), dtype=np.int8)
    ar = np.arange(M, dtype=np.int32)
    for t in range(1, T):
        j0 = int(dp[0].argmax())
        j1 = int(dp[1].argmax())
        v0 = float(dp[0, j0])
        v1 = float(dp[1, j1])
        if v0 >= v1:
            bv, bj, bf = v0 - jump_pen, j0, 0
        else:
            bv, bj, bf = v1 - jump_pen, j1, 1
        new_dp = np.empty_like(dp)
        for f in (0, 1):
            prev = dp[f]
            cv = np.full(M, bv, dtype=np.float32)
            cj = np.full(M, bj, dtype=np.int32)
            cf = np.full(M, bf, dtype=np.int8)
            vs = prev - drift_pen
            m = vs > cv
            cv = np.where(m, vs, cv)
            cj = np.where(m, ar, cj)
            cf = np.where(m, f, cf)
            if M > 2:
                v2 = prev[:-2] - drift_pen
                m2 = v2 > cv[2:]
                cv[2:] = np.where(m2, v2, cv[2:])
                cj[2:] = np.where(m2, ar[:-2], cj[2:])
                cf[2:] = np.where(m2, f, cf[2:])
            if M > 1:
                v1s = prev[:-1]
                m1 = v1s > cv[1:]
                cv[1:] = np.where(m1, v1s, cv[1:])
                cj[1:] = np.where(m1, ar[:-1], cj[1:])
                cf[1:] = np.where(m1, f, cf[1:])
            emit = S[f, t] - (flip_bias if f == 1 else 0.0)
            new_dp[f] = cv + emit
            back_j[t, f] = cj
            back_f[t, f] = cf
        dp = new_dp
    j0 = int(dp[0].argmax())
    j1 = int(dp[1].argmax())
    if dp[0, j0] >= dp[1, j1]:
        cj, cf = j0, 0
    else:
        cj, cf = j1, 1
    pj = np.zeros(T, dtype=np.int32)
    pf = np.zeros(T, dtype=np.int8)
    ps = np.zeros(T, dtype=np.float32)
    for t in range(T - 1, -1, -1):
        pj[t] = cj
        pf[t] = cf
        ps[t] = S[cf, t, cj]
        if t > 0:
            nj = int(back_j[t, cf, cj])
            nf = int(back_f[t, cf, cj])
            cj, cf = nj, nf
    return pj, pf, ps


def _path_to_runs(pj, pf, ps, ref_fps, src_fps, eff_dur):
    T = len(pj)
    runs = []
    start = 0
    for t in range(1, T + 1):
        is_break = (
            t == T
            or pf[t] != pf[t - 1]
            or not (0 <= int(pj[t]) - int(pj[t - 1]) <= 2)
        )
        if is_break:
            rs = start / ref_fps
            re_ = min(eff_dur, t / ref_fps)
            ss = pj[start] / src_fps
            se = (int(pj[t - 1]) + 1) / src_fps
            dur = re_ - rs
            if dur > 0.05:
                runs.append({
                    "ref_start": round(rs, 3),
                    "ref_end": round(re_, 3),
                    "duration": round(dur, 3),
                    "src_start": round(ss, 3),
                    "src_end": round(se, 3),
                    "flipped": bool(pf[start]),
                    "score": round(float(ps[start:t].mean()), 3),
                })
            start = t
    return runs


def _merge_runs(runs):
    if not runs:
        return []
    merged = [dict(runs[0])]
    for r in runs[1:]:
        p = merged[-1]
        gap = r["src_start"] - p["src_end"]
        same_orient = bool(r["flipped"]) == bool(p["flipped"])
        if same_orient and -0.6 <= gap <= 0.6:
            p["ref_end"] = r["ref_end"]
            p["duration"] = round(p["ref_end"] - p["ref_start"], 3)
            p["src_end"] = max(p["src_end"], r["src_end"])
            p["score"] = round((p["score"] + r["score"]) / 2.0, 3)
            p["merged_count"] = int(p.get("merged_count", 1)) + 1
        else:
            merged.append(dict(r))
    for i, m in enumerate(merged):
        m["index"] = i
        src_span = m["src_end"] - m["src_start"]
        m["speed"] = round(src_span / max(0.001, m["duration"]), 4) if m["duration"] > 0 else 1.0
    return merged


def _fine_align_segment(ref_path, src_path, seg, ref_ar, fps_fine=20.0):
    rs, re_, ss = seg["ref_start"], seg["ref_end"], seg["src_start"]
    dur = seg["duration"]
    speed0 = max(0.5, min(2.0, seg.get("speed") or 1.0))
    flipped = bool(seg.get("flipped"))

    def sig_at(path, start, length, match_ar=None, do_flip=False):
        normal, flip = _extract_sigs(path, fps_fine, length, match_ar=match_ar, start=max(0.0, start), timeout=120)
        return flip if do_flip else normal

    win = min(3.0, max(0.6, dur * 0.5))
    edge = min(0.1, dur * 0.05)
    # --- start window ---
    ref_sw_start = rs + edge
    ref_sw_len = min(win, max(0.2, dur - 2 * edge))
    try:
        ref_s = sig_at(ref_path, ref_sw_start, ref_sw_len)
        src_search_start = max(0.0, ss - 0.8)
        src_s = sig_at(src_path, src_search_start, ref_sw_len * speed0 + 1.6, ref_ar, flipped)
        m = min(len(ref_s), 40)
        ref_s_sub = ref_s[:m]
        idxs = np.round(np.arange(m) * speed0).astype(int)
        max_off = len(src_s) - int(idxs.max()) - 1 if len(idxs) else 0
        if m > 0 and max_off > 0:
            scores = np.zeros(max_off, dtype=np.float32)
            for k in range(m):
                scores += src_s[int(idxs[k]):int(idxs[k]) + max_off] @ ref_s_sub[k]
            scores /= m
            best_off = int(np.argmax(scores))
            new_ss = src_search_start + best_off / fps_fine
            start_score = float(scores[best_off])
        else:
            new_ss, start_score = ss, 0.0
    except Exception:
        new_ss, start_score = ss, 0.0

    # --- end window ---
    ref_ew_len = min(win, max(0.2, dur - 0.2))
    ref_ew_start = max(rs + 0.05, re_ - ref_ew_len)
    try:
        ref_e = sig_at(ref_path, ref_ew_start, ref_ew_len)
        m2 = min(len(ref_e), 40)
        ref_e_sub = ref_e[-m2:]
        expected_end = new_ss + dur * speed0
        exp_win_start = expected_end - ref_ew_len * speed0
        src_e_search_start = max(0.0, exp_win_start - 0.8)
        src_e = sig_at(src_path, src_e_search_start, ref_ew_len * speed0 + 1.6, ref_ar, flipped)
        idxs2 = np.round(np.arange(m2) * speed0).astype(int)
        max_off2 = len(src_e) - int(idxs2.max()) - 1 if len(idxs2) else 0
        if m2 > 0 and max_off2 > 0:
            scores2 = np.zeros(max_off2, dtype=np.float32)
            for k in range(m2):
                scores2 += src_e[int(idxs2[k]):int(idxs2[k]) + max_off2] @ ref_e_sub[k]
            scores2 /= m2
            best_off2 = int(np.argmax(scores2))
            cand_ew_start = src_e_search_start + best_off2 / fps_fine
            new_src_end = cand_ew_start + ref_ew_len * speed0
            end_score = float(scores2[best_off2])
        else:
            new_src_end, end_score = expected_end, 0.0
    except Exception:
        new_src_end, end_score = new_ss + dur * speed0, 0.0

    new_speed = (new_src_end - new_ss) / max(0.05, dur)
    if dur < 2.0:
        new_speed = 1.0
        new_src_end = new_ss + dur
    elif start_score < 0.50 or end_score < 0.50:
        if start_score < 0.50 and end_score >= 0.50:
            # 仅起点精对齐成功：按 1.0x 保持时长
            new_speed = 1.0
            new_src_end = new_ss + dur
        else:
            new_ss = ss
            new_speed = speed0 if abs(speed0 - 1.0) <= 0.006 else 1.0
            new_src_end = new_ss + dur * new_speed
    elif not (0.80 <= new_speed <= 1.25):
        new_speed = 1.0
        new_src_end = new_ss + dur
    elif abs(new_speed - 1.0) <= 0.006:
        new_speed = 1.0
        new_src_end = new_ss + dur
    if new_speed == 1.0:
        new_src_end = new_ss + dur
    return {
        "src_start": round(max(0.0, new_ss), 3),
        "src_end": round(max(new_ss + 0.05, new_src_end), 3),
        "speed": round(new_speed, 4),
        "fine_score": round((start_score + end_score) / 2.0, 3),
    }


def match_reference_shots(ref_path, src_path, ref_dur, src_dur, max_dur=0, progress_cb=None):
    eff_dur = min(ref_dur, max_dur) if max_dur and max_dur > 0 else ref_dur
    ref_info = probe(ref_path)
    ref_ar = float(ref_info["width"]) / float(ref_info["height"]) if ref_info.get("height") else None

    ref_fps = 2.0 if eff_dur <= 1200 else 1.0
    src_fps = 2.0
    if progress_cb:
        progress_cb(2, "抽取参考视频画面指纹（2fps）")
    ref_sig, _ = _extract_sigs(ref_path, ref_fps, limit=eff_dur)
    if progress_cb:
        progress_cb(10, f"抽取原视频画面指纹（{int(src_dur)} 秒素材，2fps）")
    src_sig, src_flip = _extract_sigs(src_path, src_fps, match_ar=ref_ar)
    if progress_cb:
        progress_cb(22, "全局轨迹匹配参考与原片画面（Viterbi）")
    pj, pf, ps = _viterbi_global(ref_sig, src_sig, src_flip)
    runs = _path_to_runs(pj, pf, ps, ref_fps, src_fps, eff_dur)
    if progress_cb:
        progress_cb(27, f"合并连续镜头（{len(runs)} 段轨迹 → 连续段）")
    segments = _merge_runs(runs)
    if not segments:
        raise RuntimeError("没有可剪辑的镜头")

    total_seg = len(segments)
    for i, seg in enumerate(segments):
        refined = _fine_align_segment(ref_path, src_path, seg, ref_ar)
        seg.update(refined)
        # clamp to source range
        if seg["src_start"] + seg["duration"] * seg["speed"] > src_dur:
            seg["src_start"] = max(0.0, src_dur - seg["duration"] * seg["speed"])
            seg["src_end"] = round(seg["src_start"] + seg["duration"] * seg["speed"], 3)
        seg["index"] = i
        if progress_cb and (i % 3 == 0 or i == total_seg - 1):
            progress_cb(30 + int(12 * (i + 1) / max(1, total_seg)), f"帧级精对齐镜头 {i + 1}/{total_seg}")

    # resolve residual overlaps between consecutive distinct segments
    for i in range(1, len(segments)):
        prev, cur = segments[i - 1], segments[i]
        if cur["src_start"] < prev["src_end"] - 0.05:
            overlap = prev["src_end"] - cur["src_start"]
            if overlap <= 0.6:
                prev["src_end"] = cur["src_start"]
                span = max(0.05, prev["src_end"] - prev["src_start"])
                spd = span / max(0.05, prev["duration"])
                if 0.80 <= spd <= 1.25:
                    prev["speed"] = round(spd, 4)
                else:
                    prev["speed"] = 1.0
                    prev["src_end"] = round(prev["src_start"] + prev["duration"], 3)
            else:
                cur["src_start"] = prev["src_end"]
                cur["speed"] = 1.0
                cur["src_end"] = round(cur["src_start"] + cur["duration"], 3)
    return segments


def transcribe_reference(ref_path, eff_dur, ai_cfg, work_dir, progress_cb=None):
    from faster_whisper import WhisperModel

    if progress_cb:
        progress_cb(10, "本地语音识别参考解说文案…")
    audio = decode_audio_mono(ref_path, 0.0, eff_dur, sr=16000)
    if audio.size == 0:
        raise RuntimeError("参考视频没有可识别的音频轨")
    model = WhisperModel(ai_cfg.get("asr_model") or "small", device="cpu", compute_type="int8", cpu_threads=4)
    lang = ai_cfg.get("asr_language") or "zh"
    segs_it, _ = model.transcribe(
        audio, language=lang, beam_size=5, vad_filter=True, word_timestamps=True,
        initial_prompt="以下是简体中文影视解说视频，包含剧情解说和原声对白。",
    )
    words = []
    last_report = 0
    for seg in segs_it:
        if progress_cb and eff_dur > 0:
            pct = int(10 + 80 * min(1.0, float(seg.end) / eff_dur))
            if pct >= last_report + 8:
                last_report = pct
                progress_cb(pct, f"本地语音识别参考解说文案…（已识别到 {seg.end:.0f}s）")
        for w in (seg.words or []):
            token = (w.word or "").strip()
            if token:
                words.append((float(w.start), float(w.end), w.word))
    del model, audio
    gc.collect()
    if not words:
        raise RuntimeError("参考视频没有识别到语音内容")

    clauses = []
    cur = []
    for w in words:
        if cur:
            gap = w[0] - cur[-1][1]
            prev = cur[-1][2].strip()
            if gap >= 0.4 or (prev and prev[-1] in "。！？!?；;"):
                clauses.append(cur)
                cur = []
        cur.append(w)
    if cur:
        clauses.append(cur)
    result = []
    for c in clauses:
        text = "".join(x[2] for x in c).strip()
        if not text:
            continue
        st = round(max(0.0, c[0][0]), 3)
        en = round(min(eff_dur, c[-1][1]), 3)
        if en - st < 0.25:
            continue
        result.append({"start": st, "end": en, "text": text})
    if progress_cb:
        progress_cb(100, f"识别到 {len(result)} 段解说/对白")
    return result


def _rms_envelope(audio, sr=8000, hop_ms=25.0):
    hop = max(1, int(sr * hop_ms / 1000.0))
    n = len(audio) // hop
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    env = np.sqrt(np.mean(audio[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    return env.astype(np.float32)


def _env_ncc(a, b):
    n = min(len(a), len(b))
    if n < 4:
        return 0.0
    a = a[:n] - a[:n].mean()
    b = b[:n] - b[:n].mean()
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-6))


def _best_env_offset(ref_env, src_env, expected_idx, radius=16):
    n = len(ref_env)
    if n < 2:
        return 0, 0.0
    best_d, best_v = 0, -2.0
    for d in range(-radius, radius + 1):
        s = expected_idx + d
        if s < 0 or s + n > len(src_env):
            continue
        v = _env_ncc(ref_env, src_env[s:s + n])
        if v > best_v:
            best_d, best_v = d, v
    return best_d, max(0.0, best_v)


def _stretch_env(env, speed):
    if abs(speed - 1.0) <= 0.01 or len(env) <= 2:
        return env
    new_len = max(2, int(round(len(env) * speed)))
    return np.interp(np.linspace(0, len(env) - 1, new_len), np.arange(len(env)), env).astype(np.float32)


def align_segments_audio(ref_path, src_path, segments, eff_dur, progress_cb=None):
    """用 25ms 音频能量包络把每个镜头起点对齐到毫秒级，并记录相关度。"""
    sr = 8000
    hop_ms = 25.0
    hop_s = hop_ms / 1000.0
    ref_audio = decode_audio_mono(ref_path, 0.0, eff_dur, sr=sr)
    src_audio = decode_audio_mono(src_path, 0.0, None, sr=sr)
    ref_env = _rms_envelope(ref_audio, sr, hop_ms)
    src_env = _rms_envelope(src_audio, sr, hop_ms)
    del ref_audio, src_audio
    gc.collect()
    total = len(segments)
    for i, seg in enumerate(segments):
        speed = float(seg.get("speed") or 1.0)
        w_start = seg["ref_start"] + min(0.2, seg["duration"] * 0.1)
        w_len = min(8.0, max(0.5, seg["duration"] - 0.4))
        r0 = int(round(w_start / hop_s))
        r1 = min(len(ref_env), r0 + int(round(w_len / hop_s)))
        r0 = max(0, min(r0, max(0, r1 - 2)))
        ref_w = ref_env[r0:r1]
        ref_cmp = _stretch_env(ref_w, speed)
        expected_src_t = seg["src_start"] + (w_start - seg["ref_start"]) * speed
        expected_idx = int(round(expected_src_t / hop_s))
        radius = int(round(0.5 / hop_s))
        delta, ncc = _best_env_offset(ref_cmp, src_env, expected_idx, radius)
        seg["audio_ncc"] = round(ncc, 3)
        if ncc >= 0.60:
            new_start = max(0.0, seg["src_start"] + delta * hop_s)
            seg["src_start"] = round(new_start, 3)
            seg["src_end"] = round(new_start + seg["duration"] * speed, 3)
        if progress_cb and (i % 5 == 0 or i == total - 1):
            progress_cb(10 + int(90 * (i + 1) / max(1, total)), f"音频对齐镜头 {i + 1}/{total}")
    return segments


def classify_clauses(ref_path, src_path, clauses, segments, eff_dur, progress_cb=None):
    """按能量包络相关度区分参考片里的解说与原片原声。"""
    sr = 8000
    hop_ms = 25.0
    hop_s = hop_ms / 1000.0
    ref_audio = decode_audio_mono(ref_path, 0.0, eff_dur, sr=sr)
    src_audio = decode_audio_mono(src_path, 0.0, None, sr=sr)
    ref_env = _rms_envelope(ref_audio, sr, hop_ms)
    src_env = _rms_envelope(src_audio, sr, hop_ms)
    del ref_audio, src_audio
    gc.collect()
    total = len(clauses)
    for ci, clause in enumerate(clauses):
        seg = next(
            (s for s in segments if s["ref_start"] <= clause["start"] < s["ref_end"]),
            segments[-1] if segments else None,
        )
        if seg:
            speed = float(seg.get("speed") or 1.0)
            expected_src = seg["src_start"] + (clause["start"] - seg["ref_start"]) * speed
        else:
            speed = 1.0
            expected_src = 0.0
        r0 = int(round(clause["start"] / hop_s))
        r1 = min(len(ref_env), max(r0 + 2, int(round(clause["end"] / hop_s))))
        r0 = max(0, min(r0, max(0, r1 - 2)))
        ref_w = _stretch_env(ref_env[r0:r1], speed)
        expected_idx = int(round(expected_src / hop_s))
        radius = int(round(0.4 / hop_s))
        delta, ncc = _best_env_offset(ref_w, src_env, expected_idx, radius)
        dur_c = clause["end"] - clause["start"]
        is_orig = ncc >= 0.62 or (ncc >= 0.50 and dur_c <= 1.5 and len(clause["text"]) <= 8)
        if is_orig:
            clause["kind"] = "original"
            clause["src_time"] = round(max(0.0, expected_src + delta * hop_s), 3)
        else:
            clause["kind"] = "narration"
            clause["src_time"] = 0.0
        clause["ncc"] = round(ncc, 3)
        if progress_cb and (ci % 10 == 0 or ci == total - 1):
            progress_cb(10 + int(90 * (ci + 1) / max(1, total)), f"识别解说/原声片段 {ci + 1}/{total}")
    return clauses


def _fit_audio_len(audio, target_samples, wav_path=None, sr=SR):
    if target_samples <= 0:
        return audio[:0]
    if len(audio) <= target_samples:
        return np.pad(audio, (0, target_samples - len(audio)))
    ratio = len(audio) / float(target_samples)
    if ratio <= 1.03:
        return audio[:target_samples]
    if wav_path:
        tmp = wav_path + ".fit.wav"
        a = min(2.0, ratio)
        chain = []
        while a > 2.0:
            chain.append("atempo=2.0")
            a /= 2.0
        chain.append(f"atempo={a:.4f}")
        subprocess.run([
            FFMPEG, "-y", "-v", "error", "-i", wav_path,
            "-filter:a", ",".join(chain), "-ac", "1", "-ar", str(sr), tmp,
        ], capture_output=True, timeout=120)
        if os.path.isfile(tmp):
            fitted = decode_audio_mono(tmp, 0.0, None, sr=sr)
            try:
                os.remove(tmp)
            except OSError:
                pass
            if len(fitted) < target_samples:
                return np.pad(fitted, (0, target_samples - len(fitted)))
            return fitted[:target_samples]
    return audio[:target_samples]


def _apply_duck(timeline, s0, n, gain=0.12, ramp_ms=120.0, sr=SR):
    region = timeline[s0:s0 + n]
    if n <= 0:
        return
    ramp_n = min(int(ramp_ms / 1000.0 * sr), n // 2)
    if ramp_n > 4:
        ramp = np.linspace(1.0, gain, ramp_n, dtype=np.float32)
        region[:ramp_n] *= ramp
        region[-ramp_n:] *= ramp[::-1]
        if n > 2 * ramp_n:
            region[ramp_n:-ramp_n] *= gain
    else:
        region *= gain


def _apply_fade(audio, ms=12.0, sr=SR):
    n = min(int(ms / 1000.0 * sr), len(audio) // 2)
    if n > 2:
        audio[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)
        audio[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)
    return audio


def build_timeline_audio(shots, clauses, src_path, ref_dur, ai_cfg, work_dir, tts_fn, progress_cb=None):
    total = int(math.ceil(ref_dur * SR))
    timeline = np.zeros(total, dtype=np.float32)

    for shot in shots:
        s0 = int(round(shot["ref_start"] * SR))
        s1 = min(total, int(round(shot["ref_end"] * SR)))
        n = s1 - s0
        if n <= 0:
            continue
        speed = float(shot.get("speed") or 1.0)
        src_dur = (n / float(SR)) * speed
        src_audio = decode_audio_mono(src_path, shot["src_start"], src_dur, sr=SR, atempo=speed if abs(speed - 1.0) > 0.005 else None)
        if len(src_audio) < n:
            src_audio = np.pad(src_audio, (0, n - len(src_audio)))
        timeline[s0:s1] = src_audio[:n]

    for ci, clause in enumerate(clauses):
        cs = max(0.0, clause["start"])
        ce = min(ref_dur, clause["end"])
        if ce - cs <= 0.1:
            continue
        s0 = int(round(cs * SR))
        n = int(round((ce - cs) * SR))
        if s0 >= total:
            continue
        n = min(n, total - s0)
        if n <= 0:
            continue
        seg = next(
            (s for s in shots if s["ref_start"] <= cs < s["ref_end"]),
            shots[-1] if shots else None,
        )
        speed = float(seg.get("speed") or 1.0) if seg else 1.0
        if clause["kind"] == "original":
            src_audio = decode_audio_mono(
                src_path, clause.get("src_time", 0.0), (n / float(SR)) * speed, sr=SR,
                atempo=speed if abs(speed - 1.0) > 0.005 else None,
            )
            src_audio = _fit_audio_len(src_audio, n, sr=SR)
            timeline[s0:s0 + n] = src_audio
        else:
            _apply_duck(timeline, s0, n, gain=0.12)
            wav_path = os.path.join(work_dir, f"rep_voice_{ci}.wav")
            text = clause.get("tts_text") or clause["text"]
            tts_fn(ai_cfg, text, wav_path)
            voice = decode_audio_mono(wav_path, 0.0, None, sr=SR)
            if len(voice) == 0:
                continue
            voice = _fit_audio_len(voice, n, wav_path=wav_path, sr=SR)
            voice = _apply_fade(voice)
            timeline[s0:s0 + n] += voice
        if progress_cb and (ci % 3 == 0 or ci == len(clauses) - 1):
            progress_cb(10 + int(90 * (ci + 1) / max(1, len(clauses))), f"合成/对齐解说 {ci + 1}/{len(clauses)}")

    peak = float(np.max(np.abs(timeline))) if timeline.size else 0.0
    if peak > 0.98:
        timeline *= 0.98 / peak
    return timeline


def write_wav(path, audio, sr=SR):
    data = np.clip(audio, -1.0, 1.0)
    pcm = (data * 32767.0).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def render_shots_video(shots, src_path, out_video, W, H, fps, work_dir, progress_cb=None):
    tmp = tempfile.mkdtemp(prefix="rep_chunks_", dir=work_dir)
    parts = []
    try:
        total = len(shots)
        for i, shot in enumerate(shots):
            dur = max(0.1, float(shot["duration"]))
            speed = float(shot.get("speed") or 1.0)
            src_span = max(0.1, dur * speed)
            nframes = max(1, int(round(dur * fps)))
            out = os.path.join(tmp, f"p_{i:04d}.mp4")
            vf = []
            if shot.get("flipped"):
                vf.append("hflip")
            vf.append(f"scale={W}:{H}:force_original_aspect_ratio=increase")
            vf.append(f"crop={W}:{H}")
            vf.append("setsar=1")
            if abs(speed - 1.0) > 0.005:
                vf.append(f"setpts=PTS/{speed:.6f}")
            vf.append(f"fps={fps:.3f}")
            vf.append("format=yuv420p")
            vf.append("tpad=stop_mode=clone:stop_duration=0.5")
            cmd = [
                FFMPEG, "-y", "-v", "error",
                "-ss", f"{float(shot['src_start']):.3f}",
                "-t", f"{src_span + 0.5:.3f}",
                "-i", src_path,
                "-an", "-vf", ",".join(vf),
                "-frames:v", str(nframes),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-r", f"{fps:.3f}", "-g", "60", "-avoid_negative_ts", "make_zero", out,
            ]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if r.returncode != 0 or not os.path.isfile(out):
                raise RuntimeError(f"镜头 {i + 1} 渲染失败: " + (r.stderr or "")[-200:])
            parts.append(out)
            if progress_cb and (i % 2 == 0 or i == total - 1):
                progress_cb(5 + int(90 * (i + 1) / max(1, total)), f"渲染画面 {i + 1}/{total}")
        list_file = os.path.join(tmp, "list.txt")
        with open(list_file, "w", encoding="utf-8") as f:
            for p in parts:
                f.write("file '" + p.replace("'", "'\\''") + "'\n")
        r = subprocess.run([
            FFMPEG, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_file,
            "-c", "copy", "-movflags", "+faststart", out_video,
        ], capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("画面拼接失败: " + (r.stderr or "")[-200:])
        return out_video
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fmt_srt(sec):
    ms = int(round(max(0.0, float(sec)) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_replica_srt(clauses, path):
    lines = []
    idx = 1
    for c in clauses:
        if c.get("kind") != "narration":
            continue
        text = (c.get("tts_text") or c.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"{idx}\n{_fmt_srt(c['start'])} --> {_fmt_srt(c['end'])}\n{text}\n")
        idx += 1
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def mux_final(video_path, audio_wav, out_path, srt_path="", fps=30, font_size=18):
    cmd = [FFMPEG, "-y", "-v", "error", "-i", video_path, "-i", audio_wav]
    if srt_path and os.path.isfile(srt_path) and os.path.getsize(srt_path) > 0:
        escaped = srt_path.replace("\\", "/").replace("'", "\\'")
        vf = (
            f"subtitles='{escaped}':force_style='"
            f"FontName=Noto Sans CJK SC,FontSize={int(font_size)},PrimaryColour=&HFFFFFF&,"
            "OutlineColour=&H000000&,BorderStyle=1,Outline=1,Shadow=0,Alignment=2,MarginV=30'"
        )
        cmd += [
            "-map", "0:v:0", "-map", "1:a:0", "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        ]
    else:
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"]
    cmd += ["-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out_path]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    if r.returncode != 0 or not os.path.isfile(out_path):
        raise RuntimeError("最终合成失败: " + (r.stderr or "")[-300:])
    return out_path
