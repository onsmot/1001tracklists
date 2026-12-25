#!/usr/bin/env python3
"""Beat-grid and phrase-quantized DJ set boundary analyzer.

Works on real musical structure instead of arbitrary fixed-second slices:
1. Windowed beat tracking anchored on kick/low-end onsets (< 180 Hz) so BPM
   drift across long sets never breaks the grid.
2. Bar / downbeat alignment per window (kick punch + chord/vocal entry on beat 1).
3. Phrase-level features computed on every bar (4 beats):
   - Kick drum character (sub 40-90 Hz, body 90-160 Hz, click 160-400/400-1200 Hz,
     decay sharpness, kick presence).
   - Harmony & musical key (chunked Chroma CQT + Krumhansl-Schmuckler 24-key
     profiles mapped to the Camelot wheel).
   - Producer timbre (MFCC 1..12 without overall loudness c0 + spectral contrast).
   - Energy dynamics (pre-phrase hush/dip before 8/16/32-beat squares + clean drop).
4. Anti-drop suppression: if timbre, key, AND kick character match before vs
   after a hush/drop, it is treated as an intra-track breakdown instead of a cut.
5. Exact Dynamic Programming directly over the 2-bar (8-beat) phrase grid with
   bonuses for 4-bar (16-beat), 8-bar (32-beat), and 16-bar (64-beat) squares.
"""

from __future__ import annotations

import os

# Enforce single-threaded BLAS before importing numpy/scipy/librosa.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import argparse
import gc
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from export_one_set import export_set, format_cue_hms  # noqa: E402

# Krumhansl-Schmuckler major/minor key profiles (C..B)
_KS_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_KS_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]

# Pitch class index 0..11 (C..B) -> Camelot wheel number 1..12
_CAMELOT_MAJOR = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1]
_CAMELOT_MINOR = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10]


def _rotate(profile: list[float], shift: int) -> list[float]:
    n = len(profile)
    return [profile[(i - shift) % n] for i in range(n)]


def _pearson_corr(a: list[float], b: list[float]) -> float:
    n = len(a)
    if n == 0:
        return 0.0
    ma = sum(a) / n
    mb = sum(b) / n
    num = 0.0
    da = 0.0
    db = 0.0
    for x, y in zip(a, b):
        dx = x - ma
        dy = y - mb
        num += dx * dy
        da += dx * dx
        db += dy * dy
    denom = math.sqrt(da * db)
    return num / denom if denom > 1e-9 else 0.0


def estimate_key_krumhansl(chroma_12: list[float]) -> tuple[int, str, float]:
    """Return (camelot_num_1_12, mode_label 'A'|'B', correlation) for a 12-bin chroma."""
    best_corr = -2.0
    best_num = 8
    best_mode = "B"
    if len(chroma_12) != 12 or sum(abs(v) for v in chroma_12) < 1e-6:
        return best_num, best_mode, 0.0

    for pc in range(12):
        maj_c = _pearson_corr(chroma_12, _rotate(_KS_MAJOR, pc))
        if maj_c > best_corr:
            best_corr = maj_c
            best_num = _CAMELOT_MAJOR[pc]
            best_mode = "B"
        min_c = _pearson_corr(chroma_12, _rotate(_KS_MINOR, pc))
        if min_c > best_corr:
            best_corr = min_c
            best_num = _CAMELOT_MINOR[pc]
            best_mode = "A"
    return best_num, best_mode, best_corr


def camelot_distance(
    key_a: tuple[int, str], key_b: tuple[int, str]
) -> float:
    """Distance on the Camelot wheel: 0 same, ~0.5 relative maj/min, 1 adjacent, up to 6."""
    num_a, mode_a = key_a
    num_b, mode_b = key_b
    raw = abs(num_a - num_b)
    ring_dist = min(raw, 12 - raw)
    if mode_a == mode_b:
        return float(ring_dist)
    if ring_dist == 0:
        return 0.5  # relative major/minor (e.g. 8A <-> 8B)
    return float(ring_dist) + 0.75


def filter_main_tracks(raw_tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Skip nested mashup/w/ lines so segmentation targets the real track count."""
    out: list[dict[str, Any]] = []
    for t in raw_tracks:
        if not isinstance(t, dict):
            continue
        title = str(t.get("title") or "").strip()
        if not title:
            continue
        lower = title.lower()
        if lower.startswith("w/") or lower.startswith("[w/"):
            continue
        out.append(dict(t))
    return out


def _decode_to_mono_wav(
    audio_path: Path, dest_wav: Path, sample_rate: int = 11025
) -> None:
    """Decode and downsample with ffmpeg (~30 MB RAM) to avoid librosa resampling OOM."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(audio_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-c:a",
            "pcm_s16le",
            str(dest_wav),
        ],
        check=True,
        timeout=300,
    )


def _compute_waveform_peaks(y: Any, buckets: int = 360) -> list[float]:
    import numpy as np

    n = len(y)
    if n == 0 or buckets <= 0:
        return []
    block = max(1, n // buckets)
    peaks: list[float] = []
    max_val = 0.001
    for i in range(buckets):
        start = i * block
        end = n if i == buckets - 1 else min(n, start + block)
        if start >= end:
            peaks.append(0.0)
            continue
        seg = y[start:end]
        stride = max(1, len(seg) // 500)
        val = float(np.max(np.abs(seg[::stride])))
        if val > max_val:
            max_val = val
        peaks.append(val)
    return [round(p / max_val, 3) for p in peaks]


def _zscore_features(mat: Any, clip: float = 4.0) -> Any:
    """Robustly standardize each feature row across time."""
    import numpy as np

    med = np.median(mat, axis=1, keepdims=True)
    mad = np.median(np.abs(mat - med), axis=1, keepdims=True)
    scale = np.where(mad > 1e-6, mad * 1.4826, np.std(mat, axis=1, keepdims=True))
    scale = np.where(scale > 1e-6, scale, 1.0)
    return np.clip((mat - med) / scale, -clip, clip).astype(np.float32, copy=False)


def _robust_norm_1d(arr: Any) -> Any:
    """Normalize a 1D score curve into roughly [-1, 1] via robust z-score + tanh."""
    import numpy as np

    x = np.asarray(arr, dtype=np.float64)
    if x.size == 0:
        return x.astype(np.float32)
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med)))
    scale = mad * 1.4826 if mad > 1e-6 else float(np.std(x))
    if scale < 1e-6:
        return np.zeros_like(x, dtype=np.float32)
    return np.tanh(((x - med) / scale) / 2.2).astype(np.float32, copy=False)


def _fold_bpm_club(bpm: float) -> float:
    """Keep detected tempo in a realistic club/electronic range [96, 156] BPM."""
    if not math.isfinite(bpm) or bpm <= 0:
        return 124.0
    while bpm < 96.0:
        bpm *= 2.0
    while bpm > 156.0:
        bpm *= 0.5
    return bpm


def _track_beats_windowed(
    y: Any, sr: int, hop_length: int
) -> tuple[Any, list[int], float]:
    """Track beats in overlapping 4-minute windows to handle BPM drift and save RAM.

    Returns ``(beat_times_sec, bar_start_beat_indices, median_bpm)``.
    """
    import librosa
    import numpy as np

    duration = float(len(y) / sr)
    win_sec = 240.0  # 4-minute windows
    step_sec = 210.0  # 30s overlap for smooth stitching
    all_beat_times: list[float] = []
    window_bpms: list[float] = []

    start_sec = 0.0
    last_beat_t = -1.0
    while start_sec < duration - 5.0:
        end_sec = min(duration, start_sec + win_sec)
        s_idx = int(round(start_sec * sr))
        e_idx = int(round(end_sec * sr))
        seg = y[s_idx:e_idx]
        if len(seg) < sr * 10:
            break

        # Compute onset envelope emphasizing rhythmic punch
        onset_env = librosa.onset.onset_strength(
            y=seg, sr=sr, hop_length=hop_length, aggregate=np.median
        )
        tempo_val, beat_frames = librosa.beat.beat_track(
            onset_envelope=onset_env,
            sr=sr,
            hop_length=hop_length,
            start_bpm=126.0,
            tightness=180,
        )
        bpm_raw = float(np.atleast_1d(tempo_val)[0]) if np.size(tempo_val) else 124.0
        bpm = _fold_bpm_club(bpm_raw)
        if 96.0 <= bpm <= 156.0:
            window_bpms.append(bpm)

        seg_beat_times = librosa.frames_to_time(beat_frames, sr=sr, hop_length=hop_length) + start_sec
        keep_from = 0.0 if start_sec == 0.0 else start_sec + 15.0
        keep_to = duration if end_sec >= duration - 1.0 else end_sec - 15.0

        min_beat_gap = 60.0 / 165.0  # never double-insert duplicate beats in overlap
        for bt in seg_beat_times:
            bt_f = float(bt)
            if keep_from <= bt_f < keep_to and bt_f - last_beat_t >= min_beat_gap:
                all_beat_times.append(bt_f)
                last_beat_t = bt_f

        if end_sec >= duration - 1.0:
            break
        start_sec += step_sec

    median_bpm = float(np.median(window_bpms)) if window_bpms else 124.0
    if len(all_beat_times) < 32:
        # Clean synthetic grid fallback at median_bpm
        beat_step = 60.0 / median_bpm
        all_beat_times = [i * beat_step for i in range(int(duration / beat_step))]

    beat_times = np.asarray(all_beat_times, dtype=np.float64)

    # Align beat grid into 4-beat bars by picking the phase (0..3) with strongest
    # low-end kick punch + onset energy on beat 1.
    beat_energies = np.zeros(len(beat_times), dtype=np.float32)
    win_samp = int(round(sr * 0.09))
    for i, bt in enumerate(beat_times):
        s = max(0, int(round(bt * sr)) - int(sr * 0.01))
        e = min(len(y), s + win_samp)
        if e > s:
            beat_energies[i] = float(np.sqrt(np.mean(y[s:e] * y[s:e])))

    # Evaluate phase per ~32-bar chunk so bar alignment stays tight if a DJ cuts mid-bar.
    bar_starts: list[int] = []
    chunk_beats = 128  # 32 bars
    for cb in range(0, len(beat_times) - 4, chunk_beats):
        ce = min(len(beat_times), cb + chunk_beats)
        best_phase = 0
        best_score = -1.0
        for ph in range(4):
            idxs = np.arange(cb + ph, ce, 4)
            if idxs.size == 0:
                continue
            sc = float(np.mean(beat_energies[idxs]))
            if sc > best_score:
                best_score = sc
                best_phase = ph
        for idx in range(cb + best_phase, ce, 4):
            if not bar_starts or idx - bar_starts[-1] >= 3:
                bar_starts.append(int(idx))

    if not bar_starts or bar_starts[0] != 0:
        bar_starts.insert(0, 0)

    return beat_times, bar_starts, median_bpm


def _extract_kick_and_bar_energy(
    y: Any, sr: int, beat_times: Any, bar_starts: list[int]
) -> tuple[Any, Any, Any, Any]:
    """Compute per-bar kick drum signature, kick presence, full RMS, and hi-hat shimmer.

    Kick signature captures 6 producer-distinct properties around every beat:
    [sub_40_90, body_90_160, punch_160_400, click_400_1200, sub_to_body_ratio, decay_sharpness].
    """
    import librosa
    import numpy as np

    n_beats = len(beat_times)
    win_len = int(round(sr * 0.16))  # 160 ms kick window (-20ms..+140ms)
    pre_samp = int(round(sr * 0.02))
    n_fft = 1024
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)
    m_sub = (freqs >= 35) & (freqs < 90)
    m_body = (freqs >= 90) & (freqs < 160)
    m_punch = (freqs >= 160) & (freqs < 400)
    m_click = (freqs >= 400) & (freqs < 1200)
    m_hi = freqs >= 2500
    window = np.hanning(win_len).astype(np.float32)

    beat_kick = np.zeros((6, n_beats), dtype=np.float32)
    beat_kick_level = np.zeros(n_beats, dtype=np.float32)
    beat_rms = np.zeros(n_beats, dtype=np.float32)
    beat_hi = np.zeros(n_beats, dtype=np.float32)

    head_end = int(round(sr * 0.06))
    chunk = 512
    for b0 in range(0, n_beats, chunk):
        b1 = min(n_beats, b0 + chunk)
        cnt = b1 - b0
        buf = np.zeros((cnt, win_len), dtype=np.float32)
        for j in range(cnt):
            center = int(round(beat_times[b0 + j] * sr))
            s = center - pre_samp
            e = s + win_len
            ys = max(0, s)
            ye = min(len(y), e)
            if ye > ys:
                buf[j, ys - s : ye - s] = y[ys:ye]
            # Beat-level RMS uses full interval until next beat (capped at 0.7s)
            nxt = (
                int(round(beat_times[b0 + j + 1] * sr))
                if b0 + j + 1 < n_beats
                else min(len(y), center + int(sr * 0.5))
            )
            e_full = min(len(y), max(center + 1, min(nxt, center + int(sr * 0.7))))
            s_full = max(0, center)
            if e_full > s_full:
                beat_rms[b0 + j] = float(np.sqrt(np.mean(y[s_full:e_full] ** 2)))

        head_e = np.sqrt(np.mean(buf[:, :head_end] ** 2, axis=1) + 1e-12)
        tail_e = np.sqrt(np.mean(buf[:, head_end:] ** 2, axis=1) + 1e-12)
        decay_sharp = np.log((head_e + 1e-5) / (tail_e + 1e-5))

        mag2 = np.abs(np.fft.rfft(buf * window, n=n_fft, axis=1)) ** 2
        e_sub = np.sqrt(np.mean(mag2[:, m_sub], axis=1) + 1e-12)
        e_body = np.sqrt(np.mean(mag2[:, m_body], axis=1) + 1e-12)
        e_punch = np.sqrt(np.mean(mag2[:, m_punch], axis=1) + 1e-12)
        e_click = np.sqrt(np.mean(mag2[:, m_click], axis=1) + 1e-12)
        e_hi = np.sqrt(np.mean(mag2[:, m_hi], axis=1) + 1e-12)
        e_low = e_sub + e_body + 1e-6

        beat_kick[0, b0:b1] = np.log1p(e_sub * 100.0)
        beat_kick[1, b0:b1] = np.log1p(e_body * 100.0)
        beat_kick[2, b0:b1] = np.log1p(e_punch * 100.0)
        beat_kick[3, b0:b1] = np.log1p(e_click * 100.0)
        beat_kick[4, b0:b1] = np.log((e_sub + 1e-5) / (e_body + 1e-5))
        beat_kick[5, b0:b1] = np.clip(decay_sharp, -3.0, 3.0)
        beat_kick_level[b0:b1] = e_low / (np.sqrt(np.mean(mag2, axis=1) + 1e-12) + 1e-6)
        beat_hi[b0:b1] = np.log1p(e_hi * 100.0)

    n_bars = len(bar_starts)
    bar_kick = np.zeros((6, n_bars), dtype=np.float32)
    bar_kick_pres = np.zeros(n_bars, dtype=np.float32)
    bar_rms = np.zeros(n_bars, dtype=np.float32)
    bar_hi = np.zeros(n_bars, dtype=np.float32)
    for i, bs in enumerate(bar_starts):
        be = bar_starts[i + 1] if i + 1 < n_bars else n_beats
        if be <= bs:
            be = min(n_beats, bs + 1)
        # Kick character uses median across beats in bar (ignore occasional snare hits).
        bar_kick[:, i] = np.median(beat_kick[:, bs:be], axis=1)
        bar_kick_pres[i] = float(np.mean(beat_kick_level[bs:be]))
        bar_rms[i] = float(np.mean(beat_rms[bs:be]))
        bar_hi[i] = float(np.mean(beat_hi[bs:be]))

    return bar_kick, bar_kick_pres, bar_rms, bar_hi


def _pool_frames_to_bars(
    mat: Any, bar_times_sec: list[float], duration_sec: float, sr: int, hop_length: int
) -> Any:
    """Pool (D, n_frames) frame features into (D, n_bars) aligned on exact bar boundaries."""
    import numpy as np

    d, n_frames = mat.shape
    n_bars = len(bar_times_sec)
    out = np.zeros((d, n_bars), dtype=np.float32)
    for i in range(n_bars):
        t0 = bar_times_sec[i]
        t1 = bar_times_sec[i + 1] if i + 1 < n_bars else duration_sec
        f0 = max(0, min(n_frames - 1, int(round(t0 * sr / hop_length))))
        f1 = max(f0 + 1, min(n_frames, int(round(t1 * sr / hop_length))))
        out[:, i] = np.median(mat[:, f0:f1], axis=1)
    return out


def _cosine_dist_vec(a: Any, b: Any) -> float:
    import numpy as np

    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na < 1e-6 or nb < 1e-6:
        return 0.0
    sim = float(np.dot(a, b) / (na * nb))
    return 1.0 - max(-1.0, min(1.0, sim))


def score_same_track_drop(
    timbre_dist: float,
    kick_dist: float,
    key_dist_norm: float,
    pre_dip: float,
    drop_hit: float,
) -> float:
    """Distinguish a real DJ transition from an intra-track breakdown->drop.

    When a hush/drop occurs BUT timbre, kick character, AND key remain close,
    return a strong negative penalty so we don't cut mid-song. When at least one
    identity cue (kick/key/timbre) shifts significantly at a hush/drop, return a
    positive bonus.
    """
    identity_change = 0.42 * timbre_dist + 0.30 * kick_dist + 0.28 * key_dist_norm
    event_strength = max(0.0, min(1.5, 0.55 * pre_dip + 0.45 * drop_hit))
    if event_strength < 0.15:
        return 0.0
    if identity_change < 0.28:
        # Classic mid-track breakdown->drop in the same song!
        return -0.65 * event_strength
    if identity_change > 0.45:
        # Real track drop / cue-in right after a hush or phrase turnaround!
        return 0.45 * event_strength
    return 0.0


def phrase_grid_bonus(bar_idx: int, anchor_bar: int = 0) -> float:
    """Reward boundaries aligned with electronic music phrase squares (8/16/32/64 beats)."""
    rel = bar_idx - anchor_bar
    if rel % 16 == 0:
        return 0.32  # 64-beat (16-bar) major square
    if rel % 8 == 0:
        return 0.25  # 32-beat (8-bar) standard square
    if rel % 4 == 0:
        return 0.14  # 16-beat (4-bar) half-square
    if rel % 2 == 0:
        return 0.05  # 8-beat (2-bar) mini-phrase
    return -0.15     # odd bar


def select_phrase_boundaries_dp(
    node_scores: list[float],
    node_bars: list[int],
    node_times_sec: list[float],
    duration_sec: float,
    num_tracks: int,
    *,
    min_ratio: float = 0.38,
    max_ratio: float = 2.25,
    dur_penalty_weight: float = 0.95,
) -> list[int]:
    """Select num_tracks strictly increasing phrase node indices via exact DP."""
    n_nodes = len(node_scores)
    if num_tracks <= 1 or n_nodes <= num_tracks:
        return list(range(min(num_tracks, max(1, n_nodes))))

    avg_dur = float(duration_sec) / float(num_tracks)
    min_dur = max(35.0, avg_dur * min_ratio)
    max_dur = max(min_dur + 30.0, avg_dur * max_ratio)

    # Guard feasibility
    if min_dur * num_tracks >= duration_sec * 0.92:
        min_dur = max(20.0, (duration_sec * 0.85) / num_tracks)

    neg_inf = -1e18
    dp: list[list[float]] = [[neg_inf] * n_nodes for _ in range(num_tracks)]
    parent: list[list[int]] = [[-1] * n_nodes for _ in range(num_tracks)]
    dp[0][0] = 0.0

    # Extra reward when the distance between consecutive chosen cuts is a clean 8/16-bar phrase
    def phrase_span_bonus(span_bars: int) -> float:
        if span_bars % 16 == 0:
            return 0.22
        if span_bars % 8 == 0:
            return 0.14
        if span_bars % 4 == 0:
            return 0.06
        return 0.0

    for k in range(1, num_tracks):
        prev_dp = dp[k - 1]
        cur_dp = dp[k]
        cur_parent = parent[k]
        min_remaining = (num_tracks - k) * min_dur
        p_start = k - 1
        p_end = k - 1
        for i in range(k, n_nodes):
            ti = node_times_sec[i]
            if ti < k * min_dur or (duration_sec - ti) < min_remaining:
                continue
            # Advance sliding window bounds monotonically with ti.
            while p_start < i and ti - node_times_sec[p_start] > max_dur:
                p_start += 1
            while p_end < i and ti - node_times_sec[p_end] >= min_dur:
                p_end += 1
            if p_start >= p_end:
                continue
            bi = node_bars[i]
            best_val = neg_inf
            best_p = -1
            for p in range(p_start, p_end):
                ps = prev_dp[p]
                if ps <= neg_inf * 0.5:
                    continue
                seg = ti - node_times_sec[p]
                rel = (seg - avg_dur) / avg_dur
                score = (
                    ps
                    - dur_penalty_weight * (rel * rel)
                    + phrase_span_bonus(bi - node_bars[p])
                )
                if score > best_val:
                    best_val = score
                    best_p = p
            if best_p >= 0:
                cur_dp[i] = best_val + node_scores[i]
                cur_parent[i] = best_p

    last_k = num_tracks - 1
    last_dp = dp[last_k]
    best_total = neg_inf
    best_last = -1
    for i in range(last_k, n_nodes):
        val = last_dp[i]
        if val <= neg_inf * 0.5:
            continue
        last_seg = duration_sec - node_times_sec[i]
        if last_seg < min_dur or last_seg > max_dur * 1.15:
            continue
        rel = (last_seg - avg_dur) / avg_dur
        total = val - dur_penalty_weight * (rel * rel)
        if total > best_total:
            best_total = total
            best_last = i

    if best_last < 0:
        # Fallback: pick closest phrase nodes to even spacing
        cuts = [0]
        for k in range(1, num_tracks):
            target = k * avg_dur
            best_i = min(
                range(cuts[-1] + 1, n_nodes - (num_tracks - 1 - k)),
                key=lambda idx: abs(node_times_sec[idx] - target),
            )
            cuts.append(best_i)
        return cuts

    cuts_rev = [best_last]
    cur = best_last
    for k in range(last_k, 1, -1):
        cur = parent[k][cur]
        cuts_rev.append(cur)
    cuts_rev.append(0)
    cuts_rev.reverse()
    return cuts_rev


def detect_boundaries_deep(
    audio_path: Path,
    num_tracks: int,
    out_peaks: list[float] | None = None,
    out_duration: list[int] | None = None,
    out_meta: dict[str, Any] | None = None,
) -> list[int]:
    """Detect N track boundaries aligned to beat/bar/phrase grid."""
    import librosa
    import numpy as np

    if num_tracks <= 1:
        return [0]

    target_sr = 11025
    hop_length = 512  # ~46 ms frames for crisp beat & kick transient alignment
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="librosa_wav_") as tmp_dir:
        wav_path = Path(tmp_dir) / "mono.wav"
        print(
            f"[librosa] Decoding {audio_path.name} via ffmpeg (mono {target_sr} Hz)...",
            flush=True,
        )
        _decode_to_mono_wav(audio_path, wav_path, sample_rate=target_sr)
        wav_mb = wav_path.stat().st_size / (1024 * 1024)
        print(f"[librosa] Loading {wav_mb:.1f} MB PCM WAV (float32)...", flush=True)
        y, sr = librosa.load(str(wav_path), sr=None, mono=False, dtype=np.float32)

    duration = float(len(y) / sr)
    dur_int = int(round(duration))
    print(f"[librosa] Audio duration: {format_cue_hms(dur_int)}", flush=True)
    if out_duration is not None:
        out_duration.append(dur_int)
    if out_peaks is not None:
        out_peaks.extend(_compute_waveform_peaks(y, buckets=360))

    # 1. Windowed beat grid & 4-beat bar alignment
    print("[librosa] Building windowed beat grid & aligning 4-beat bars...", flush=True)
    beat_times, bar_starts, median_bpm = _track_beats_windowed(y, sr, hop_length)
    bar_times_sec = [float(beat_times[idx]) for idx in bar_starts]
    n_bars = len(bar_times_sec)
    bar_sec = (4.0 * 60.0) / median_bpm
    print(
        f"[librosa] Grid: {len(beat_times)} beats, {n_bars} bars (~{bar_sec:.2f}s/bar, ~{median_bpm:.1f} BPM)",
        flush=True,
    )
    if out_meta is not None:
        out_meta["bpm"] = round(median_bpm, 1)
        out_meta["bars"] = n_bars

    # 2. Per-beat kick drum character + bar energy/hi-hat shimmer
    print("[librosa] Extracting kick character, drops & pre-phrase energy...", flush=True)
    bar_kick_raw, bar_kick_pres, bar_rms, bar_hi = _extract_kick_and_bar_energy(
        y, sr, beat_times, bar_starts
    )

    # 3. Producer timbre: MFCC 1..12 (no c0 loudness) + spectral contrast, pooled on bars
    print("[librosa] Extracting MFCC 1..12 & spectral contrast per bar...", flush=True)
    mfcc_full = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13, hop_length=1024)
    mfcc_bars = _pool_frames_to_bars(mfcc_full[1:13], bar_times_sec, duration, sr, 1024)
    del mfcc_full
    gc.collect()

    sc_full = librosa.feature.spectral_contrast(
        y=y, sr=sr, hop_length=1024, fmin=100.0, n_bands=4
    )
    sc_bars = _pool_frames_to_bars(sc_full, bar_times_sec, duration, sr, 1024)
    del sc_full
    gc.collect()

    # 4. Chunked Chroma CQT pooled on bars -> harmonic profile + Camelot keys
    print("[librosa] Extracting Chroma CQT & Camelot keys (chunked)...", flush=True)
    cqt_hop = 1024
    fmin_hz = float(librosa.note_to_hz("C2"))
    n_frames_cqt = 1 + len(y) // cqt_hop
    chroma = np.empty((12, n_frames_cqt), dtype=np.float32)
    chunk_frames = 2048  # ~190s
    pad_frames = 64
    total_chunks = (n_frames_cqt + chunk_frames - 1) // chunk_frames
    for ci, start_f in enumerate(range(0, n_frames_cqt, chunk_frames), 1):
        end_f = min(n_frames_cqt, start_f + chunk_frames)
        cnt = end_f - start_f
        s_in = (start_f - pad_frames) * cqt_hop
        e_in = (end_f + pad_frames) * cqt_hop
        seg = np.zeros(e_in - s_in, dtype=np.float32)
        ys = max(0, s_in)
        ye = min(len(y), e_in)
        if ye > ys:
            seg[ys - s_in : ye - s_in] = y[ys:ye]
        ch = librosa.feature.chroma_cqt(
            y=seg,
            sr=sr,
            hop_length=cqt_hop,
            bins_per_octave=12,
            n_octaves=5,
            fmin=fmin_hz,
        )
        chroma[:, start_f:end_f] = ch[:, pad_frames : pad_frames + cnt].astype(
            np.float32, copy=False
        )
        del seg, ch
        if ci == total_chunks or ci % 10 == 0:
            print(f"[librosa] Chroma CQT chunk {ci}/{total_chunks}", flush=True)
    del y
    gc.collect()

    chroma_bars = _pool_frames_to_bars(chroma, bar_times_sec, duration, sr, cqt_hop)
    del chroma
    gc.collect()

    # Standardize bar-level features across time (never normalize across whole song with norm axis=1!)
    mfcc_z = _zscore_features(mfcc_bars)
    sc_z = _zscore_features(sc_bars)
    kick_z = _zscore_features(bar_kick_raw)
    hi_z = _zscore_features(bar_hi.reshape(1, -1))
    timbre_bars = np.vstack([mfcc_z * 1.25, sc_z * 0.90, hi_z * 0.45])
    # Per-bar L2-normalized chroma for Krumhansl key matching
    ch_norms = np.linalg.norm(chroma_bars, axis=0, keepdims=True)
    chroma_unit = chroma_bars / np.where(ch_norms > 1e-6, ch_norms, 1.0)
    rms_z = _zscore_features(bar_rms.reshape(1, -1), clip=3.0)[0]
    kick_pres_z = _zscore_features(bar_kick_pres.reshape(1, -1), clip=3.0)[0]

    # Candidate phrase nodes: every 2 bars (8 beats), starting at bar 0.
    # This cuts directly on real DJ phrase squares (8/16/32/64 beats)!
    avg_bars = float(n_bars) / float(num_tracks)
    cmp_bars = max(6, min(16, int(round(avg_bars * 0.14))))  # ~6–16 bars pure track context
    gap_bars = max(2, min(6, int(round(avg_bars * 0.04))))   # ~2–6 bars blend/breakdown zone

    node_bars = [b for b in range(0, n_bars, 2)]
    node_times = [bar_times_sec[b] for b in node_bars]
    n_nodes = len(node_bars)

    # Precompute raw signals at every phrase node
    timbre_div = np.zeros(n_nodes, dtype=np.float32)
    kick_div = np.zeros(n_nodes, dtype=np.float32)
    chroma_div = np.zeros(n_nodes, dtype=np.float32)
    key_shift = np.zeros(n_nodes, dtype=np.float32)
    pre_dip_arr = np.zeros(n_nodes, dtype=np.float32)
    drop_hit_arr = np.zeros(n_nodes, dtype=np.float32)
    kick_return_arr = np.zeros(n_nodes, dtype=np.float32)
    node_keys: list[str] = ["?"] * n_nodes

    for ni, b in enumerate(node_bars):
        if b == 0:
            continue
        # Left & right pure context windows (with optional gap to ignore blends & breakdowns)
        l0 = max(0, b - gap_bars - cmp_bars)
        l1 = max(l0 + 2, b - gap_bars)
        r0 = min(n_bars - 2, b + gap_bars)
        r1 = min(n_bars, r0 + cmp_bars)
        if l1 <= l0 or r1 <= r0:
            continue

        # 1. Producer timbre change (MFCC 1..12 + spectral contrast + hi-hat shimmer)
        t_left = np.mean(timbre_bars[:, l0:l1], axis=1)
        t_right = np.mean(timbre_bars[:, r0:r1], axis=1)
        timbre_div[ni] = _cosine_dist_vec(t_left, t_right)

        # 2. Kick drum character shift (only compare bars where kick is actually playing!)
        kl_mask = kick_pres_z[l0:l1] > -0.8
        kr_mask = kick_pres_z[r0:r1] > -0.8
        k_left = (
            np.mean(kick_z[:, l0:l1][:, kl_mask], axis=1)
            if np.any(kl_mask)
            else np.mean(kick_z[:, l0:l1], axis=1)
        )
        k_right = (
            np.mean(kick_z[:, r0:r1][:, kr_mask], axis=1)
            if np.any(kr_mask)
            else np.mean(kick_z[:, r0:r1], axis=1)
        )
        kick_div[ni] = _cosine_dist_vec(k_left, k_right)

        # 3. Harmonic profile & Camelot key change
        c_left = np.mean(chroma_unit[:, l0:l1], axis=1)
        c_right = np.mean(chroma_unit[:, r0:r1], axis=1)
        chroma_div[ni] = _cosine_dist_vec(c_left, c_right)

        kl_num, kl_mode, _ = estimate_key_krumhansl(c_left.tolist())
        kr_num, kr_mode, _ = estimate_key_krumhansl(c_right.tolist())
        node_keys[ni] = f"{kr_num}{kr_mode}"
        cdist = camelot_distance((kl_num, kl_mode), (kr_num, kr_mode))
        key_shift[ni] = min(1.0, cdist / 4.0)

        # 4. Pre-phrase hush/dip before b + clean drop/kick return right AT b
        ctx_s = max(0, b - 8)
        prev_level = float(np.mean(rms_z[ctx_s:b])) if b > ctx_s else 0.0
        just_before = float(np.mean(rms_z[max(0, b - 2) : b]))
        just_after = float(np.mean(rms_z[b : min(n_bars, b + 2)]))
        pre_dip_arr[ni] = max(0.0, prev_level - just_before)
        drop_hit_arr[ni] = max(0.0, just_after - just_before)

        # Kick drop-out before square -> kick returns on square
        kb_before = float(np.mean(kick_pres_z[max(0, b - 2) : b]))
        kb_after = float(np.mean(kick_pres_z[b : min(n_bars, b + 2)]))
        kick_return_arr[ni] = max(0.0, kb_after - kb_before)

    # Also compute direct no-gap short window contrast (for sharp hard cuts right on bar 1)
    short_timbre = np.zeros(n_nodes, dtype=np.float32)
    short_chroma = np.zeros(n_nodes, dtype=np.float32)
    for ni, b in enumerate(node_bars):
        if b < 4 or b > n_bars - 4:
            continue
        short_timbre[ni] = _cosine_dist_vec(
            np.mean(timbre_bars[:, b - 4 : b], axis=1),
            np.mean(timbre_bars[:, b : b + 4], axis=1),
        )
        short_chroma[ni] = _cosine_dist_vec(
            np.mean(chroma_unit[:, b - 4 : b], axis=1),
            np.mean(chroma_unit[:, b : b + 4], axis=1),
        )

    # Detect global phrase square alignment anchor (0, 2, 4, 6 bars mod 8).
    # In most DJ mixes, tracks enter on the same 8-bar (32-beat) grid phase.
    raw_change = (
        0.38 * _robust_norm_1d(timbre_div)
        + 0.24 * _robust_norm_1d(kick_div)
        + 0.22 * _robust_norm_1d(chroma_div)
        + 0.16 * _robust_norm_1d(key_shift)
    )
    best_anchor = 0
    best_anchor_score = -1e9
    for anch in (0, 2, 4, 6):
        mask_vals = [
            float(raw_change[ni])
            for ni, b in enumerate(node_bars)
            if b > 0 and (b - anch) % 8 == 0
        ]
        if mask_vals:
            sc = sum(mask_vals) / len(mask_vals)
            if sc > best_anchor_score:
                best_anchor_score = sc
                best_anchor = anch

    print(
        f"[librosa] Phrase square anchor: bar {best_anchor} (mod 8 = 32-beat grid), ctx={cmp_bars} bars, gap={gap_bars} bars",
        flush=True,
    )

    n_timbre = _robust_norm_1d(0.75 * timbre_div + 0.25 * short_timbre)
    n_kick = _robust_norm_1d(kick_div)
    n_chroma = _robust_norm_1d(0.70 * chroma_div + 0.30 * short_chroma)
    n_key = _robust_norm_1d(key_shift)

    # Compose final score at every 2-bar (8-beat) phrase boundary
    node_scores: list[float] = [0.0] * n_nodes
    for ni, b in enumerate(node_bars):
        if b == 0:
            continue
        base = (
            0.34 * float(n_timbre[ni])
            + 0.22 * float(n_kick[ni])
            + 0.24 * float(n_chroma[ni])
            + 0.14 * float(n_key[ni])
            + 0.06 * float(min(1.0, kick_return_arr[ni] * 0.5))
        )
        drop_adj = score_same_track_drop(
            timbre_dist=float(timbre_div[ni]),
            kick_dist=float(kick_div[ni]),
            key_dist_norm=float(key_shift[ni]),
            pre_dip=float(pre_dip_arr[ni]),
            drop_hit=float(drop_hit_arr[ni]),
        )
        grid_adj = phrase_grid_bonus(b, anchor_bar=best_anchor)
        node_scores[ni] = base + drop_adj + grid_adj

    print(
        f"[librosa] Running phrase-grid DP segmentation (k={num_tracks}, nodes={n_nodes})...",
        flush=True,
    )
    chosen_nodes = select_phrase_boundaries_dp(
        node_scores=node_scores,
        node_bars=node_bars,
        node_times_sec=node_times,
        duration_sec=duration,
        num_tracks=num_tracks,
        min_ratio=0.40,
        max_ratio=2.25,
        dur_penalty_weight=0.95,
    )

    result: list[int] = [0]
    details_log: list[dict[str, Any]] = [
        {"bar": 0, "grid": "start", "key": node_keys[0], "kick": 0.0, "score": 0.0}
    ]
    for ni in chosen_nodes[1:]:
        sec = max(result[-1] + 1, int(round(node_times[ni])))
        sec = min(sec, max(result[-1] + 1, dur_int - 1))
        result.append(sec)
        b = node_bars[ni]
        rel = (b - best_anchor) % 16
        grid_label = (
            "16bar"
            if rel == 0
            else "8bar"
            if rel % 8 == 0
            else "4bar"
            if rel % 4 == 0
            else "2bar"
        )
        details_log.append(
            {
                "bar": b,
                "grid": grid_label,
                "key": node_keys[ni],
                "kick": round(float(kick_div[ni]), 2),
                "score": round(float(node_scores[ni]), 2),
            }
        )

    if out_meta is not None:
        out_meta["cuts"] = details_log

    seg_lens = [
        (result[i + 1] if i + 1 < len(result) else dur_int) - result[i]
        for i in range(len(result))
    ]
    elapsed = time.monotonic() - started
    print(
        f"[librosa] Analysis done in {elapsed:.1f}s "
        f"(min={min(seg_lens)/60:.1f}m, avg={sum(seg_lens)/len(seg_lens)/60:.1f}m, max={max(seg_lens)/60:.1f}m)",
        flush=True,
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Analyze a DJ set on its beat/phrase grid (kick, Camelot key, drops)"
    )
    parser.add_argument(
        "--metadata-json", type=Path, required=True, help="Input metadata.json"
    )
    parser.add_argument(
        "--audio", type=Path, required=True, help="Input MP3/M4A file"
    )
    parser.add_argument("--cover", type=Path, help="Optional local cover.jpg path")
    parser.add_argument(
        "--out-metadata",
        type=Path,
        default=None,
        help="Write updated metadata JSON with detected cueSeconds",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="If set, immediately cut and export Plexamp album folder here",
    )
    parser.add_argument(
        "--remove-source",
        action="store_true",
        help="Remove source audio after exporting",
    )
    args = parser.parse_args()

    metadata = json.loads(args.metadata_json.read_text(encoding="utf-8"))
    main_tracks = filter_main_tracks(metadata.get("tracks") or [])
    if not main_tracks:
        print("No tracks found in metadata.json to align.", file=sys.stderr)
        return 2

    peaks: list[float] = []
    duration_box: list[int] = []
    meta_info: dict[str, Any] = {}
    starts = detect_boundaries_deep(
        args.audio,
        len(main_tracks),
        out_peaks=peaks,
        out_duration=duration_box,
        out_meta=meta_info,
    )
    cuts_info = meta_info.get("cuts") or []
    enriched_tracks: list[dict[str, Any]] = []
    for idx, (track, sec) in enumerate(zip(main_tracks, starts), 1):
        track["position"] = str(track.get("position") or f"{idx:02d}")
        track["cueSeconds"] = int(sec)
        track["cueFormatted"] = format_cue_hms(int(sec))
        info = cuts_info[idx - 1] if idx - 1 < len(cuts_info) else {}
        if info:
            track["phraseGrid"] = info.get("grid")
            track["camelotKey"] = info.get("key")
        enriched_tracks.append(track)
        tag = (
            f"({info.get('grid', '?')}, key={info.get('key', '?')}, "
            f"kick={info.get('kick', 0):.2f}, s={info.get('score', 0):.2f})"
            if info
            else ""
        )
        print(f"  {idx:02d}. [{track['cueFormatted']}] {tag} {track.get('title') or ''}")

    metadata["tracks"] = enriched_tracks
    if duration_box:
        metadata["durationSeconds"] = duration_box[0]
    if meta_info.get("bpm"):
        metadata["bpm"] = meta_info["bpm"]
    if peaks:
        metadata["waveformPeaks"] = peaks
    out_meta = args.out_metadata or args.metadata_json.with_name("analyzed.json")
    out_meta.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[librosa] Saved analyzed metadata: {out_meta}")

    if args.export_dir:
        export_set(
            metadata=metadata,
            audio_path=args.audio,
            out_root=args.export_dir,
            cover_path=args.cover,
            dry_run=False,
            remove_source=args.remove_source,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
