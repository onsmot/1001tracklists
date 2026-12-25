#!/usr/bin/env python3
"""Deep boundary analyzer (MFCC + Chroma CQT + sub-bass RMS < 150 Hz) for sets without timecodes.

Runs inside an isolated ARM64 container (`Dockerfile.splitter`) with single-threaded BLAS
so it never bloats the production `setcast` image or stalls both VPS cores.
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
    """Skip nested mashup/w/ lines so agglomerative clustering uses real song count."""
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


def _decode_to_mono_wav(audio_path: Path, dest_wav: Path, sample_rate: int = 11025) -> None:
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


def detect_boundaries_deep(audio_path: Path, num_tracks: int) -> list[int]:
    """Detect N track start timestamps via beat-synced MFCC + Chroma CQT + sub-bass RMS."""
    import librosa
    import numpy as np

    if num_tracks <= 1:
        return [0]

    target_sr = 11025
    hop_length = 1024  # ~93 ms frames: halves CPU and RAM on long ARM64 sets
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="librosa_wav_") as tmp_dir:
        wav_path = Path(tmp_dir) / "mono.wav"
        print(f"[librosa] Decoding {audio_path.name} via ffmpeg (mono {target_sr} Hz)...", flush=True)
        _decode_to_mono_wav(audio_path, wav_path, sample_rate=target_sr)
        wav_mb = wav_path.stat().st_size / (1024 * 1024)
        print(f"[librosa] Loading {wav_mb:.1f} MB PCM WAV (float32)...", flush=True)
        y, sr = librosa.load(str(wav_path), sr=None, mono=False, dtype=np.float32)

    duration = float(len(y) / sr)
    print(f"[librosa] Audio duration: {format_cue_hms(int(round(duration)))}", flush=True)

    print("[librosa] Tracking beats...", flush=True)
    _tempo, beats = librosa.beat.beat_track(y=y, sr=sr, hop_length=hop_length)
    if len(beats) < num_tracks * 2:
        print("[librosa] Too few beats detected; falling back to even split.", flush=True)
        return [int(round(i * duration / num_tracks)) for i in range(num_tracks)]

    # 1. Timbre (MFCC, weight 1.0)
    print("[librosa] Extracting MFCC (timbre)...", flush=True)
    mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13, hop_length=hop_length)
    mfcc_sync = librosa.util.sync(mfcc, beats, aggregate=np.median)
    mfcc_norm = librosa.util.normalize(mfcc_sync, axis=1).astype(np.float32, copy=False)
    del mfcc, mfcc_sync
    gc.collect()

    # 2. Harmony / tonality (Chroma CQT, weight 1.2) in overlapping ~3-minute chunks
    # Full-file CQT resamples the entire 2h array across 5 octaves in float64/complex128 and OOMs.
    print("[librosa] Extracting Chroma CQT (harmony, chunked)...", flush=True)
    fmin_hz = float(librosa.note_to_hz("C2"))
    n_frames = 1 + len(y) // hop_length
    chroma = np.empty((12, n_frames), dtype=np.float32)
    chunk_frames = 2048  # ~190s per chunk at sr=11025, hop=1024
    pad_frames = 64      # ~5.9s context on each side to eliminate CQT edge artifacts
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
        chroma[:, start_f:end_f] = ch[:, pad_frames : pad_frames + cnt].astype(np.float32, copy=False)
        del seg, ch
        if ci == total_chunks or ci % 10 == 0:
            print(f"[librosa] Chroma CQT chunk {ci}/{total_chunks}", flush=True)
    chroma_sync = librosa.util.sync(chroma, beats, aggregate=np.median)
    chroma_norm = librosa.util.normalize(chroma_sync, axis=1).astype(np.float32, copy=False)
    del chroma, chroma_sync
    gc.collect()

    # 3. Sub-bass energy drops (< 150 Hz, weight 0.8) in vectorized chunks to avoid full STFT OOM
    print("[librosa] Extracting sub-bass RMS (< 150 Hz)...", flush=True)
    n_fft = 2048
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)
    bass_mask = freqs <= 150
    window = np.hanning(n_fft).astype(np.float32)
    pad = n_fft // 2
    n_frames = 1 + len(y) // hop_length
    bass_rms = np.empty((1, n_frames), dtype=np.float32)
    chunk_frames = 512
    for start_f in range(0, n_frames, chunk_frames):
        end_f = min(n_frames, start_f + chunk_frames)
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
        mag = np.abs(np.fft.rfft(buf, axis=1))[:, bass_mask]
        bass_rms[0, start_f:end_f] = np.sqrt(np.mean(mag * mag, axis=1)).astype(np.float32, copy=False)
    del y
    gc.collect()
    bass_sync = librosa.util.sync(bass_rms, beats, aggregate=np.mean)
    bass_norm = librosa.util.normalize(bass_sync, axis=1).astype(np.float32, copy=False)
    del bass_rms, bass_sync
    gc.collect()

    combined = np.vstack([
        mfcc_norm * 1.0,
        chroma_norm * 1.2,
        bass_norm * 0.8,
    ])
    del mfcc_norm, chroma_norm, bass_norm

    print(f"[librosa] Running agglomerative clustering (k={num_tracks})...", flush=True)
    bound_beats = librosa.segment.agglomerative(combined, k=num_tracks)
    bound_times = librosa.frames_to_time(beats[bound_beats], sr=sr, hop_length=hop_length)

    starts = sorted(
        {0.0}
        | {
            round(float(t), 1)
            for t in bound_times
            if 5.0 < float(t) < duration - 5.0
        }
    )

    while len(starts) < num_tracks:
        diffs = [
            (starts[i + 1] if i + 1 < len(starts) else duration) - starts[i]
            for i in range(len(starts))
        ]
        max_idx = int(np.argmax(diffs))
        next_t = starts[max_idx + 1] if max_idx + 1 < len(starts) else duration
        starts.insert(max_idx + 1, round((starts[max_idx] + next_t) / 2.0, 1))

    result = [int(round(t)) for t in starts[:num_tracks]]
    # Ensure strictly increasing integer cue timestamps.
    for i in range(1, len(result)):
        if result[i] <= result[i - 1]:
            result[i] = result[i - 1] + 1

    elapsed = time.monotonic() - started
    print(f"[librosa] Analysis done in {elapsed:.1f}s", flush=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Analyze a DJ set without timecodes using MFCC + Chroma CQT + sub-bass RMS"
    )
    parser.add_argument("--metadata-json", type=Path, required=True, help="Input metadata.json")
    parser.add_argument("--audio", type=Path, required=True, help="Input MP3/M4A file")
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

    starts = detect_boundaries_deep(args.audio, len(main_tracks))
    enriched_tracks: list[dict[str, Any]] = []
    for idx, (track, sec) in enumerate(zip(main_tracks, starts), 1):
        track["position"] = str(track.get("position") or f"{idx:02d}")
        track["cueSeconds"] = int(sec)
        track["cueFormatted"] = format_cue_hms(int(sec))
        enriched_tracks.append(track)
        print(f"  {idx:02d}. [{track['cueFormatted']}] {track.get('title') or ''}")

    metadata["tracks"] = enriched_tracks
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
