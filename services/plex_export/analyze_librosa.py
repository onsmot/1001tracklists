#!/usr/bin/env python3
"""Deep DJ-set boundary analyzer for sets without timecodes.

Uses uniform 2-second feature frames (MFCC 1..12, spectral contrast, smoothed
Chroma CQT, sub-bass ratio) with multi-scale Gaussian-tapered Foote checkerboard
novelty and global dynamic programming with a soft duration prior.

Runs inside an isolated ARM64 container (`Dockerfile.splitter`) with
single-threaded BLAS so it stays well within VPS memory limits.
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
        # Stride long blocks so peak calculation takes < 50 ms on 2h audio.
        stride = max(1, len(seg) // 500)
        val = float(np.max(np.abs(seg[::stride])))
        if val > max_val:
            max_val = val
        peaks.append(val)
    return [round(p / max_val, 3) for p in peaks]


def _pool_to_bins(mat: Any, n_bins: int, mode: str = "mean") -> Any:
    """Downsample a (D, F) frame matrix into n_bins uniform time windows."""
    import numpy as np

    d, n_frames = mat.shape
    out = np.zeros((d, n_bins), dtype=np.float32)
    if n_frames == 0 or n_bins == 0:
        return out
    edges = np.linspace(0, n_frames, n_bins + 1, dtype=np.int64)
    for b in range(n_bins):
        s = int(edges[b])
        e = int(edges[b + 1])
        if e <= s:
            s = min(s, n_frames - 1)
            e = s + 1
        chunk = mat[:, s:e]
        out[:, b] = (
            np.median(chunk, axis=1) if mode == "median" else np.mean(chunk, axis=1)
        )
    return out


def _zscore_features(mat: Any, clip: float = 4.0) -> Any:
    """Robustly standardize each feature row across time (mean=0, std=1)."""
    import numpy as np

    med = np.median(mat, axis=1, keepdims=True)
    mad = np.median(np.abs(mat - med), axis=1, keepdims=True)
    scale = np.where(mad > 1e-6, mad * 1.4826, np.std(mat, axis=1, keepdims=True))
    scale = np.where(scale > 1e-6, scale, 1.0)
    normed = (mat - med) / scale
    return np.clip(normed, -clip, clip).astype(np.float32, copy=False)


def _smooth_time_box(mat: Any, radius: int = 2) -> Any:
    """Lightweight temporal box smoothing across axis=1 without scipy dependency."""
    import numpy as np

    if radius <= 0 or mat.shape[1] <= 2 * radius + 1:
        return mat
    kernel_size = 2 * radius + 1
    padded = np.pad(mat, ((0, 0), (radius, radius)), mode="edge")
    csum = np.cumsum(padded, axis=1, dtype=np.float64)
    zeros = np.zeros((mat.shape[0], 1), dtype=np.float64)
    csum = np.hstack([zeros, csum])
    out = (csum[:, kernel_size:] - csum[:, :-kernel_size]) / float(kernel_size)
    return out.astype(np.float32, copy=False)


def _robust_normalize_1d(curve: Any) -> Any:
    """Convert novelty curve to soft-clipped robust z-score in roughly [-1, 1]."""
    import numpy as np

    arr = np.asarray(curve, dtype=np.float64)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    scale = mad * 1.4826 if mad > 1e-6 else float(np.std(arr))
    if scale < 1e-6:
        return np.zeros_like(arr, dtype=np.float32)
    z = (arr - med) / scale
    return np.tanh(z / 2.5).astype(np.float32, copy=False)


def _make_foote_kernel(half_w: int) -> Any:
    """Create a normalized Gaussian-tapered Foote checkerboard kernel of size (2*w, 2*w)."""
    import numpy as np

    size = 2 * half_w
    idx = np.arange(size, dtype=np.float32) - (half_w - 0.5)
    sigma = max(1.0, half_w * 0.55)
    g = np.exp(-0.5 * (idx / sigma) ** 2)
    gauss2d = np.outer(g, g)
    sign = np.ones((size, size), dtype=np.float32)
    sign[:half_w, half_w:] = -1.0
    sign[half_w:, :half_w] = -1.0
    kernel = gauss2d * sign
    # Normalize positive half energy so different window scales stay comparable.
    pos_sum = float(np.sum(np.maximum(kernel, 0.0)))
    if pos_sum > 1e-6:
        kernel /= pos_sum
    return kernel.astype(np.float32, copy=False)


def _banded_foote_novelty(features: Any, half_w: int) -> Any:
    """Compute Foote checkerboard cosine-SSM novelty without storing a full T×T matrix.

    ``features`` has shape ``(D, T)``. Uses O(T * w^2) work and O(w^2) RAM,
    keeping memory tiny even on multi-hour DJ mixes.
    """
    import numpy as np

    _d, n_bins = features.shape
    novelty = np.zeros(n_bins, dtype=np.float32)
    if n_bins < 2 * half_w + 2 or half_w < 2:
        return novelty

    # Normalize each TIME COLUMN to unit L2 norm (axis=0, NOT axis=1!).
    norms = np.linalg.norm(features, axis=0, keepdims=True)
    unit = features / np.where(norms > 1e-6, norms, 1.0)
    unit_t = np.ascontiguousarray(unit.T, dtype=np.float32)  # (T, D)
    kernel = _make_foote_kernel(half_w)

    for t in range(half_w, n_bins - half_w):
        win = unit_t[t - half_w : t + half_w]  # (2w, D)
        ssm = win @ win.T  # (2w, 2w) cosine similarity in [-1, 1]
        novelty[t] = float(np.sum(ssm * kernel))
    return novelty


def _window_mean_shift_novelty(features: Any, half_w: int) -> Any:
    """Fast cosine distance between left and right window centroids."""
    import numpy as np

    d, n_bins = features.shape
    out = np.zeros(n_bins, dtype=np.float32)
    if n_bins < 2 * half_w + 2 or half_w < 1:
        return out

    # Prefix sum for O(T * D) computation across any window size.
    csum = np.zeros((d, n_bins + 1), dtype=np.float64)
    csum[:, 1:] = np.cumsum(features, axis=1, dtype=np.float64)

    left = (csum[:, half_w : n_bins - half_w] - csum[:, : n_bins - 2 * half_w]) / half_w
    right = (
        csum[:, 2 * half_w : n_bins] - csum[:, half_w : n_bins - half_w]
    ) / half_w

    ln = np.linalg.norm(left, axis=0)
    rn = np.linalg.norm(right, axis=0)
    denom = np.where((ln > 1e-6) & (rn > 1e-6), ln * rn, 1.0)
    cos_sim = np.sum(left * right, axis=0) / denom
    # Cosine distance in [0, 2]
    out[half_w : n_bins - half_w] = (1.0 - np.clip(cos_sim, -1.0, 1.0)).astype(
        np.float32, copy=False
    )
    return out


def select_boundaries_dp(
    novelty: list[float] | Any,
    num_tracks: int,
    *,
    min_ratio: float = 0.35,
    max_ratio: float = 2.4,
    dur_penalty_weight: float = 1.6,
) -> list[int]:
    """Globally optimal boundary indices via DP balancing novelty vs track duration.

    Returns ``num_tracks`` strictly increasing start bin indices starting with ``0``.
    Pure-Python compatible so it can be unit-tested without numpy.
    """
    n_bins = len(novelty)
    if num_tracks <= 1 or n_bins <= num_tracks:
        return list(range(min(num_tracks, max(1, n_bins))))

    avg = float(n_bins) / float(num_tracks)
    min_len = max(1, int(round(avg * min_ratio)))
    if min_len * num_tracks >= n_bins:
        min_len = max(1, int(n_bins // (num_tracks + 1)))
    max_len = min(n_bins, max(min_len + 1, int(round(avg * max_ratio))))
    # Guarantee feasibility across remaining tracks.
    max_possible = n_bins - min_len * (num_tracks - 1)
    if max_len < avg:
        max_len = max_possible
    max_len = min(n_bins, max(max_len, int(math.ceil(avg * 1.4))))

    nov = [float(x) for x in novelty]
    neg_inf = -1e18

    # dp[k][t] = best score placing boundary k (1..num_tracks-1) at bin t.
    # For final track (num_tracks), we evaluate ending at n_bins.
    dp: list[list[float]] = [[neg_inf] * (n_bins + 1) for _ in range(num_tracks)]
    parent: list[list[int]] = [[-1] * (n_bins + 1) for _ in range(num_tracks)]
    dp[0][0] = 0.0

    def seg_penalty(length: int) -> float:
        rel = (float(length) - avg) / avg
        return dur_penalty_weight * (rel * rel)

    # Precompute penalty table for fast inner loop.
    pen_table = [seg_penalty(L) for L in range(n_bins + 1)]

    # k = 1 .. num_tracks-1 (internal cut points)
    for k in range(1, num_tracks):
        prev_dp = dp[k - 1]
        cur_dp = dp[k]
        cur_parent = parent[k]
        t_min = k * min_len
        t_max = n_bins - (num_tracks - k) * min_len
        for t in range(t_min, t_max + 1):
            p_lo = max((k - 1) * min_len, t - max_len)
            p_hi = min(t - min_len, n_bins - (num_tracks - k + 1) * min_len)
            if p_lo > p_hi:
                continue
            best_score = neg_inf
            best_p = -1
            for p in range(p_lo, p_hi + 1):
                ps = prev_dp[p]
                if ps <= neg_inf * 0.5:
                    continue
                val = ps - pen_table[t - p]
                if val > best_score:
                    best_score = val
                    best_p = p
            if best_p >= 0:
                cur_dp[t] = best_score + nov[t]
                cur_parent[t] = best_p

    # Pick final internal boundary (num_tracks - 1) maximizing score including last track length.
    last_k = num_tracks - 1
    last_dp = dp[last_k]
    best_total = neg_inf
    best_last = -1
    t_lo = max(last_k * min_len, n_bins - max_len)
    t_hi = n_bins - min_len
    for t in range(t_lo, t_hi + 1):
        val = last_dp[t]
        if val <= neg_inf * 0.5:
            continue
        total = val - pen_table[n_bins - t]
        if total > best_total:
            best_total = total
            best_last = t

    if best_last < 0:
        # Feasibility fallback: evenly spaced cuts
        return [int(round(i * avg)) for i in range(num_tracks)]

    cuts: list[int] = [best_last]
    cur = best_last
    for k in range(last_k, 1, -1):
        cur = parent[k][cur]
        cuts.append(cur)
    cuts.append(0)
    cuts.reverse()
    return cuts


def _snap_boundaries_local(
    coarse_times_sec: list[float],
    fine_novelty: Any,
    fine_bass_energy: Any,
    step_sec: float,
    duration_sec: float,
    search_radius_sec: float = 16.0,
) -> list[int]:
    """Refine each DP boundary to the strongest nearby novelty peak / bass dip."""
    import numpy as np

    n_fine = len(fine_novelty)
    radius_bins = max(2, int(round(search_radius_sec / step_sec)))

    # Lower bass relative to local surrounding context often marks a DJ mix transition.
    bass = np.asarray(fine_bass_energy, dtype=np.float32)
    bass_smooth = _smooth_time_box(bass.reshape(1, -1), radius=6)[0]
    bass_dip = np.clip(bass_smooth - bass, 0.0, 2.0)
    dip_norm = _robust_normalize_1d(bass_dip) if float(np.std(bass_dip)) > 1e-6 else np.zeros_like(bass)

    combined_snap = np.asarray(fine_novelty, dtype=np.float32) + 0.20 * dip_norm
    refined: list[int] = [0]

    for i in range(1, len(coarse_times_sec)):
        prev_sec = refined[-1]
        next_limit = (
            coarse_times_sec[i + 1] - 20.0
            if i + 1 < len(coarse_times_sec)
            else duration_sec - 15.0
        )
        center_bin = int(round(coarse_times_sec[i] / step_sec))
        lo = max(1, int(math.ceil((prev_sec + 20.0) / step_sec)), center_bin - radius_bins)
        hi = min(n_fine - 1, int(math.floor(next_limit / step_sec)), center_bin + radius_bins)
        if lo >= hi:
            sec = max(prev_sec + 1, int(round(coarse_times_sec[i])))
            refined.append(min(sec, max(prev_sec + 1, int(duration_sec) - 1)))
            continue
        # Gentle preference to stay near the global DP point if peak is flat.
        best_idx = center_bin
        best_val = -1e18
        for idx in range(lo, hi + 1):
            dist = (idx - center_bin) / float(radius_bins)
            score = float(combined_snap[idx]) - 0.12 * (dist * dist)
            if score > best_val:
                best_val = score
                best_idx = idx
        sec = max(prev_sec + 1, int(round(best_idx * step_sec)))
        refined.append(min(sec, max(prev_sec + 1, int(duration_sec) - 1)))

    return refined


def detect_boundaries_deep(
    audio_path: Path,
    num_tracks: int,
    out_peaks: list[float] | None = None,
    out_duration: list[int] | None = None,
) -> list[int]:
    """Detect N track start timestamps using multi-scale Foote novelty + DP."""
    import librosa
    import numpy as np

    if num_tracks <= 1:
        return [0]

    target_sr = 11025
    hop_length = 1024  # ~93 ms frames
    step_sec = 2.0     # uniform 2s grid for features & fine novelty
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

    n_bins = max(num_tracks * 4, int(round(duration / step_sec)))
    avg_track_sec = duration / float(num_tracks)
    avg_bins = avg_track_sec / step_sec
    print(
        f"[librosa] Grid: {n_bins} bins ({step_sec:.0f}s/bin), avg track {avg_track_sec / 60:.1f} min",
        flush=True,
    )

    # 1. Timbre: MFCC 1..12 (skip c0 overall loudness so breakdowns don't trigger cuts)
    print("[librosa] Extracting MFCC 1..12 (timbre)...", flush=True)
    mfcc_full = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13, hop_length=hop_length)
    mfcc_bins = _pool_to_bins(mfcc_full[1:13], n_bins, mode="median")
    del mfcc_full
    gc.collect()

    # 2. Spectral contrast (captures percussion/synth texture between producers)
    print("[librosa] Extracting spectral contrast...", flush=True)
    # Nyquist at 11025 Hz is 5512.5 Hz -> fmin=100, n_bands=4 spans 100..1600..5512 Hz cleanly
    sc_full = librosa.feature.spectral_contrast(
        y=y, sr=sr, hop_length=hop_length, fmin=100.0, n_bands=4
    )
    sc_bins = _pool_to_bins(sc_full, n_bins, mode="median")
    del sc_full
    gc.collect()

    # 3. Harmony: Chroma CQT in overlapping ~3-minute chunks (avoids full-file CQT OOM)
    print("[librosa] Extracting Chroma CQT (harmony, chunked)...", flush=True)
    fmin_hz = float(librosa.note_to_hz("C2"))
    n_frames = 1 + len(y) // hop_length
    chroma = np.empty((12, n_frames), dtype=np.float32)
    chunk_frames = 2048  # ~190s
    pad_frames = 64      # ~5.9s context padding
    total_chunks = (n_frames + chunk_frames - 1) // chunk_frames
    for ci, start_f in enumerate(range(0, n_frames, chunk_frames), 1):
        end_f = min(n_frames, start_f + chunk_frames)
        cnt = end_f - start_f
        s_in = (start_f - pad_frames) * hop_length
        e_in = (end_f + pad_frames) * hop_length
        seg = np.zeros(e_in - s_in, dtype=np.float32)
        ys = max(0, s_in)
        ye = min(len(y), e_in)
        if ye > ys:
            seg[ys - s_in : ye - s_in] = y[ys:ye]
        ch = librosa.feature.chroma_cqt(
            y=seg,
            sr=sr,
            hop_length=hop_length,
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
    chroma_bins = _pool_to_bins(chroma, n_bins, mode="median")
    del chroma
    gc.collect()

    # 4. Sub-bass ratio (< 150 Hz / total RMS) via chunked rfft (invariant to volume drops)
    print("[librosa] Extracting sub-bass ratio (< 150 Hz)...", flush=True)
    n_fft = 2048
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)
    bass_mask = freqs <= 150
    window = np.hanning(n_fft).astype(np.float32)
    pad = n_fft // 2
    bass_ratio_f = np.empty((1, n_frames), dtype=np.float32)
    bass_rms_f = np.empty((1, n_frames), dtype=np.float32)
    fft_chunk = 512
    for start_f in range(0, n_frames, fft_chunk):
        end_f = min(n_frames, start_f + fft_chunk)
        cnt = end_f - start_f
        buf = np.zeros((cnt, n_fft), dtype=np.float32)
        for j in range(cnt):
            center = (start_f + j) * hop_length
            s = center - pad
            e = s + n_fft
            ys = max(0, s)
            ye = min(len(y), e)
            if ye > ys:
                buf[j, ys - s : ye - s] = y[ys:ye]
        buf *= window
        mag2 = np.abs(np.fft.rfft(buf, axis=1)) ** 2
        b_rms = np.sqrt(np.mean(mag2[:, bass_mask], axis=1))
        t_rms = np.sqrt(np.mean(mag2, axis=1))
        bass_rms_f[0, start_f:end_f] = b_rms.astype(np.float32, copy=False)
        bass_ratio_f[0, start_f:end_f] = (b_rms / (t_rms + 1e-6)).astype(
            np.float32, copy=False
        )
    del y
    gc.collect()
    bass_ratio_bins = _pool_to_bins(bass_ratio_f, n_bins, mode="mean")
    bass_rms_bins = _pool_to_bins(bass_rms_f, n_bins, mode="mean")[0]
    del bass_ratio_f, bass_rms_f
    gc.collect()

    # Standardize each feature ACROSS TIME (robust z-score) and apply mild smoothing
    # so short fills/breakdowns inside a single track cancel out.
    mfcc_z = _smooth_time_box(_zscore_features(mfcc_bins), radius=2)
    sc_z = _smooth_time_box(_zscore_features(sc_bins), radius=2)
    bass_z = _smooth_time_box(_zscore_features(bass_ratio_bins), radius=2)
    # Chroma: smooth over ~10s and L2-normalize PER TIME BIN (axis=0).
    chroma_sm = _smooth_time_box(chroma_bins, radius=2)
    ch_norms = np.linalg.norm(chroma_sm, axis=0, keepdims=True)
    chroma_unit = chroma_sm / np.where(ch_norms > 1e-6, ch_norms, 1.0)
    # Center chroma slightly around per-bin mean so flat pads don't dominate similarity.
    chroma_z = _zscore_features(chroma_unit, clip=3.0)
    del mfcc_bins, sc_bins, bass_ratio_bins, chroma_bins, chroma_sm, chroma_unit

    timbre_feat = np.vstack([mfcc_z * 1.3, sc_z * 0.9, bass_z * 0.6])
    all_feat = np.vstack([timbre_feat, chroma_z * 1.1])

    # Multi-scale Foote checkerboard novelty tuned to actual average track length.
    w_short = max(6, min(14, int(round(avg_bins * 0.08))))   # ~12–28s
    w_med = max(12, min(28, int(round(avg_bins * 0.16))))    # ~24–56s
    w_long = max(20, min(42, int(round(avg_bins * 0.25))))   # ~40–84s
    print(
        f"[librosa] Computing multi-scale Foote novelty (w={w_short*2:.0f}s/{w_med*2:.0f}s/{w_long*2:.0f}s)...",
        flush=True,
    )

    nov_timbre_med = _robust_normalize_1d(_banded_foote_novelty(timbre_feat, w_med))
    nov_timbre_long = _robust_normalize_1d(_banded_foote_novelty(timbre_feat, w_long))
    nov_chroma_med = _robust_normalize_1d(_banded_foote_novelty(chroma_z, w_med))
    nov_chroma_long = _robust_normalize_1d(_banded_foote_novelty(chroma_z, w_long))
    nov_shift_short = _robust_normalize_1d(_window_mean_shift_novelty(all_feat, w_short))
    nov_shift_med = _robust_normalize_1d(_window_mean_shift_novelty(all_feat, w_med))

    # Global novelty favors sustained song-level changes (med/long Foote)
    global_novelty = (
        0.30 * nov_timbre_med
        + 0.22 * nov_timbre_long
        + 0.20 * nov_chroma_med
        + 0.15 * nov_chroma_long
        + 0.13 * nov_shift_med
    )
    # Fine novelty sharpens exact transition timestamps within ±16s of each DP cut
    fine_novelty = (
        0.45 * nov_shift_short
        + 0.30 * nov_timbre_med
        + 0.25 * nov_chroma_med
    )
    global_novelty = _smooth_time_box(global_novelty.reshape(1, -1), radius=2)[0]
    fine_novelty = _smooth_time_box(fine_novelty.reshape(1, -1), radius=1)[0]
    global_novelty = _robust_normalize_1d(global_novelty)
    fine_novelty = _robust_normalize_1d(fine_novelty)

    del timbre_feat, all_feat, mfcc_z, sc_z, bass_z, chroma_z
    gc.collect()

    # Downsample novelty to 6s grid for fast, globally optimal DP partitioning.
    dp_factor = 3  # 3 * 2s = 6s/bin
    n_dp = max(num_tracks * 2, n_bins // dp_factor)
    dp_step_sec = duration / float(n_dp)
    dp_nov = _pool_to_bins(global_novelty.reshape(1, -1), n_dp, mode="mean")[0]
    # Use local peak emphasis inside each coarse DP bin so sharp transitions survive pooling.
    edges = np.linspace(0, n_bins, n_dp + 1, dtype=np.int64)
    for b in range(n_dp):
        s, e = int(edges[b]), int(edges[b + 1])
        if e > s:
            dp_nov[b] = float(np.max(global_novelty[s:e])) * 0.7 + float(dp_nov[b]) * 0.3

    print(
        f"[librosa] Running global DP segmentation (k={num_tracks}, dp_bins={n_dp})...",
        flush=True,
    )
    dp_cuts = select_boundaries_dp(
        dp_nov.tolist(),
        num_tracks,
        min_ratio=0.35,
        max_ratio=2.4,
        dur_penalty_weight=0.85,
    )
    coarse_times = [c * dp_step_sec for c in dp_cuts]

    # Snap each coarse cut to the sharpest nearby transition peak / bass dip.
    bass_norm = _zscore_features(bass_rms_bins.reshape(1, -1), clip=3.0)[0]
    result = _snap_boundaries_local(
        coarse_times_sec=coarse_times,
        fine_novelty=fine_novelty,
        fine_bass_energy=bass_norm,
        step_sec=step_sec,
        duration_sec=duration,
        search_radius_sec=min(18.0, avg_track_sec * 0.08),
    )

    # Diagnostic summary for logs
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
        description="Analyze a DJ set without timecodes using multi-scale Foote novelty + DP"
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
    starts = detect_boundaries_deep(
        args.audio,
        len(main_tracks),
        out_peaks=peaks,
        out_duration=duration_box,
    )
    enriched_tracks: list[dict[str, Any]] = []
    for idx, (track, sec) in enumerate(zip(main_tracks, starts), 1):
        track["position"] = str(track.get("position") or f"{idx:02d}")
        track["cueSeconds"] = int(sec)
        track["cueFormatted"] = format_cue_hms(int(sec))
        enriched_tracks.append(track)
        print(f"  {idx:02d}. [{track['cueFormatted']}] {track.get('title') or ''}")

    metadata["tracks"] = enriched_tracks
    if duration_box:
        metadata["durationSeconds"] = duration_box[0]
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
