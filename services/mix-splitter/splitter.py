"""Standalone DJ mix splitter & transition detector (experimental service).

Implements the full hybrid EDM segmentation pipeline on lightweight
``numpy`` + ``scipy`` + ``ffmpeg`` (no heavy ``librosa``/``numba``/``llvmlite``
dependency on ARM VPS), with a pure-Python stdlib fallback for local tests:

- **Features**: 13-coeff MFCC (timbre/bass envelope), 12-bin CENS-like Chroma
  (harmony/key shifts), 16 log-spaced frequency bands (sub-bass 30..170 Hz
  bass-swap detection), and HPSS-style temporal percussive novelty.
- **Beat-sync**: autocorrelation tempo estimation on the percussive onset
  envelope + dynamic-programming beat grid, median-aggregating features per
  beat and measuring phrase novelty over 8- or 16-beat EDM windows.
- **Segmentation**: globally optimal contiguous ``k``-segment partitioning
  (Ward/SSE dynamic programming, equivalent to optimal agglomerative
  segmentation for ``k = len(tracklist)``).
- **Smart Shazam**: optional two-stage ``shazamio`` scan sampling 12s clips
  from the middle of candidate segments (avoiding blended transitions) with
  rate-limit pauses, exponential backoff on 429, and optional proxy support.
- **Exports**: timestamped ``tracklist.txt``, standard ``mix.cue``, JSON
  diagnostics (tempo, bass-swap, chroma/MFCC peaks), and optional MP3 cutting.
"""

from __future__ import annotations

import asyncio
import functools
import json
import math
import os
import re
import statistics
import subprocess
import tempfile
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    import numpy as np  # type: ignore

    _HAS_NUMPY = True
except Exception:  # pragma: no cover - optional acceleration
    np = None  # type: ignore
    _HAS_NUMPY = False

try:
    from scipy.ndimage import median_filter  # type: ignore

    _HAS_SCIPY = True
except Exception:  # pragma: no cover - optional acceleration
    median_filter = None  # type: ignore
    _HAS_SCIPY = False


_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE = re.compile(r"\s+")
_TS_LINE_RE = re.compile(
    r"^\s*(?:\[)?(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.\d+)?(?:\])?\s*[-–—|]?\s*(.+?)\s*$"
)
_NUM_PREFIX_RE = re.compile(r"^\s*\d{1,3}\s*[.)]\s*")
_BRACKET_TAIL_RE = re.compile(r"\s*\[[^\]]{1,60}\]\s*$")
_HEADER_SKIP_RE = re.compile(r"^\s*(?:tracklist|треклист)\s*:?\s*$", re.IGNORECASE)
_OVERLAY_LINE_RE = re.compile(r"^w/(?:\.\s*|\s+)", re.IGNORECASE)
_NORM_TOKEN_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)
_TITLE_SEP_RE = re.compile(r"\s+[—–-]\s+")

ANALYSIS_SR = 11025
ANALYSIS_N_FFT = 1024
ANALYSIS_HOP = 512
NUM_BANDS = 16
NUM_MEL_FILTERS = 26
NUM_MFCC = 13
NUM_CHROMA = 12
BASS_BAND_COUNT = 3  # ~30-170 Hz sub/bass range
PERC_START_BAND = 4  # ~200+ Hz percussive/transient range

PROFILES: dict[str, dict[str, float]] = {
    "auto": {
        "window_sec": 4.0,
        "bass_window_sec": 3.0,
        "phrase_beats": 8,
        "w_mfcc_chroma": 0.25,
        "w_spectral": 0.15,
        "w_bass": 0.15,
        "w_perc": 0.45,
        "dp_w_mfcc_chroma": 0.25,
        "dp_w_spectral": 0.15,
        "dp_w_bass": 0.10,
        "dp_w_perc": 0.50,
        "dp_prior_lam": 1.8,
        "dp_bd_strength": 1.0,
        "snap_sec": 0.40,
        "bpm_min": 80.0,
        "bpm_max": 180.0,
    },
    "four_on_floor": {
        "window_sec": 4.0,
        "bass_window_sec": 3.0,
        "phrase_beats": 8,
        "w_mfcc_chroma": 0.22,
        "w_spectral": 0.13,
        "w_bass": 0.15,
        "w_perc": 0.50,
        "dp_w_mfcc_chroma": 0.22,
        "dp_w_spectral": 0.13,
        "dp_w_bass": 0.10,
        "dp_w_perc": 0.55,
        "dp_prior_lam": 2.0,
        "dp_bd_strength": 1.0,
        "snap_sec": 0.35,
        "bpm_min": 115.0,
        "bpm_max": 146.0,
    },
    "techno_long": {
        "window_sec": 6.0,
        "bass_window_sec": 4.5,
        "phrase_beats": 16,
        "w_mfcc_chroma": 0.22,
        "w_spectral": 0.13,
        "w_bass": 0.10,
        "w_perc": 0.55,
        "dp_w_mfcc_chroma": 0.20,
        "dp_w_spectral": 0.12,
        "dp_w_bass": 0.08,
        "dp_w_perc": 0.60,
        "dp_prior_lam": 2.0,
        "dp_bd_strength": 1.0,
        "snap_sec": 0.30,
        "bpm_min": 118.0,
        "bpm_max": 152.0,
    },
    "bass_breaks": {
        "window_sec": 2.0,
        "bass_window_sec": 1.8,
        "phrase_beats": 8,
        "w_mfcc_chroma": 0.25,
        "w_spectral": 0.15,
        "w_bass": 0.20,
        "w_perc": 0.40,
        "dp_w_mfcc_chroma": 0.25,
        "dp_w_spectral": 0.15,
        "dp_w_bass": 0.20,
        "dp_w_perc": 0.40,
        "dp_prior_lam": 1.4,
        "dp_bd_strength": 0.5,
        "snap_sec": 0.45,
        "bpm_min": 75.0,
        "bpm_max": 185.0,
    },
}


@dataclass(frozen=True)
class TracklistEntry:
    index: int
    artist: str
    title: str
    raw: str
    hint_sec: float | None = None


@dataclass(frozen=True)
class TransitionCandidate:
    time_sec: float
    score: float


@dataclass(frozen=True)
class TransitionResult:
    time_sec: float
    confidence: float
    bass_swap_sec: float
    harmonic_shift_sec: float
    perc_peak_sec: float
    window_start_sec: float
    window_end_sec: float
    profile: str
    bpm: float = 0.0
    beat_synced: bool = False
    candidates: list[TransitionCandidate] = field(default_factory=list)


@dataclass(frozen=True)
class AnchorHit:
    time_sec: float
    artist: str
    title: str
    raw: str


@dataclass(frozen=True)
class SplitSegment:
    index: int
    artist: str
    title: str
    start_sec: float
    end_sec: float
    confidence: float
    source: str
    output_file: str = ""


@dataclass(frozen=True)
class MixAnalysisResult:
    input_name: str
    duration_sec: float
    profile: str
    mode: str
    tracks: list[SplitSegment]
    transitions: list[TransitionResult]
    tracklist_txt: str
    cue_content: str
    anchors_found: int = 0
    shazam_queries: int = 0
    avg_bpm: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_profile(profile: str) -> str:
    p = (profile or "auto").strip().lower()
    return p if p in PROFILES else "auto"


def sanitize_filename(value: str, fallback: str = "Track", max_len: int = 100) -> str:
    cleaned = _INVALID_FS_CHARS.sub(" ", value or "")
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip(" ._-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len].strip(" ._-") or fallback


def format_timestamp(seconds: float, *, include_hours: bool | None = None) -> str:
    sec = max(0.0, float(seconds))
    total_int = int(round(sec))
    h, rem = divmod(total_int, 3600)
    m, s = divmod(rem, 60)
    if include_hours is True or (include_hours is None and h > 0):
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_cue_time(seconds: float) -> str:
    """Format seconds as standard CUE ``MM:SS:FF`` (75 frames per second)."""
    total_frames = max(0, int(round(float(seconds) * 75.0)))
    total_sec, frames = divmod(total_frames, 75)
    minutes, secs = divmod(total_sec, 60)
    return f"{minutes:02d}:{secs:02d}:{frames:02d}"


def _split_artist_title(text: str) -> tuple[str, str]:
    clean = _BRACKET_TAIL_RE.sub("", text).strip()
    m = _TITLE_SEP_RE.search(clean)
    if m:
        artist = clean[: m.start()].strip()
        title = clean[m.end() :].strip()
        if artist and title:
            return artist, title
    if " - " in clean:
        a, t = clean.split(" - ", 1)
        return a.strip() or "Unknown Artist", t.strip() or clean
    return "Unknown Artist", clean


def parse_tracklist_text(text: str) -> list[TracklistEntry]:
    """Parse plain or timestamped DJ tracklists into structured entries."""
    entries: list[TracklistEntry] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or _HEADER_SKIP_RE.match(line):
            continue
        hint_sec: float | None = None
        m_ts = _TS_LINE_RE.match(line)
        body = line
        if m_ts:
            hrs = int(m_ts.group(1) or 0)
            mins = int(m_ts.group(2))
            secs = int(m_ts.group(3))
            hint_sec = float(hrs * 3600 + mins * 60 + secs)
            body = m_ts.group(4).strip()
        body = _NUM_PREFIX_RE.sub("", body).strip()
        if not body or _OVERLAY_LINE_RE.match(body):
            continue
        artist, title = _split_artist_title(body)
        entries.append(
            TracklistEntry(
                index=len(entries) + 1,
                artist=artist,
                title=title,
                raw=body,
                hint_sec=hint_sec,
            )
        )
    return entries


TRACKLIST_EXTS = frozenset({".txt", ".cue", ".lrc"})
_CUE_TRACK_RE = re.compile(r"^\s*TRACK\s+\d+\s+AUDIO\b", re.IGNORECASE)
_CUE_QUOTED_RE = re.compile(r'^\s*(TITLE|PERFORMER)\s+"(.*)"\s*$', re.IGNORECASE)
_CUE_INDEX_RE = re.compile(r"^\s*INDEX\s+01\s+(\d+):(\d{2}):(\d{2})\s*$", re.IGNORECASE)
_LRC_META_RE = re.compile(r"^\s*\[(?:ar|ti|al|by|offset|length|re|ve|id):.*\]\s*$", re.IGNORECASE)
_NOISE_TXT_NAMES = frozenset({"readme.txt", "notes.txt", "info.txt", "license.txt", "changelog.txt"})


def parse_cue_to_tracklist_text(cue_text: str) -> str:
    """Convert standard CUE sheet text into timestamped ``MM:SS Artist - Title`` lines."""
    items: list[tuple[float | None, str, str]] = []
    in_track = False
    cur_title = ""
    cur_perf = ""
    cur_sec: float | None = None

    def _flush() -> None:
        nonlocal cur_title, cur_perf, cur_sec
        if cur_title or cur_perf:
            items.append((cur_sec, cur_perf.strip(), cur_title.strip()))
        cur_title = ""
        cur_perf = ""
        cur_sec = None

    for raw_line in (cue_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _CUE_TRACK_RE.match(line):
            if in_track:
                _flush()
            in_track = True
            continue
        if not in_track:
            continue
        m_q = _CUE_QUOTED_RE.match(line)
        if m_q:
            key = m_q.group(1).upper()
            val = m_q.group(2).strip()
            if key == "TITLE":
                cur_title = val
            else:
                cur_perf = val
            continue
        m_idx = _CUE_INDEX_RE.match(line)
        if m_idx:
            mins = int(m_idx.group(1))
            secs = int(m_idx.group(2))
            frames = int(m_idx.group(3))
            cur_sec = mins * 60.0 + secs + frames / 75.0
    if in_track:
        _flush()

    use_hours = any((sec or 0.0) >= 3600.0 for sec, _, _ in items)
    lines: list[str] = []
    for sec, perf, title in items:
        label = f"{perf} - {title}" if (perf and title) else (title or perf)
        if not label:
            continue
        if sec is not None:
            lines.append(f"{format_timestamp(sec, include_hours=use_hours)} {label}")
        else:
            lines.append(label)
    return "\n".join(lines) + ("\n" if lines else "")


def strip_lrc_metadata(lrc_text: str) -> str:
    """Drop LRC header tags (``[ar:...]``, ``[ti:...]``) while keeping track lines."""
    lines = [
        line.strip()
        for line in (lrc_text or "").splitlines()
        if line.strip() and not _LRC_META_RE.match(line)
    ]
    return "\n".join(lines) + ("\n" if lines else "")


def rank_folder_tracklists(audio_stem: str, candidate_names: list[str]) -> list[str]:
    """Rank sidecar tracklist filenames (``.txt``, ``.cue``, ``.lrc``) in memory."""
    stem_low = (audio_stem or "").lower()
    scored: list[tuple[int, str, str]] = []
    for name in candidate_names:
        name_low = name.lower()
        dot = name_low.rfind(".")
        ext = name_low[dot:] if dot >= 0 else ""
        if ext not in TRACKLIST_EXTS:
            continue
        if ext == ".txt" and name_low in _NOISE_TXT_NAMES:
            continue
        if name_low == "tracklist.txt":
            rank = 0
        elif name_low == f"{stem_low}.tracklist.txt":
            rank = 1
        elif name_low == f"{stem_low}.txt":
            rank = 2
        elif name_low == f"{stem_low}.cue":
            rank = 3
        elif name_low == "mix.cue":
            rank = 4
        elif name_low == f"{stem_low}.lrc":
            rank = 5
        elif ext == ".txt" and "tracklist" in name_low:
            rank = 6
        elif ext == ".cue":
            rank = 7
        elif ext == ".lrc":
            rank = 8
        else:
            rank = 9
        scored.append((rank, name_low, name))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored]


def find_folder_tracklists(audio_path: Path) -> list[Path]:
    """Return ranked sidecar tracklist files (``.txt``, ``.cue``, ``.lrc``) next to ``audio_path``."""
    parent = audio_path.parent
    if not parent.is_dir():
        return []
    by_name: dict[str, Path] = {}
    try:
        children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for child in children:
        if not child.is_file():
            continue
        if child.suffix.lower() not in TRACKLIST_EXTS:
            continue
        by_name[child.name] = child
    return [by_name[n] for n in rank_folder_tracklists(audio_path.stem, list(by_name.keys()))]


def read_sidecar_tracklist(path: Path, *, max_bytes: int = 256 * 1024) -> str:
    """Safely read a sidecar ``.txt``, ``.cue``, or ``.lrc`` tracklist as plain text."""
    with path.open("rb") as fh:
        raw_bytes = fh.read(max_bytes + 1)
    if len(raw_bytes) > max_bytes:
        raise ValueError("Tracklist file exceeds 256 KB limit")
    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="ignore")
    ext = path.suffix.lower()
    if ext == ".cue":
        return parse_cue_to_tracklist_text(text)
    if ext == ".lrc":
        return strip_lrc_metadata(text)
    return text.strip() + ("\n" if text.strip() else "")



def probe_duration_sec(audio_path: Path, ffprobe_bin: str = "ffprobe") -> float:
    """Return audio duration in seconds via ``ffprobe``."""
    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()}")
    val = (proc.stdout or "").strip()
    try:
        dur = float(val)
    except ValueError as exc:
        raise RuntimeError(f"Invalid duration from ffprobe: {val!r}") from exc
    if dur <= 0:
        raise RuntimeError("Audio file has zero duration")
    return dur


def read_pcm_window(
    audio_path: Path,
    start_sec: float,
    end_sec: float,
    *,
    sample_rate: int = ANALYSIS_SR,
    ffmpeg_bin: str = "ffmpeg",
) -> Any:
    """Decode mono float PCM samples in ``[-1, 1]`` for ``[start_sec, end_sec]``."""
    t0 = max(0.0, float(start_sec))
    dur = max(0.1, float(end_sec) - t0)
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-ss", f"{t0:.3f}",
        "-t", f"{dur:.3f}",
        "-i", str(audio_path),
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False, timeout=120)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"ffmpeg decode failed: {err}")
    raw = proc.stdout
    if _HAS_NUMPY:
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    import array

    arr = array.array("h")
    arr.frombytes(raw[: len(raw) - (len(raw) % 2)])
    return [s / 32768.0 for s in arr]


# ---------------------------------------------------------------------------
# Filterbanks: log bands, Mel -> MFCC (13), and 12-bin Chroma (CENS-like)
# ---------------------------------------------------------------------------


def _hz_to_mel(hz: float) -> float:
    return 2595.0 * math.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: float) -> float:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _make_log_band_edges(n_fft: int, sample_rate: int, num_bands: int) -> list[tuple[int, int]]:
    nyq = sample_rate / 2.0
    min_f = 30.0
    max_f = min(nyq, 5500.0)
    bin_hz = sample_rate / float(n_fft)
    edges: list[tuple[int, int]] = []
    for i in range(num_bands):
        f0 = min_f * ((max_f / min_f) ** (i / num_bands))
        f1 = min_f * ((max_f / min_f) ** ((i + 1) / num_bands))
        b0 = max(1, int(math.floor(f0 / bin_hz)))
        b1 = min(n_fft // 2, max(b0 + 1, int(math.ceil(f1 / bin_hz))))
        edges.append((b0, b1))
    return edges


def _make_mel_filterbank(
    n_fft: int, sample_rate: int, n_mels: int = NUM_MEL_FILTERS
) -> list[list[float]]:
    n_bins = n_fft // 2 + 1
    mel_min = _hz_to_mel(30.0)
    mel_max = _hz_to_mel(min(sample_rate / 2.0, 5500.0))
    mel_pts = [mel_min + (mel_max - mel_min) * i / (n_mels + 1) for i in range(n_mels + 2)]
    bins = [min(n_bins - 1, max(0, int(round(_mel_to_hz(m) * n_fft / sample_rate)))) for m in mel_pts]
    fb = [[0.0] * n_bins for _ in range(n_mels)]
    for m in range(1, n_mels + 1):
        f_left, f_center, f_right = bins[m - 1], bins[m], bins[m + 1]
        if f_center <= f_left:
            f_center = min(n_bins - 1, f_left + 1)
        if f_right <= f_center:
            f_right = min(n_bins - 1, f_center + 1)
        for k in range(f_left, f_center):
            fb[m - 1][k] = (k - f_left) / max(1, f_center - f_left)
        for k in range(f_center, f_right + 1):
            fb[m - 1][k] = max(0.0, (f_right - k) / max(1, f_right - f_center))
    return fb


def _make_dct_matrix(n_mfcc: int, n_mels: int) -> list[list[float]]:
    scale = math.sqrt(2.0 / n_mels)
    return [
        [scale * math.cos(math.pi * c * (m + 0.5) / n_mels) for m in range(n_mels)]
        for c in range(n_mfcc)
    ]


def _make_chroma_matrix(
    n_fft: int, sample_rate: int, n_chroma: int = NUM_CHROMA
) -> list[list[float]]:
    n_bins = n_fft // 2 + 1
    mat = [[0.0] * n_bins for _ in range(n_chroma)]
    bin_hz = sample_rate / float(n_fft)
    for k in range(1, n_bins):
        freq = k * bin_hz
        if freq < 55.0 or freq > 4200.0:
            continue
        midi = 69.0 + 12.0 * math.log2(freq / 440.0)
        pc = int(round(midi)) % n_chroma
        # Favor musically centered bins via soft gaussian weight.
        frac = midi - round(midi)
        mat[pc][k] += math.exp(-0.5 * (frac / 0.35) ** 2)
    return mat


def _radix2_fft(buf: list[complex]) -> list[complex]:
    """Iterative Cooley-Tukey radix-2 FFT (stdlib fallback when numpy is absent)."""
    n = len(buf)
    out = list(buf)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        half = size // 2
        angle = -2.0 * math.pi / size
        w_step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = out[start + k]
                v = out[start + k + half] * w
                out[start + k] = u + v
                out[start + k + half] = u - v
                w *= w_step
        size <<= 1
    return out


def _l2_normalize_rows(rows: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for row in rows:
        norm = math.sqrt(sum(v * v for v in row))
        if norm > 1e-6:
            out.append([v / norm for v in row])
        else:
            out.append([0.0] * len(row))
    return out


@dataclass
class FrameFeatures:
    bands: list[list[float]]
    mfcc: list[list[float]]
    chroma: list[list[float]]
    frame_step: float

    def slice_frames(self, start_idx: int, end_idx: int) -> "FrameFeatures":
        s = max(0, start_idx)
        e = min(len(self.bands), max(s, end_idx))
        return FrameFeatures(
            self.bands[s:e],
            self.mfcc[s:e],
            self.chroma[s:e],
            self.frame_step,
        )

    def combined_vectors(self) -> list[list[float]]:
        """Return compact L2-normalized ``[MFCC(1..12), Chroma(12), Bass(3)]`` vectors."""
        if not self.bands or not self.mfcc or not self.chroma:
            return []
        if _HAS_NUMPY:
            mfcc_arr = np.asarray(self.mfcc, dtype=np.float32)[:, 1:]
            m_norm = np.linalg.norm(mfcc_arr, axis=1, keepdims=True)
            mfcc_arr = np.where(m_norm > 1e-6, mfcc_arr / np.maximum(m_norm, 1e-6), 0.0)

            ch_arr = np.asarray(self.chroma, dtype=np.float32)
            c_norm = np.linalg.norm(ch_arr, axis=1, keepdims=True)
            ch_arr = np.where(c_norm > 1e-6, ch_arr / np.maximum(c_norm, 1e-6), 0.0)

            b_arr = np.log1p(np.asarray(self.bands, dtype=np.float32)[:, :BASS_BAND_COUNT] * 20.0)
            b_norm = np.linalg.norm(b_arr, axis=1, keepdims=True)
            b_arr = np.where(b_norm > 1e-6, (b_arr / np.maximum(b_norm, 1e-6)) * 0.85, 0.0)

            return np.concatenate([mfcc_arr, ch_arr, b_arr], axis=1).tolist()

        mfcc_norm = _l2_normalize_rows([r[1:] for r in self.mfcc])  # drop C0 loudness offset
        chroma_norm = _l2_normalize_rows(self.chroma)
        bass_raw = [[math.log1p(v * 20.0) for v in r[:BASS_BAND_COUNT]] for r in self.bands]
        bass_norm = _l2_normalize_rows(bass_raw)
        out: list[list[float]] = []
        for m_row, c_row, b_row in zip(mfcc_norm, chroma_norm, bass_norm):
            out.append(
                [v * 1.0 for v in m_row]
                + [v * 1.0 for v in c_row]
                + [v * 0.85 for v in b_row]
            )
        return out


@functools.lru_cache(maxsize=4)
def _cached_filterbanks(
    n_fft: int,
    sample_rate: int,
    num_bands: int = NUM_BANDS,
    n_mels: int = NUM_MEL_FILTERS,
    n_mfcc: int = NUM_MFCC,
    n_chroma: int = NUM_CHROMA,
) -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    """Cache filterbank definitions and transposed float32 numpy matrices across chunks."""
    band_edges = _make_log_band_edges(n_fft, sample_rate, num_bands)
    mel_fb = _make_mel_filterbank(n_fft, sample_rate, n_mels)
    dct_mat = _make_dct_matrix(n_mfcc, n_mels)
    chroma_mat = _make_chroma_matrix(n_fft, sample_rate, n_chroma)
    if _HAS_NUMPY:
        mel_t = np.asarray(mel_fb, dtype=np.float32).T.copy()
        dct_t = np.asarray(dct_mat, dtype=np.float32).T.copy()
        ch_t = np.asarray(chroma_mat, dtype=np.float32).T.copy()
    else:
        mel_t = dct_t = ch_t = None
    return band_edges, mel_fb, dct_mat, chroma_mat, mel_t, dct_t, ch_t


def extract_frame_features(
    samples: Any,
    *,
    sample_rate: int = ANALYSIS_SR,
    n_fft: int = ANALYSIS_N_FFT,
    hop: int = ANALYSIS_HOP,
) -> FrameFeatures:
    """Extract 16 log-bands, 13-coeff MFCC, and 12-bin CENS-like Chroma."""
    band_edges, mel_fb, dct_mat, chroma_mat, mel_t, dct_t, ch_t = _cached_filterbanks(
        n_fft, sample_rate, NUM_BANDS, NUM_MEL_FILTERS, NUM_MFCC, NUM_CHROMA
    )
    frame_step = hop / float(sample_rate)

    if _HAS_NUMPY:
        y = np.asarray(samples, dtype=np.float32)
        if y.size < n_fft:
            return FrameFeatures([], [], [], frame_step)
        win = np.hanning(n_fft).astype(np.float32)
        num_frames = 1 + (y.size - n_fft) // hop
        frames = np.lib.stride_tricks.sliding_window_view(y, n_fft)[::hop][:num_frames]
        mag = np.abs(np.fft.rfft(frames * win, axis=1))
        power = (mag * mag).astype(np.float32)

        bands = np.zeros((num_frames, NUM_BANDS), dtype=np.float32)
        for bi, (b0, b1) in enumerate(band_edges):
            bands[:, bi] = np.mean(mag[:, b0:b1], axis=1)

        mel_e = np.log1p(power @ mel_t * 100.0)
        mfcc = mel_e @ dct_t

        chroma = np.log1p(mag @ ch_t * 10.0)
        # CENS-like light L1 normalization across 12 pitch classes.
        c_sum = np.sum(chroma, axis=1, keepdims=True) + 1e-6
        chroma = chroma / c_sum
        return FrameFeatures(bands.tolist(), mfcc.tolist(), chroma.tolist(), frame_step)

    n_samples = len(samples)
    if n_samples < n_fft:
        return FrameFeatures([], [], [], frame_step)
    win = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n_fft - 1)) for i in range(n_fft)]
    bands_out: list[list[float]] = []
    mfcc_out: list[list[float]] = []
    chroma_out: list[list[float]] = []
    for start in range(0, n_samples - n_fft + 1, hop):
        buf = [complex(samples[start + i] * win[i], 0.0) for i in range(n_fft)]
        spec = _radix2_fft(buf)
        mags = [abs(c) for c in spec[: n_fft // 2 + 1]]
        powers = [m * m for m in mags]

        b_row = [sum(mags[b0:b1]) / max(1, b1 - b0) for b0, b1 in band_edges]
        mel_e = [
            math.log1p(sum(powers[k] * w for k, w in enumerate(row) if w > 0.0) * 100.0)
            for row in mel_fb
        ]
        m_row = [sum(mel_e[j] * d_row[j] for j in range(NUM_MEL_FILTERS)) for d_row in dct_mat]
        c_raw = [
            math.log1p(sum(mags[k] * w for k, w in enumerate(row) if w > 0.0) * 10.0)
            for row in chroma_mat
        ]
        c_sum = sum(c_raw) + 1e-6
        c_row = [v / c_sum for v in c_raw]

        bands_out.append(b_row)
        mfcc_out.append(m_row)
        chroma_out.append(c_row)
    return FrameFeatures(bands_out, mfcc_out, chroma_out, frame_step)


def compute_band_spectrogram(
    samples: Any,
    *,
    sample_rate: int = ANALYSIS_SR,
    n_fft: int = ANALYSIS_N_FFT,
    hop: int = ANALYSIS_HOP,
    num_bands: int = NUM_BANDS,  # kept for backwards compatibility
) -> tuple[list[list[float]], float]:
    del num_bands
    feats = extract_frame_features(samples, sample_rate=sample_rate, n_fft=n_fft, hop=hop)
    return feats.bands, feats.frame_step


def _robust_zscore(values: list[float]) -> list[float]:
    if not values:
        return []
    med = statistics.median(values)
    abs_dev = [abs(v - med) for v in values]
    mad = statistics.median(abs_dev)
    scale = 1.4826 * mad
    if scale < 1e-6:
        mean_v = sum(values) / len(values)
        var = sum((v - mean_v) ** 2 for v in values) / max(1, len(values))
        scale = math.sqrt(var)
    if scale < 1e-6:
        return [0.0 for _ in values]
    return [(v - med) / scale for v in values]


def _smooth_series(values: list[float], radius: int) -> list[float]:
    if radius <= 0 or len(values) < 3:
        return list(values)
    n = len(values)
    out = [0.0] * n
    prefix = [0.0] * (n + 1)
    for i, v in enumerate(values):
        prefix[i + 1] = prefix[i] + v
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n, i + radius + 1)
        out[i] = (prefix[hi] - prefix[lo]) / (hi - lo)
    return out


def _compute_hpss_percussive_novelty(bands: list[list[float]]) -> list[float]:
    """Suppress sustained harmonic pads via temporal median filter and track positive flux."""
    n = len(bands)
    if n < 3:
        return [0.0] * n
    if _HAS_NUMPY and _HAS_SCIPY:
        arr = np.log1p(np.asarray(bands, dtype=np.float32) * 20.0)
        harm = median_filter(arr, size=(9, 1))
        perc = np.maximum(0.0, arr - harm)
        diff = np.diff(perc[:, PERC_START_BAND:], axis=0, prepend=perc[:1, PERC_START_BAND:])
        flux = np.mean(np.maximum(0.0, diff), axis=1)
        return flux.tolist()

    log_b = [[math.log1p(v * 20.0) for v in row] for row in bands]
    num_bands = len(log_b[0])

    flux = [0.0] * n
    for t in range(1, n):
        lo = max(0, t - 4)
        hi = min(n, t + 5)
        acc = 0.0
        count = 0
        for b in range(PERC_START_BAND, num_bands):
            win_vals = sorted(log_b[k][b] for k in range(lo, hi))
            harm = win_vals[len(win_vals) // 2]
            prev_p = max(0.0, log_b[t - 1][b] - harm)
            cur_p = max(0.0, log_b[t][b] - harm)
            if cur_p > prev_p:
                acc += cur_p - prev_p
            count += 1
        flux[t] = acc / max(1, count)
    return flux


# ---------------------------------------------------------------------------
# Beat tracking (autocorrelation tempo + DP beat grid on percussive envelope)
# ---------------------------------------------------------------------------


def estimate_beats(
    onset_env: list[float],
    frame_step: float,
    *,
    bpm_min: float = 80.0,
    bpm_max: float = 180.0,
) -> tuple[float, list[int]]:
    """Estimate ``(bpm, beat_frame_indices)`` from a percussive onset envelope."""
    n = len(onset_env)
    if n < 24 or frame_step <= 0:
        return 0.0, []
    mean_e = sum(onset_env) / n
    centered = [v - mean_e for v in onset_env]
    energy = sum(v * v for v in centered)
    if energy < 1e-6:
        return 0.0, []

    lag_min = max(2, int(round((60.0 / bpm_max) / frame_step)))
    lag_max = min(n // 2, int(round((60.0 / bpm_min) / frame_step)))
    if lag_max <= lag_min + 1:
        return 0.0, []

    best_lag = lag_min
    best_score = -1e18
    if _HAS_NUMPY:
        c_arr = np.asarray(centered, dtype=np.float64)
        for lag in range(lag_min, lag_max + 1):
            lim = n - lag
            ac = float(np.dot(c_arr[:lim], c_arr[lag:])) / max(1, lim)
            bpm_cand = 60.0 / (lag * frame_step)
            prior = math.exp(-0.5 * ((math.log2(bpm_cand / 128.0)) / 0.55) ** 2)
            sc = ac * prior
            if sc > best_score:
                best_score = sc
                best_lag = lag
    else:
        for lag in range(lag_min, lag_max + 1):
            ac = 0.0
            lim = n - lag
            for i in range(lim):
                ac += centered[i] * centered[i + lag]
            ac /= max(1, lim)
            # Gentle prior centered around 128 BPM to reduce octave confusion.
            bpm_cand = 60.0 / (lag * frame_step)
            prior = math.exp(-0.5 * ((math.log2(bpm_cand / 128.0)) / 0.55) ** 2)
            sc = ac * prior
            if sc > best_score:
                best_score = sc
                best_lag = lag

    if best_score <= 0.0:
        return 0.0, []

    bpm = round(60.0 / (best_lag * frame_step), 1)
    # Lightweight Ellis-style DP beat tracker anchored to percussive peaks.
    period = float(best_lag)
    win_lo = max(1, int(round(period * 0.5)))
    win_hi = min(n - 1, int(round(period * 2.0)))
    max_env = max(max(onset_env), 1e-6)
    norm_env = [v / max_env for v in onset_env]

    tightness = 18.0
    if _HAS_NUMPY:
        score_arr = np.zeros(n, dtype=np.float64)
        back_arr = np.full(n, -1, dtype=np.int32)
        env_arr = np.asarray(norm_env, dtype=np.float64)
        dists = np.arange(win_lo, win_hi + 1, dtype=np.float64)
        pen_table = -tightness * (np.log(np.maximum(dists / period, 1e-3)) ** 2)
        for i in range(n):
            j_end = i - win_lo
            if j_end >= 0:
                j_start = max(0, i - win_hi)
                span = j_end - j_start + 1
                cands = score_arr[j_start : j_end + 1] + pen_table[:span][::-1]
                rel = int(np.argmax(cands))
                best_cand = float(cands[rel])
                if best_cand > 0.0:
                    score_arr[i] = env_arr[i] + best_cand
                    back_arr[i] = j_start + rel
                    continue
            score_arr[i] = env_arr[i]
        tail_start = max(0, n - int(round(period * 1.5)))
        cur = tail_start + int(np.argmax(score_arr[tail_start:]))
        beats = []
        while cur >= 0:
            beats.append(cur)
            cur = int(back_arr[cur])
        beats.reverse()
        return bpm, beats

    score = [0.0] * n
    back = [-1] * n
    for i in range(n):
        best_prev = 0.0
        best_j = -1
        j_start = max(0, i - win_hi)
        j_end = i - win_lo
        if j_end >= j_start:
            for j in range(j_start, j_end + 1):
                ratio = (i - j) / period
                pen = -tightness * (math.log(max(ratio, 1e-3)) ** 2)
                cand = score[j] + pen
                if cand > best_prev:
                    best_prev = cand
                    best_j = j
        score[i] = norm_env[i] + best_prev
        back[i] = best_j

    tail_start = max(0, n - int(round(period * 1.5)))
    cur = max(range(tail_start, n), key=lambda i: score[i])
    beats = []
    while cur >= 0:
        beats.append(cur)
        cur = back[cur]
    beats.reverse()
    return bpm, beats


def _median_aggregate_by_beats(vectors: list[list[float]], beats: list[int]) -> list[list[float]]:
    if len(beats) < 4 or not vectors:
        return []
    dim = len(vectors[0])
    out: list[list[float]] = []
    for i in range(len(beats) - 1):
        b0 = max(0, beats[i])
        b1 = min(len(vectors), max(b0 + 1, beats[i + 1]))
        slice_v = vectors[b0:b1]
        med_row = [statistics.median(r[d] for r in slice_v) for d in range(dim)]
        out.append(med_row)
    return out


# ---------------------------------------------------------------------------
# Transition curves & exact boundary detection
# ---------------------------------------------------------------------------


def _feature_novelty_curve(
    vectors: list[list[float]],
    window: int,
) -> list[float]:
    n = len(vectors)
    if n < 2 * window + 2 or not vectors:
        return [0.0] * n
    dim = len(vectors[0])
    pref = [[0.0] * dim for _ in range(n + 1)]
    for t in range(n):
        rp = pref[t]
        rv = vectors[t]
        pref[t + 1] = [rp[d] + rv[d] for d in range(dim)]

    nov = [0.0] * n
    for t in range(window, n - window):
        left = [(pref[t][d] - pref[t - window][d]) / window for d in range(dim)]
        right = [(pref[t + window][d] - pref[t][d]) / window for d in range(dim)]
        dist = math.sqrt(sum((r - l) ** 2 for l, r in zip(left, right)))
        nov[t] = dist
    return nov


def compute_transition_curves(
    bands: list[list[float]],
    frame_step: float,
    profile_name: str = "auto",
    *,
    feats: FrameFeatures | None = None,
) -> dict[str, Any]:
    """Compute MFCC+Chroma, spectral-shift, bass-swap, percussive, and combined curves."""
    cfg = PROFILES[normalize_profile(profile_name)]
    n = len(bands)
    if n < 6:
        zeros = [0.0] * n
        return {
            "mfcc_chroma": zeros,
            "spectral": zeros,
            "bass": zeros,
            "perc": zeros,
            "perc_raw": zeros,
            "combined": zeros,
            "bpm": 0.0,
            "beat_synced": False,
        }

    log_b = [[math.log1p(v * 20.0) for v in row] for row in bands]
    num_bands = len(log_b[0])

    pref = [[0.0] * num_bands for _ in range(n + 1)]
    for t in range(n):
        row_p = pref[t]
        row_b = log_b[t]
        pref[t + 1] = [row_p[b] + row_b[b] for b in range(num_bands)]

    w_spec = max(3, min(n // 4, int(round(cfg["window_sec"] / frame_step))))
    w_bass = max(2, min(n // 4, int(round(cfg["bass_window_sec"] / frame_step))))

    spectral = [0.0] * n
    bass = [0.0] * n
    for t in range(w_spec, n - w_spec):
        left = [(pref[t][b] - pref[t - w_spec][b]) / w_spec for b in range(num_bands)]
        right = [(pref[t + w_spec][b] - pref[t][b]) / w_spec for b in range(num_bands)]
        dot = sum(l * r for l, r in zip(left, right))
        nl = math.sqrt(sum(l * l for l in left))
        nr = math.sqrt(sum(r * r for r in right))
        cos_dist = 1.0 - (dot / (nl * nr)) if (nl > 1e-6 and nr > 1e-6) else 0.0
        l1_diff = sum(abs(l - r) for l, r in zip(left, right)) / num_bands
        spectral[t] = cos_dist * 4.0 + l1_diff

    for t in range(w_bass, n - w_bass):
        b_left = sum(
            (pref[t][b] - pref[t - w_bass][b]) / w_bass for b in range(BASS_BAND_COUNT)
        ) / BASS_BAND_COUNT
        b_right = sum(
            (pref[t + w_bass][b] - pref[t][b]) / w_bass for b in range(BASS_BAND_COUNT)
        ) / BASS_BAND_COUNT
        bass[t] = abs(b_right - b_left)

    raw_perc = _compute_hpss_percussive_novelty(bands)

    # MFCC + Chroma novelty (beat-synchronized over 8/16-beat phrase when beat grid is strong).
    bpm = 0.0
    beat_synced = False
    mc_raw = [0.0] * n
    if feats is not None and len(feats.mfcc) == n:
        comb_vecs = feats.combined_vectors()
        bpm, beat_frames = estimate_beats(
            raw_perc,
            frame_step,
            bpm_min=cfg["bpm_min"],
            bpm_max=cfg["bpm_max"],
        )
        phrase_w = int(cfg["phrase_beats"])
        if len(beat_frames) >= phrase_w * 2 + 4:
            beat_vecs = _median_aggregate_by_beats(comb_vecs, beat_frames)
            beat_nov = _feature_novelty_curve(beat_vecs, phrase_w)
            if max(beat_nov, default=0.0) > 1e-5:
                beat_synced = True
                # Map beat-level phrase novelty back to frame timeline.
                for bi, val in enumerate(beat_nov):
                    f0 = beat_frames[bi]
                    f1 = beat_frames[bi + 1] if bi + 1 < len(beat_frames) else n
                    for fi in range(max(0, f0), min(n, f1)):
                        mc_raw[fi] = val
        if not beat_synced:
            mc_raw = _feature_novelty_curve(comb_vecs, w_spec)
    else:
        mc_raw = list(spectral)

    mc_smooth = _smooth_series(mc_raw, max(1, int(round(0.45 / frame_step))))
    spec_smooth = _smooth_series(spectral, max(1, int(round(0.45 / frame_step))))
    bass_smooth = _smooth_series(bass, max(1, int(round(0.45 / frame_step))))
    perc_smooth = _smooth_series(raw_perc, max(1, int(round(0.35 / frame_step))))

    z_mc = _robust_zscore(mc_smooth)
    z_spec = _robust_zscore(spec_smooth)
    z_bass = _robust_zscore(bass_smooth)
    z_perc = _robust_zscore(perc_smooth)

    sub_levels = [
        sum(row[:BASS_BAND_COUNT]) / max(1, BASS_BAND_COUNT) for row in log_b
    ]
    bd_mask = _breakdown_mask(
        sub_levels,
        half_win=max(1, int(round(5.0 / frame_step))),
        strength=float(cfg.get("dp_bd_strength", 1.0)),
    )

    combined = [
        (
            cfg["w_mfcc_chroma"] * _soft_cap(zmc, 3.5)
            + cfg["w_spectral"] * _soft_cap(zs, 3.5)
            + cfg["w_bass"] * _soft_cap(zb, 3.5)
            + cfg["w_perc"] * _soft_cap(zp, 4.0)
        )
        * bm
        for zmc, zs, zb, zp, bm in zip(z_mc, z_spec, z_bass, z_perc, bd_mask)
    ]
    return {
        "mfcc_chroma": z_mc,
        "spectral": z_spec,
        "bass": z_bass,
        "perc": z_perc,
        "perc_raw": raw_perc,
        "sub_levels": sub_levels,
        "breakdown_mask": bd_mask,
        "combined": combined,
        "bpm": bpm,
        "beat_synced": beat_synced,
        "beat_frames": beat_frames if beat_synced else [],
    }


def _soft_cap(z: float, cap: float = 3.5) -> float:
    """Keep small/moderate z-scores nearly linear while saturating huge spikes."""
    if z >= 0.0:
        return cap * math.tanh(z / cap)
    return 0.5 * cap * math.tanh(z / cap)


def _breakdown_mask(
    sub_levels: list[float],
    *,
    half_win: int = 5,
    strength: float = 1.0,
) -> list[float]:
    """Scale-invariant soft suppression for deep internal sub-bass breakdowns."""
    n = len(sub_levels)
    if n < 12 or strength <= 0.0:
        return [1.0] * n
    s_sorted = sorted(sub_levels)
    p75 = s_sorted[min(n - 1, int(0.75 * (n - 1)))]
    p25 = s_sorted[min(n - 1, int(0.25 * (n - 1)))]
    # Skip masking on steady/flat test tones or bassless clips.
    if p75 <= 0.5 or p25 < p75 * 0.15:
        return [1.0] * n
    # Also skip short snippets where a track truly stays without bass (no recovery).
    thresh = p75 * 0.28
    floor = max(0.15, 1.0 - 0.85 * min(1.0, strength))
    # Monotonic sliding minimum via shared deque helper in O(n).
    win_mins = _sliding_min_list(sub_levels, half_win)

    out: list[float] = []
    for v in win_mins:
        if v >= thresh:
            out.append(1.0)
        else:
            ratio = max(0.0, v / max(1e-6, thresh))
            out.append(floor + (1.0 - floor) * ratio)
    return out


def _top_peaks(
    values: list[float],
    lo_idx: int,
    hi_idx: int,
    min_sep_idx: int,
    max_peaks: int = 3,
) -> list[tuple[int, float]]:
    if hi_idx - lo_idx < 3:
        idx = max(lo_idx, min(hi_idx - 1, (lo_idx + hi_idx) // 2))
        return [(idx, values[idx])] if 0 <= idx < len(values) else []
    peaks: list[tuple[int, float]] = []
    for i in range(max(1, lo_idx), min(len(values) - 1, hi_idx)):
        v = values[i]
        if v >= values[i - 1] and v >= values[i + 1]:
            peaks.append((i, v))
    if not peaks:
        best_i = max(range(lo_idx, hi_idx), key=lambda i: values[i])
        return [(best_i, values[best_i])]
    peaks.sort(key=lambda item: item[1], reverse=True)
    chosen: list[tuple[int, float]] = []
    for idx, val in peaks:
        if all(abs(idx - c_idx) >= min_sep_idx for c_idx, _ in chosen):
            chosen.append((idx, val))
        if len(chosen) >= max_peaks:
            break
    return chosen


def _z_to_confidence(z_val: float) -> float:
    return round(max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-(z_val - 2.2) * 0.85)))), 3)


def _refine_transition_from_features(
    feats: FrameFeatures,
    read_start: float,
    w_start: float,
    w_end: float,
    *,
    profile: str = "auto",
    margin_sec: float = 0.0,
) -> TransitionResult:
    """Locate the exact transition peak inside pre-extracted ``feats``."""
    prof = normalize_profile(profile)
    cfg = PROFILES[prof]
    bands = feats.bands
    frame_step = feats.frame_step
    if len(bands) < 8:
        mid = (w_start + w_end) / 2.0
        return TransitionResult(
            time_sec=round(mid, 2),
            confidence=0.0,
            bass_swap_sec=round(mid, 2),
            harmonic_shift_sec=round(mid, 2),
            perc_peak_sec=round(mid, 2),
            window_start_sec=round(w_start, 2),
            window_end_sec=round(w_end, 2),
            profile=prof,
        )

    curves = compute_transition_curves(bands, frame_step, prof, feats=feats)
    comb = curves["combined"]
    mc_c = curves["mfcc_chroma"]
    bass_c = curves["bass"]
    perc_c = curves["perc"]
    perc_raw = curves["perc_raw"]
    beat_frames: list[int] = curves.get("beat_frames") or []

    inner_start = w_start + margin_sec
    inner_end = w_end - margin_sec
    if inner_end <= inner_start + 1.0:
        inner_start, inner_end = w_start, w_end

    lo_idx = max(1, int(round((inner_start - read_start) / frame_step)))
    hi_idx = min(len(comb) - 1, int(round((inner_end - read_start) / frame_step)))
    if hi_idx <= lo_idx:
        lo_idx, hi_idx = 1, len(comb) - 1

    min_sep = max(3, int(round(3.0 / frame_step)))
    top = _top_peaks(comb, lo_idx, hi_idx, min_sep_idx=min_sep, max_peaks=3)
    best_idx, best_val = top[0]

    # Snap to nearest beat inside window if beat-synced, else percussive transient.
    if beat_frames:
        snap_candidates = [bf for bf in beat_frames if lo_idx <= bf < hi_idx]
        if snap_candidates:
            nearest_bf = min(snap_candidates, key=lambda bf: abs(bf - best_idx))
            if abs(nearest_bf - best_idx) * frame_step <= 0.65:
                best_idx = nearest_bf
    else:
        snap_frames = max(1, int(round(cfg["snap_sec"] / frame_step)))
        s_lo = max(lo_idx, best_idx - snap_frames)
        s_hi = min(hi_idx, best_idx + snap_frames + 1)
        if s_hi > s_lo:
            snap_idx = max(range(s_lo, s_hi), key=lambda i: perc_raw[i])
            if perc_raw[snap_idx] > 1.15 * max(1e-6, perc_raw[best_idx]):
                best_idx = snap_idx

    best_sec = read_start + best_idx * frame_step
    bass_idx = max(range(lo_idx, hi_idx), key=lambda i: bass_c[i])
    harm_idx = max(range(lo_idx, hi_idx), key=lambda i: mc_c[i])
    perc_idx = max(range(lo_idx, hi_idx), key=lambda i: perc_c[i])

    candidates = [
        TransitionCandidate(
            time_sec=round(read_start + idx * frame_step, 2),
            score=round(val, 3),
        )
        for idx, val in top
    ]
    return TransitionResult(
        time_sec=round(best_sec, 2),
        confidence=_z_to_confidence(best_val),
        bass_swap_sec=round(read_start + bass_idx * frame_step, 2),
        harmonic_shift_sec=round(read_start + harm_idx * frame_step, 2),
        perc_peak_sec=round(read_start + perc_idx * frame_step, 2),
        window_start_sec=round(w_start, 2),
        window_end_sec=round(w_end, 2),
        profile=prof,
        bpm=float(curves.get("bpm") or 0.0),
        beat_synced=bool(curves.get("beat_synced")),
        candidates=candidates,
    )


def find_exact_transition(
    audio_path: Path,
    window_start_sec: float,
    window_end_sec: float,
    *,
    profile: str = "auto",
    margin_sec: float = 0.0,
    total_duration_sec: float | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> TransitionResult:
    """Locate the most likely track transition inside ``[window_start_sec, window_end_sec]``."""
    prof = normalize_profile(profile)
    cfg = PROFILES[prof]
    w_start = max(0.0, float(window_start_sec))
    w_end = float(window_end_sec)
    if total_duration_sec is not None:
        w_end = min(w_end, float(total_duration_sec))
    if w_end <= w_start + 1.0:
        mid = (w_start + w_end) / 2.0
        return TransitionResult(
            time_sec=round(mid, 2),
            confidence=0.0,
            bass_swap_sec=round(mid, 2),
            harmonic_shift_sec=round(mid, 2),
            perc_peak_sec=round(mid, 2),
            window_start_sec=round(w_start, 2),
            window_end_sec=round(w_end, 2),
            profile=prof,
        )

    pad = cfg["window_sec"] + 2.0
    read_start = max(0.0, w_start - pad)
    read_end = w_end + pad
    if total_duration_sec is not None:
        read_end = min(read_end, float(total_duration_sec))

    pcm = read_pcm_window(audio_path, read_start, read_end, ffmpeg_bin=ffmpeg_bin)
    feats = extract_frame_features(pcm)
    return _refine_transition_from_features(
        feats, read_start, w_start, w_end, profile=prof, margin_sec=margin_sec
    )


# ---------------------------------------------------------------------------
# Full-mix optimal contiguous k-segmentation (MFCC + Chroma + Bass)
# ---------------------------------------------------------------------------


def _compute_full_mix_features(
    audio_path: Path,
    duration_sec: float,
    *,
    chunk_sec: float = 300.0,
    ffmpeg_bin: str = "ffmpeg",
    log_fn: Callable[[str], None] | None = None,
) -> FrameFeatures:
    """Stream-decode a full mix in chunks into compact feature sequences."""
    all_bands: list[list[float]] = []
    all_mfcc: list[list[float]] = []
    all_chroma: list[list[float]] = []
    frame_step = ANALYSIS_HOP / float(ANALYSIS_SR)
    total_chunks = max(1, int(math.ceil(duration_sec / chunk_sec)))
    t = 0.0
    chunk_idx = 0
    while t < duration_sec:
        chunk_idx += 1
        end_t = min(duration_sec, t + chunk_sec)
        if log_fn:
            log_fn(f"Decoding & extracting features chunk {chunk_idx}/{total_chunks} ({t:.0f}s..{end_t:.0f}s)")
        pcm = read_pcm_window(audio_path, t, end_t, ffmpeg_bin=ffmpeg_bin)
        cf = extract_frame_features(pcm)
        frame_step = cf.frame_step
        all_bands.extend(cf.bands)
        all_mfcc.extend(cf.mfcc)
        all_chroma.extend(cf.chroma)
        t = end_t
    return FrameFeatures(all_bands, all_mfcc, all_chroma, frame_step)


def segment_mix_optimal_sse(
    vectors: list[list[float]],
    frame_step: float,
    num_segments: int,
    *,
    block_sec: float = 2.0,
    max_blocks: int = 260,
) -> list[float]:
    """Globally optimal contiguous ``k``-segment boundaries (Ward/SSE DP)."""
    k = int(num_segments)
    n = len(vectors)
    if k <= 1 or n < k * 2:
        return []
    dim = len(vectors[0])
    total_sec = n * frame_step
    eff_block_sec = max(block_sec, total_sec / max(k + 2, max_blocks))
    block_frames = max(1, int(round(eff_block_sec / frame_step)))
    blocks: list[list[float]] = []
    block_times: list[float] = []
    for start in range(0, n, block_frames):
        sl = vectors[start : start + block_frames]
        blocks.append([sum(r[d] for r in sl) / len(sl) for d in range(dim)])
        block_times.append(start * frame_step)
    m = len(blocks)
    if m < k + 1:
        return [total_sec * i / k for i in range(1, k)]

    avg_blocks = m / float(k)
    min_b = max(1, int(math.floor(avg_blocks * 0.35)))
    inf = 1e18

    if _HAS_NUMPY:
        b_arr = np.asarray(blocks, dtype=np.float64)
        ps = np.zeros((m + 1, dim), dtype=np.float64)
        ps[1:] = np.cumsum(b_arr, axis=0)
        ps2 = np.zeros(m + 1, dtype=np.float64)
        ps2[1:] = np.cumsum(np.sum(b_arr * b_arr, axis=1))

        # Vectorized segment SSE cost matrix: cost[p, j] for interval [p, j).
        idx_a = np.arange(m + 1)[:, None]
        idx_b = np.arange(m + 1)[None, :]
        cnt = idx_b - idx_a
        valid = cnt >= min_b
        safe_cnt = np.where(valid, cnt, 1)
        sum_sq = ps2[None, :] - ps2[:, None]
        diff_ps = ps[None, :, :] - ps[:, None, :]
        mean_sq = np.sum(diff_ps * diff_ps, axis=2) / safe_cnt
        cost_mat = np.where(valid, np.maximum(0.0, sum_sq - mean_sq), inf)

        dp = np.full((k + 1, m + 1), inf, dtype=np.float64)
        prev = np.full((k + 1, m + 1), -1, dtype=np.int32)
        dp[0, 0] = 0.0
        for s in range(1, k + 1):
            j_lo = s * min_b
            j_hi = m - (k - s) * min_b
            if j_hi < j_lo:
                break
            p_lo = (s - 1) * min_b
            p_hi = j_hi - min_b + 1
            cand = dp[s - 1, p_lo:p_hi, None] + cost_mat[p_lo:p_hi, j_lo : j_hi + 1]
            best_rel = np.argmin(cand, axis=0)
            best_vals = cand[best_rel, np.arange(j_hi - j_lo + 1)]
            dp[s, j_lo : j_hi + 1] = best_vals
            prev[s, j_lo : j_hi + 1] = p_lo + best_rel

        if prev[k, m] < 0:
            return [total_sec * i / k for i in range(1, k)]
        cuts: list[int] = []
        cur = m
        for s in range(k, 1, -1):
            p = int(prev[s, cur])
            cuts.append(p)
            cur = p
        cuts.reverse()
        return [block_times[idx] for idx in cuts]

    # Prefix sums for O(1) segment SSE cost (pure-Python fallback).
    ps_py = [[0.0] * dim for _ in range(m + 1)]
    ps2_py = [0.0] * (m + 1)
    for i, vec in enumerate(blocks):
        ps_py[i + 1] = [ps_py[i][d] + vec[d] for d in range(dim)]
        ps2_py[i + 1] = ps2_py[i] + sum(v * v for v in vec)

    def seg_cost(a: int, b: int) -> float:
        cnt = b - a
        if cnt <= 0:
            return 0.0
        sum_sq = ps2_py[b] - ps2_py[a]
        mean_sq = sum(((ps_py[b][d] - ps_py[a][d]) ** 2) / cnt for d in range(dim))
        return max(0.0, sum_sq - mean_sq)

    dp_py = [[inf] * (m + 1) for _ in range(k + 1)]
    prev_py = [[-1] * (m + 1) for _ in range(k + 1)]
    dp_py[0][0] = 0.0

    for s in range(1, k + 1):
        for j in range(s * min_b, m - (k - s) * min_b + 1):
            best_c = inf
            best_p = -1
            for p in range((s - 1) * min_b, j - min_b + 1):
                if dp_py[s - 1][p] >= inf / 2:
                    continue
                c = dp_py[s - 1][p] + seg_cost(p, j)
                if c < best_c:
                    best_c = c
                    best_p = p
            dp_py[s][j] = best_c
            prev_py[s][j] = best_p

    if prev_py[k][m] < 0:
        return [total_sec * i / k for i in range(1, k)]

    cuts_py: list[int] = []
    cur = m
    for s in range(k, 1, -1):
        p = prev_py[s][cur]
        cuts_py.append(p)
        cur = p
    cuts_py.reverse()
    return [block_times[idx] for idx in cuts_py]


def _pool_features_for_stage1(
    feats: FrameFeatures,
    *,
    block_sec: float = 1.0,
) -> tuple[FrameFeatures, list[float], list[float], float]:
    """Downsample features to ~1s blocks while preserving full-rate percussive flux."""
    n = len(feats.bands)
    step = max(1, int(round(block_sec / max(1e-6, feats.frame_step))))
    if step <= 1 or n < step * 4:
        raw_perc = _compute_hpss_percussive_novelty(feats.bands)
        raw_sub = [
            sum(math.log1p(v * 20.0) for v in row[:BASS_BAND_COUNT]) / max(1, BASS_BAND_COUNT)
            for row in feats.bands
        ]
        return feats, raw_perc, raw_sub, feats.frame_step

    raw_perc_full = _compute_hpss_percussive_novelty(feats.bands)
    nb = len(feats.bands[0]) if feats.bands else 0
    nm = len(feats.mfcc[0]) if feats.mfcc else 0
    nc = len(feats.chroma[0]) if feats.chroma else 0

    p_bands: list[list[float]] = []
    p_mfcc: list[list[float]] = []
    p_chroma: list[list[float]] = []
    p_perc: list[float] = []
    p_sub: list[float] = []
    for i in range(0, n, step):
        j = min(n, i + step)
        cnt = j - i
        if cnt <= 0:
            continue
        b_sl = feats.bands[i:j]
        avg_b = [sum(r[d] for r in b_sl) / cnt for d in range(nb)]
        p_bands.append(avg_b)
        if nm:
            m_sl = feats.mfcc[i:j]
            p_mfcc.append([sum(r[d] for r in m_sl) / cnt for d in range(nm)])
        if nc:
            c_sl = feats.chroma[i:j]
            p_chroma.append([sum(r[d] for r in c_sl) / cnt for d in range(nc)])
        pr_sl = raw_perc_full[i:j]
        # Blend mean + peak so short drum/hi-hat hits survive 1s pooling.
        p_perc.append(0.6 * (sum(pr_sl) / cnt) + 0.4 * max(pr_sl))
        p_sub.append(
            sum(math.log1p(v * 20.0) for v in avg_b[:BASS_BAND_COUNT]) / max(1, BASS_BAND_COUNT)
        )
    eff_step = feats.frame_step * step
    return FrameFeatures(p_bands, p_mfcc, p_chroma, eff_step), p_perc, p_sub, eff_step


def segment_mix_novelty_dp(
    score: list[float],
    frame_step: float,
    num_segments: int,
    *,
    prior_lam: float = 1.8,
    sigma_frac: float = 0.22,
    min_frac: float = 0.40,
    max_frac: float = 2.20,
    step_sec: float = 2.0,
) -> list[float]:
    """Select ``num_segments - 1`` boundaries maximizing novelty with a duration prior."""
    k = int(num_segments) - 1
    n = len(score)
    if k <= 0 or n < 4:
        return []
    total_sec = n * frame_step
    avg_dur = total_sec / float(num_segments)
    z_score = _robust_zscore(score)

    stride = max(1, int(round(max(frame_step, step_sec) / max(1e-6, frame_step))))
    ts = [i * frame_step for i in range(0, n, stride)]
    vals = [z_score[i] for i in range(0, n, stride)]
    m = len(ts)
    if m <= k + 1:
        return [avg_dur * i for i in range(1, num_segments)]

    sig = max(8.0, avg_dur * sigma_frac)
    min_d = max(frame_step, avg_dur * min_frac)
    max_d = max(min_d + frame_step * 2.0, avg_dur * max_frac)
    if min_d * num_segments >= total_sec:
        min_d = max(frame_step, avg_dur * 0.25)
    eff_step = ts[1] - ts[0] if m > 1 else frame_step
    neg = -1e18
    if _HAS_NUMPY:
        ts_arr = np.asarray(ts, dtype=np.float64)
        vals_arr = np.asarray(vals, dtype=np.float64)
        dp_arr = np.full((k, m), neg, dtype=np.float64)
        prev_arr = np.full((k, m), -1, dtype=np.int32)
        first_valid = (ts_arr >= min_d) & (ts_arr <= max_d)
        dp_arr[0, first_valid] = vals_arr[first_valid] - prior_lam * (
            ((ts_arr[first_valid] - avg_dur) / sig) ** 2
        )
        inv_eff = 1.0 / max(1e-6, eff_step)
        half_neg = neg / 2.0
        for b in range(1, k):
            prev_dp = dp_arr[b - 1]
            for i in range(m):
                t = float(ts_arr[i])
                hi_t = t - min_d
                if hi_t < 0.0:
                    continue
                lo_t = max(0.0, t - max_d)
                j_lo = max(0, int(math.floor(lo_t * inv_eff)))
                j_hi = min(i - 1, int(math.ceil(hi_t * inv_eff)))
                if j_hi < j_lo:
                    continue
                p_slice = prev_dp[j_lo : j_hi + 1]
                d_slice = t - ts_arr[j_lo : j_hi + 1]
                mask = (p_slice > half_neg) & (d_slice >= min_d) & (d_slice <= max_d)
                if not np.any(mask):
                    continue
                cands = np.where(
                    mask,
                    p_slice - prior_lam * (((d_slice - avg_dur) / sig) ** 2),
                    neg,
                )
                rel = int(np.argmax(cands))
                best_val = float(cands[rel])
                if best_val > half_neg:
                    dp_arr[b, i] = best_val + vals_arr[i]
                    prev_arr[b, i] = j_lo + rel

        rem_d = total_sec - ts_arr
        end_mask = (rem_d >= min_d) & (rem_d <= max_d) & (dp_arr[k - 1] > half_neg)
        if not np.any(end_mask):
            return [avg_dur * i for i in range(1, num_segments)]
        end_cands = np.where(
            end_mask,
            dp_arr[k - 1] - prior_lam * (((rem_d - avg_dur) / sig) ** 2),
            neg,
        )
        end_i = int(np.argmax(end_cands))
        cuts: list[float] = [0.0] * k
        cur = end_i
        for b in range(k - 1, -1, -1):
            cuts[b] = float(ts_arr[cur])
            cur = int(prev_arr[b, cur])
        return cuts

    dp = [[neg] * m for _ in range(k)]
    prev = [[-1] * m for _ in range(k)]
    for i, t in enumerate(ts):
        if min_d <= t <= max_d:
            pen = ((t - avg_dur) / sig) ** 2
            dp[0][i] = vals[i] - prior_lam * pen

    for b in range(1, k):
        for i, t in enumerate(ts):
            hi_t = t - min_d
            if hi_t < 0.0:
                continue
            lo_t = max(0.0, t - max_d)
            j_lo = max(0, int(math.floor(lo_t / max(1e-6, eff_step))))
            j_hi = min(i - 1, int(math.ceil(hi_t / max(1e-6, eff_step))))
            best = neg
            bp = -1
            for j in range(j_lo, j_hi + 1):
                if dp[b - 1][j] <= neg / 2.0:
                    continue
                d = t - ts[j]
                if d < min_d or d > max_d:
                    continue
                cand = dp[b - 1][j] - prior_lam * (((d - avg_dur) / sig) ** 2)
                if cand > best:
                    best = cand
                    bp = j
            if bp >= 0:
                dp[b][i] = best + vals[i]
                prev[b][i] = bp

    best = neg
    end_i = -1
    for i, t in enumerate(ts):
        d = total_sec - t
        if min_d <= d <= max_d and dp[k - 1][i] > neg / 2.0:
            cand = dp[k - 1][i] - prior_lam * (((d - avg_dur) / sig) ** 2)
            if cand > best:
                best = cand
                end_i = i
    if end_i < 0:
        return [avg_dur * i for i in range(1, num_segments)]

    cuts = [0.0] * k
    cur = end_i
    for b in range(k - 1, -1, -1):
        cuts[b] = ts[cur]
        cur = prev[b][cur]
    return cuts


ML_FEATURE_NAMES: tuple[str, ...] = (
    "perc_cap",
    "perc_s3_cap",
    "perc_s5_cap",
    "mfcc_cap",
    "chroma_cap",
    "spec_cap",
    "bass_cap",
    "bass_huge",
    "bd_mask",
    "perc_x_bd",
    "mfcc_x_bd",
    "chroma_x_bd",
    "sub_rel",
    "high_z",
)

_TRAINED_WEIGHTS_CACHE: dict[str, Any] = {"path": None, "mtime": -1.0, "data": None}


def resolve_trained_weights_path() -> Path | None:
    """Locate optional ``trained_weights.json`` without breaking standalone runs."""
    candidates: list[Path] = []
    env_p = (os.environ.get("MIX_SPLITTER_WEIGHTS_PATH") or "").strip()
    if env_p:
        candidates.append(Path(env_p))
    data_dir = (os.environ.get("MIX_SPLITTER_DATA_DIR") or "").strip()
    if data_dir:
        candidates.append(Path(data_dir) / "trained_weights.json")
    candidates.append(Path(__file__).resolve().with_name("trained_weights.json"))
    candidates.append(Path("/data/trained_weights.json"))
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    return None


def load_trained_weights(path: Path | None = None) -> dict[str, Any] | None:
    """Load and mtime-cache optional trained Logistic Regression weights."""
    target = path if path is not None else resolve_trained_weights_path()
    if target is None or not target.exists():
        return None
    try:
        mtime = target.stat().st_mtime
        if (
            path is None
            and _TRAINED_WEIGHTS_CACHE["path"] == str(target)
            and _TRAINED_WEIGHTS_CACHE["mtime"] == mtime
        ):
            return _TRAINED_WEIGHTS_CACHE["data"]
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("feature_names") != list(ML_FEATURE_NAMES):
            return None
        if path is None:
            _TRAINED_WEIGHTS_CACHE["path"] = str(target)
            _TRAINED_WEIGHTS_CACHE["mtime"] = mtime
            _TRAINED_WEIGHTS_CACHE["data"] = data
        return data
    except Exception:
        return None


def _sliding_min_list(values: list[float], half_win: int) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    dq: deque[int] = deque()
    out = [0.0] * n
    hi_ptr = 0
    for i in range(n):
        lo = max(0, i - half_win)
        hi = min(n - 1, i + half_win)
        while hi_ptr <= hi:
            v = values[hi_ptr]
            while dq and values[dq[-1]] >= v:
                dq.pop()
            dq.append(hi_ptr)
            hi_ptr += 1
        while dq and dq[0] < lo:
            dq.popleft()
        out[i] = values[dq[0]]
    return out


def extract_1s_feature_table(
    feats: FrameFeatures,
    profile_name: str = "auto",
) -> tuple[dict[str, list[float]], float]:
    """Compute ~1s separated features (distinct ``z_mfcc`` and ``z_chroma``)."""
    prof = normalize_profile(profile_name)
    cfg = PROFILES[prof]
    pooled, p_perc, p_sub, eff_step = _pool_features_for_stage1(feats, block_sec=1.0)
    n = len(pooled.bands)
    if n < 6:
        z = [0.0] * n
        return (
            {
                "t_sec": [round(i * eff_step, 2) for i in range(n)],
                "sub_bass": p_sub,
                "mid": z,
                "high": z,
                "z_mfcc": z,
                "z_chroma": z,
                "z_spec": z,
                "z_bass": z,
                "z_perc": z,
                "perc_s3": z,
                "perc_s5": z,
                "sub_min5": p_sub,
                "sub_avg5": p_sub,
                "bd_mask": [1.0] * n,
                "z_high": z,
            },
            eff_step,
        )

    log_b = [[math.log1p(v * 20.0) for v in row] for row in pooled.bands]
    num_bands = len(log_b[0])
    pref = [[0.0] * num_bands for _ in range(n + 1)]
    for t in range(n):
        rp = pref[t]
        rb = log_b[t]
        pref[t + 1] = [rp[b] + rb[b] for b in range(num_bands)]

    w_spec = max(2, min(n // 4, int(round(cfg["window_sec"] / eff_step))))
    w_bass = max(1, min(n // 4, int(round(cfg["bass_window_sec"] / eff_step))))

    spectral = [0.0] * n
    bass = [0.0] * n
    for t in range(w_spec, n - w_spec):
        left = [(pref[t][b] - pref[t - w_spec][b]) / w_spec for b in range(num_bands)]
        right = [(pref[t + w_spec][b] - pref[t][b]) / w_spec for b in range(num_bands)]
        dot = sum(l * r for l, r in zip(left, right))
        nl = math.sqrt(sum(l * l for l in left))
        nr = math.sqrt(sum(r * r for r in right))
        cos_dist = 1.0 - (dot / (nl * nr)) if (nl > 1e-6 and nr > 1e-6) else 0.0
        l1_diff = sum(abs(l - r) for l, r in zip(left, right)) / num_bands
        spectral[t] = cos_dist * 4.0 + l1_diff

    for t in range(w_bass, n - w_bass):
        bl = sum(
            (pref[t][b] - pref[t - w_bass][b]) / w_bass for b in range(BASS_BAND_COUNT)
        ) / BASS_BAND_COUNT
        br = sum(
            (pref[t + w_bass][b] - pref[t][b]) / w_bass for b in range(BASS_BAND_COUNT)
        ) / BASS_BAND_COUNT
        bass[t] = abs(br - bl)

    mid_raw = [
        sum(row[BASS_BAND_COUNT : max(BASS_BAND_COUNT + 1, num_bands // 2 + 2)])
        / max(1, max(BASS_BAND_COUNT + 1, num_bands // 2 + 2) - BASS_BAND_COUNT)
        for row in log_b
    ]
    hi_start = max(BASS_BAND_COUNT + 1, num_bands // 2 + 2)
    high_raw = [
        sum(row[hi_start:]) / max(1, num_bands - hi_start) for row in log_b
    ]

    if len(pooled.mfcc) == n:
        mfcc_vecs = [row[1:NUM_MFCC] for row in pooled.mfcc]
        mfcc_raw = _feature_novelty_curve(mfcc_vecs, w_spec)
    else:
        mfcc_raw = list(spectral)
    if len(pooled.chroma) == n:
        chroma_raw = _feature_novelty_curve(pooled.chroma, w_spec)
    else:
        chroma_raw = list(spectral)

    z_mfcc = _robust_zscore(_smooth_series(mfcc_raw, 1))
    z_chroma = _robust_zscore(_smooth_series(chroma_raw, 1))
    z_spec = _robust_zscore(_smooth_series(spectral, 1))
    z_bass = _robust_zscore(_smooth_series(bass, 1))
    z_perc = _robust_zscore(_smooth_series(p_perc, 1))
    perc_s3 = _smooth_series(z_perc, 3)
    perc_s5 = _smooth_series(z_perc, 5)
    z_high = _robust_zscore(_smooth_series(high_raw, 3))

    hw = max(1, int(round(5.0 / eff_step)))
    sub_min5 = _sliding_min_list(p_sub, hw)
    sub_avg5 = _smooth_series(p_sub, hw * 2 + 1)
    bd_mask = _breakdown_mask(
        p_sub,
        half_win=hw,
        strength=float(cfg.get("dp_bd_strength", 1.0)),
    )

    return (
        {
            "t_sec": [round(i * eff_step, 2) for i in range(n)],
            "sub_bass": p_sub,
            "mid": mid_raw,
            "high": high_raw,
            "z_mfcc": z_mfcc,
            "z_chroma": z_chroma,
            "z_spec": z_spec,
            "z_bass": z_bass,
            "z_perc": z_perc,
            "perc_s3": perc_s3,
            "perc_s5": perc_s5,
            "sub_min5": sub_min5,
            "sub_avg5": sub_avg5,
            "bd_mask": bd_mask,
            "z_high": z_high,
        },
        eff_step,
    )


def build_ml_feature_vectors(table: dict[str, list[float]]) -> list[list[float]]:
    """Build aligned nonlinear feature matrix matching ``ML_FEATURE_NAMES``."""
    sub = table["sub_bass"]
    n = len(sub)
    if n == 0:
        return []
    s_sorted = sorted(sub)
    sub_p75 = s_sorted[min(n - 1, int(0.75 * (n - 1)))]
    denom = max(1e-3, sub_p75)

    z_perc = table["z_perc"]
    perc_s3 = table.get("perc_s3") or _smooth_series(z_perc, 3)
    perc_s5 = table.get("perc_s5") or _smooth_series(z_perc, 5)
    z_mfcc = table["z_mfcc"]
    z_chroma = table["z_chroma"]
    z_spec = table["z_spec"]
    z_bass = table["z_bass"]
    bd_mask = table.get("bd_mask") or [1.0] * n
    sub_min5 = table.get("sub_min5") or sub
    z_high = table.get("z_high") or _robust_zscore(_smooth_series(table["high"], 3))

    out: list[list[float]] = []
    for i in range(n):
        pc = _soft_cap(z_perc[i], 3.5)
        p3 = _soft_cap(perc_s3[i], 3.5)
        p5 = _soft_cap(perc_s5[i], 3.5)
        mc = _soft_cap(z_mfcc[i], 3.5)
        ch = _soft_cap(z_chroma[i], 3.5)
        sp = _soft_cap(z_spec[i], 3.5)
        ba = _soft_cap(z_bass[i], 3.5)
        bh = max(0.0, min(1.0, (z_bass[i] - 8.0) / 10.0))
        bm = bd_mask[i]
        sr = max(0.0, min(1.5, sub_min5[i] / denom))
        hz = max(-2.5, min(3.5, z_high[i]))
        out.append([pc, p3, p5, mc, ch, sp, ba, bh, bm, p3 * bm, mc * bm, ch * bm, sr, hz])
    return out


def compute_stage1_novelty_score(
    feats: FrameFeatures,
    profile_name: str = "auto",
    *,
    weights_override: dict[str, Any] | None = None,
) -> tuple[list[float], float]:
    """Compute ~1s novelty curve for Stage-1 DP (uses trained weights when present)."""
    prof = normalize_profile(profile_name)
    cfg = PROFILES[prof]
    table, eff_step = extract_1s_feature_table(feats, prof)
    n = len(table["sub_bass"])
    if n < 6:
        return [0.0] * n, eff_step

    tw = weights_override if weights_override is not None else load_trained_weights()
    if tw is not None:
        models = tw.get("models") or {}
        model = models.get(prof) or models.get("global")
        if isinstance(model, dict):
            w = model.get("weights")
            b = float(model.get("bias") or 0.0)
            if isinstance(w, list) and len(w) == len(ML_FEATURE_NAMES):
                x_mat = build_ml_feature_vectors(table)
                # Return calibrated log-odds directly for DP maximization.
                score = [
                    b + sum(float(wk) * xv for wk, xv in zip(w, row))
                    for row in x_mat
                ]
                return score, eff_step

    z_mfcc = table["z_mfcc"]
    z_chroma = table["z_chroma"]
    z_spec = table["z_spec"]
    z_bass = table["z_bass"]
    perc_s3 = table["perc_s3"]
    bd_mask = table["bd_mask"]
    w_mc = float(cfg.get("dp_w_mfcc_chroma", cfg["w_mfcc_chroma"]))
    w_sp = float(cfg.get("dp_w_spectral", cfg["w_spectral"]))
    w_ba = float(cfg.get("dp_w_bass", cfg["w_bass"]))
    w_pe = float(cfg.get("dp_w_perc", cfg["w_perc"]))
    score = [
        (
            w_mc * 0.55 * _soft_cap(zmf, 3.0)
            + w_mc * 0.45 * _soft_cap(zch, 3.0)
            + w_sp * _soft_cap(zs, 3.0)
            + w_ba * _soft_cap(zb, 3.5)
            + w_pe * _soft_cap(zp, 3.5)
        )
        * bm
        for zmf, zch, zs, zb, zp, bm in zip(z_mfcc, z_chroma, z_spec, z_bass, perc_s3, bd_mask)
    ]
    return score, eff_step


def _find_n_transitions_with_features(
    audio_path: Path,
    duration_sec: float,
    num_tracks: int,
    *,
    profile: str = "auto",
    ffmpeg_bin: str = "ffmpeg",
    log_fn: Callable[[str], None] | None = None,
) -> tuple[list[TransitionResult], FrameFeatures | None]:
    """Find ``num_tracks - 1`` optimal boundaries and return extracted features for reuse."""
    k = num_tracks - 1
    if k <= 0:
        return [], None
    prof = normalize_profile(profile)
    cfg = PROFILES[prof]
    feats = _compute_full_mix_features(
        audio_path, duration_sec, ffmpeg_bin=ffmpeg_bin, log_fn=log_fn
    )
    if len(feats.bands) < max(12, num_tracks * 4):
        step = duration_sec / num_tracks
        return (
            [
                TransitionResult(
                    time_sec=round(step * i, 2),
                    confidence=0.0,
                    bass_swap_sec=round(step * i, 2),
                    harmonic_shift_sec=round(step * i, 2),
                    perc_peak_sec=round(step * i, 2),
                    window_start_sec=round(max(0.0, step * i - 5.0), 2),
                    window_end_sec=round(min(duration_sec, step * i + 5.0), 2),
                    profile=prof,
                )
                for i in range(1, num_tracks)
            ],
            feats,
        )

    avg_dur = duration_sec / float(num_tracks)
    tw = load_trained_weights()
    prior_lam = float(cfg.get("dp_prior_lam", 1.8))
    if tw is not None:
        models = tw.get("models") or {}
        m = models.get(prof) or models.get("global")
        if isinstance(m, dict) and isinstance(m.get("prior_lam"), (int, float)):
            prior_lam = float(m["prior_lam"])
    if log_fn:
        src = "trained" if tw is not None else "heuristic"
        log_fn(
            f"Computing Stage-1 novelty curve ({len(feats.bands)} frames, profile={prof}, model={src}, numpy={_HAS_NUMPY})"
        )
    stage1_score, eff_step = compute_stage1_novelty_score(feats, prof, weights_override=tw)
    step_sec = 2.0 if duration_sec >= 300.0 else max(0.5, min(1.0, avg_dur / 16.0))
    if log_fn:
        log_fn(
            f"Running novelty DP for {num_tracks} tracks (step~{step_sec:.1f}s, lam={prior_lam:.1f})"
        )
    rough_cuts = segment_mix_novelty_dp(
        stage1_score,
        eff_step,
        num_tracks,
        prior_lam=prior_lam,
        step_sec=step_sec,
    )
    # Keep Stage-2 local refinement tight so it does not wander into distant breakdowns.
    refine_pad = max(3.5, min(15.0, avg_dur * 0.22))
    min_gap_sec = max(6.0, min(45.0, avg_dur * 0.30))
    pad = cfg["window_sec"] + 2.0

    results: list[TransitionResult] = []
    for idx, rt in enumerate(rough_cuts, start=1):
        w0 = max(0.0, rt - refine_pad)
        w1 = min(duration_sec, rt + refine_pad)
        if results:
            w0 = max(w0, results[-1].time_sec + min_gap_sec)
        if w1 <= w0 + 1.0:
            w1 = min(duration_sec, w0 + 2.0)
        read_start = max(0.0, w0 - pad)
        read_end = min(duration_sec, w1 + pad)
        if log_fn:
            log_fn(f"Refining transition {idx}/{len(rough_cuts)} [{w0:.1f}s..{w1:.1f}s] in-memory")
        s_i = int(math.floor(read_start / feats.frame_step))
        e_i = int(math.ceil(read_end / feats.frame_step))
        sub_feats = feats.slice_frames(s_i, e_i)
        actual_read_start = max(0, s_i) * feats.frame_step
        results.append(
            _refine_transition_from_features(
                sub_feats,
                actual_read_start,
                w0,
                w1,
                profile=prof,
            )
        )
    return results, feats


def find_n_transitions(
    audio_path: Path,
    duration_sec: float,
    num_tracks: int,
    *,
    profile: str = "auto",
    ffmpeg_bin: str = "ffmpeg",
    log_fn: Callable[[str], None] | None = None,
) -> list[TransitionResult]:
    """Find ``num_tracks - 1`` optimal boundaries in a single decode pass."""
    results, _ = _find_n_transitions_with_features(
        audio_path,
        duration_sec,
        num_tracks,
        profile=profile,
        ffmpeg_bin=ffmpeg_bin,
        log_fn=log_fn,
    )
    return results


# ---------------------------------------------------------------------------
# Smart Shazam anchoring (segment centers, 12s clips, retry/backoff, proxy)
# ---------------------------------------------------------------------------


def _tokens(text: str) -> set[str]:
    low = _NORM_TOKEN_RE.sub(" ", (text or "").lower())
    return {t for t in low.split() if len(t) > 1 and t not in {"the", "and", "feat", "ft", "mix"}}


def match_anchor_to_track_index(anchor: AnchorHit, entries: list[TracklistEntry]) -> int | None:
    """Return best-matching tracklist index (0-based) for a Shazam hit, else ``None``."""
    a_tok = _tokens(f"{anchor.artist} {anchor.title}")
    if not a_tok:
        return None
    best_idx: int | None = None
    best_score = 0.0
    for idx, entry in enumerate(entries):
        e_tok = _tokens(f"{entry.artist} {entry.title}")
        if not e_tok:
            continue
        inter = len(a_tok & e_tok)
        score = inter / max(1, min(len(a_tok), len(e_tok)))
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx if best_score >= 0.45 else None


def align_anchors_to_tracklist(
    anchors: list[AnchorHit],
    entries: list[TracklistEntry],
) -> dict[int, tuple[float, float]]:
    """Map track index -> ``(first_seen_sec, last_seen_sec)`` preserving monotonic order."""
    raw_pairs: list[tuple[float, int]] = []
    for hit in sorted(anchors, key=lambda h: h.time_sec):
        idx = match_anchor_to_track_index(hit, entries)
        if idx is not None:
            raw_pairs.append((hit.time_sec, idx))
    if not raw_pairs:
        return {}

    n = len(raw_pairs)
    dp = [1] * n
    prev = [-1] * n
    for i in range(n):
        for j in range(i):
            if raw_pairs[j][1] <= raw_pairs[i][1] and dp[j] + 1 > dp[i]:
                dp[i] = dp[j] + 1
                prev[i] = j
    end_i = max(range(n), key=lambda i: dp[i])
    kept: list[tuple[float, int]] = []
    while end_i >= 0:
        kept.append(raw_pairs[end_i])
        end_i = prev[end_i]
    kept.reverse()

    spans: dict[int, tuple[float, float]] = {}
    for ts, idx in kept:
        if idx not in spans:
            spans[idx] = (ts, ts)
        else:
            spans[idx] = (min(spans[idx][0], ts), max(spans[idx][1], ts))
    return spans


def build_smart_sample_points(
    segment_bounds: list[tuple[float, float]],
    duration_sec: float,
    *,
    clip_sec: float = 12.0,
) -> list[float]:
    """Choose 1-2 interior sample timestamps per segment (avoiding blended edges)."""
    pts: list[float] = []
    for s0, s1 in segment_bounds:
        seg_len = s1 - s0
        if seg_len < clip_sec + 4.0:
            mid = max(0.0, min(duration_sec - clip_sec, (s0 + s1 - clip_sec) / 2.0))
            pts.append(round(mid, 2))
        elif seg_len < 150.0:
            mid = (s0 + s1 - clip_sec) / 2.0
            pts.append(round(max(s0 + 2.0, min(duration_sec - clip_sec, mid)), 2))
        else:
            # Sample at ~33% and ~67% of long segments so misses during a drop still catch.
            pts.append(round(max(0.0, min(duration_sec - clip_sec, s0 + seg_len * 0.33 - clip_sec / 2)), 2))
            pts.append(round(max(0.0, min(duration_sec - clip_sec, s0 + seg_len * 0.67 - clip_sec / 2)), 2))
    # Deduplicate points closer than clip_sec.
    dedup: list[float] = []
    for p in sorted(pts):
        if not dedup or p - dedup[-1] >= clip_sec:
            dedup.append(p)
    return dedup


async def _close_shazam_client(shazam: Any) -> None:
    """Close shazamio's underlying aiohttp session if present to prevent leaks."""
    for attr in ("http_client", "_client", "session"):
        client = getattr(shazam, attr, None)
        if client is None:
            continue
        for method in ("close", "aclose"):
            fn = getattr(client, method, None)
            if callable(fn):
                try:
                    res = fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
        inner = getattr(client, "client", None)
        if inner is not None and hasattr(inner, "close"):
            try:
                res = inner.close()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass


async def _recognize_with_backoff(
    shazam: Any,
    clip_path: Path,
    *,
    max_retries: int = 2,
    base_delay_sec: float = 1.5,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            return await asyncio.wait_for(shazam.recognize(str(clip_path)), timeout=timeout_sec)
        except Exception as exc:
            last_exc = exc
            msg = f"{type(exc).__name__}: {exc}".lower()
            is_rate = ("429" in msg) or ("rate" in msg) or ("badparse" in msg)
            if attempt + 1 < max_retries:
                wait_s = base_delay_sec * (2 ** attempt) if is_rate else base_delay_sec
                await asyncio.sleep(wait_s)
    if last_exc:
        return {}
    return {}


async def _recognize_clip_once(
    shazam: Any,
    audio_path: Path,
    clip_path: Path,
    start_sec: float,
    duration_sec: float,
    *,
    clip_sec: float = 12.0,
    delay_sec: float = 1.5,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[AnchorHit | None, bool]:
    """Extract one short clip and recognize it via a shared ``Shazam`` client."""
    if start_sec + 4.0 >= duration_sec:
        return None, False
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-v", "error", "-y",
            "-ss", f"{start_sec:.2f}",
            "-t", f"{clip_sec:.2f}",
            "-i", str(audio_path),
            "-acodec", "libmp3lame",
            "-ar", "22050",
            "-ac", "1",
            "-b:a", "96k",
            str(clip_path),
        ],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0 or not clip_path.exists():
        return None, False
    res = await _recognize_with_backoff(shazam, clip_path, base_delay_sec=delay_sec)
    await asyncio.sleep(max(0.8, delay_sec))
    tr = (res or {}).get("track") or {}
    artist = str(tr.get("subtitle") or "").strip()
    title = str(tr.get("title") or "").strip()
    if artist and title:
        return (
            AnchorHit(
                time_sec=round(start_sec + clip_sec / 2.0, 2),
                artist=artist,
                title=title,
                raw=f"{artist} - {title}",
            ),
            True,
        )
    return None, True


def _make_shazam_client(proxy: str = "") -> Any:
    try:
        from shazamio import Shazam  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "shazamio is not installed in this environment; run without use_shazam or use Docker image"
        ) from exc
    kwargs: dict[str, Any] = {}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return Shazam(**kwargs)
    except TypeError:
        return Shazam()


def _make_shazam_clip_path(work_dir: Path) -> Path:
    """Create a unique temp mp3 path per Shazam run to avoid cross-request races."""
    work_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".shazam_clip_", suffix=".mp3", dir=str(work_dir))
    os.close(fd)
    return Path(name)


async def _scan_shazam_anchors_async(
    shazam: Any,
    audio_path: Path,
    clip_path: Path,
    sample_times: list[float],
    duration_sec: float,
    *,
    clip_sec: float,
    delay_sec: float,
    ffmpeg_bin: str,
    log_fn: Callable[[str], None] | None,
) -> tuple[list[AnchorHit], int]:
    hits: list[AnchorHit] = []
    queries = 0
    total = len(sample_times)
    for idx, t in enumerate(sample_times, start=1):
        hit, did_query = await _recognize_clip_once(
            shazam,
            audio_path,
            clip_path,
            t,
            duration_sec,
            clip_sec=clip_sec,
            delay_sec=delay_sec,
            ffmpeg_bin=ffmpeg_bin,
        )
        if did_query:
            queries += 1
        if hit is not None:
            if log_fn:
                log_fn(f"Shazam {idx}/{total} t={t:.0f}s -> {hit.artist} - {hit.title}")
            hits.append(hit)
        elif did_query and log_fn:
            log_fn(f"Shazam {idx}/{total} t={t:.0f}s -> no match")
    return hits, queries


async def _identify_with_shazam_async(
    audio_path: Path,
    sample_times: list[float],
    duration_sec: float,
    *,
    clip_sec: float = 12.0,
    delay_sec: float = 1.5,
    proxy: str = "",
    ffmpeg_bin: str = "ffmpeg",
    tmp_dir: Path | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[list[AnchorHit], int]:
    """Optional smart Shazam anchor scan via ``shazamio`` (single session, anti-429)."""
    shazam = _make_shazam_client(proxy)
    clip_path = _make_shazam_clip_path(tmp_dir or Path("/tmp"))
    try:
        return await _scan_shazam_anchors_async(
            shazam,
            audio_path,
            clip_path,
            sample_times,
            duration_sec,
            clip_sec=clip_sec,
            delay_sec=delay_sec,
            ffmpeg_bin=ffmpeg_bin,
            log_fn=log_fn,
        )
    finally:
        clip_path.unlink(missing_ok=True)
        await _close_shazam_client(shazam)


async def _run_shazam_scan_and_bsearch_async(
    audio_path: Path,
    entries: list[TracklistEntry],
    sample_times: list[float],
    duration_sec: float,
    *,
    clip_sec: float = 12.0,
    delay_sec: float = 1.5,
    proxy: str = "",
    max_refine_queries: int = 24,
    ffmpeg_bin: str = "ffmpeg",
    tmp_dir: Path | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[dict[int, tuple[float, float]], int, int]:
    """Run Stage 2a center scan + Stage 2b binary search in ONE reused Shazam session."""
    shazam = _make_shazam_client(proxy)
    clip_path = _make_shazam_clip_path(tmp_dir or Path("/tmp"))
    try:
        hits, queries = await _scan_shazam_anchors_async(
            shazam,
            audio_path,
            clip_path,
            sample_times,
            duration_sec,
            clip_sec=clip_sec,
            delay_sec=delay_sec,
            ffmpeg_bin=ffmpeg_bin,
            log_fn=log_fn,
        )
        spans = align_anchors_to_tracklist(hits, entries) if hits else {}
        extra_hits = 0
        if len(spans) >= 2 and max_refine_queries > 0:
            if log_fn:
                log_fn(f"Shazam binary-search refinement (budget={max_refine_queries} clips)")
            b_queries = 0
            for i in range(1, len(entries)):
                if b_queries >= max_refine_queries:
                    break
                left_idxs = [j for j in range(i) if j in spans]
                right_idxs = [j for j in range(i, len(entries)) if j in spans]
                if not left_idxs or not right_idxs:
                    continue
                lo = spans[max(left_idxs)][1]
                hi = spans[min(right_idxs)][0]
                if hi - lo <= 45.0:
                    continue
                iters = 0
                while hi - lo > 45.0 and iters < 3 and b_queries < max_refine_queries:
                    iters += 1
                    mid = (lo + hi) / 2.0
                    probe_start = max(0.0, min(max(0.0, duration_sec - clip_sec), mid - clip_sec / 2.0))
                    hit, did_q = await _recognize_clip_once(
                        shazam,
                        audio_path,
                        clip_path,
                        probe_start,
                        duration_sec,
                        clip_sec=clip_sec,
                        delay_sec=delay_sec,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    if did_q:
                        b_queries += 1
                        queries += 1
                    if hit is None:
                        # Mirror refine_transition_windows_shazam blend-zone fallback for wide gaps.
                        if hi - lo > 120.0 and iters == 1 and b_queries < max_refine_queries:
                            alt = max(
                                0.0,
                                min(
                                    max(0.0, duration_sec - clip_sec),
                                    lo + (hi - lo) * 0.35 - clip_sec / 2.0,
                                ),
                            )
                            hit, did_q_alt = await _recognize_clip_once(
                                shazam,
                                audio_path,
                                clip_path,
                                alt,
                                duration_sec,
                                clip_sec=clip_sec,
                                delay_sec=delay_sec,
                                ffmpeg_bin=ffmpeg_bin,
                            )
                            if did_q_alt:
                                b_queries += 1
                                queries += 1
                            if hit is None:
                                if log_fn:
                                    log_fn(f"Shazam bsearch T{i:02d} [{lo:.0f}..{hi:.0f}s] -> blend/no-match, stop")
                                break
                        else:
                            if log_fn:
                                log_fn(f"Shazam bsearch T{i:02d} [{lo:.0f}..{hi:.0f}s] -> blend/no-match, stop")
                            break
                    matched_idx = match_anchor_to_track_index(hit, entries)
                    if matched_idx is None:
                        if log_fn:
                            log_fn(f"Shazam bsearch T{i:02d} t={probe_start:.0f}s -> unmatched ({hit.artist} - {hit.title})")
                        break
                    extra_hits += 1
                    ts = hit.time_sec
                    if matched_idx < i:
                        lo = max(lo, ts)
                    else:
                        hi = min(hi, ts)
                    old = spans.get(matched_idx)
                    spans[matched_idx] = (min(old[0], ts), max(old[1], ts)) if old else (ts, ts)
                    if log_fn:
                        log_fn(f"Shazam bsearch T{i:02d} t={ts:.0f}s -> track {matched_idx + 1} (lo={lo:.0f}s, hi={hi:.0f}s)")
                    if hi <= lo + 2.0:
                        break
        return spans, queries, len(hits) + extra_hits
    finally:
        clip_path.unlink(missing_ok=True)
        await _close_shazam_client(shazam)


def identify_anchors_shazam(
    audio_path: Path,
    duration_sec: float,
    *,
    sample_times: list[float] | None = None,
    step_sec: float = 60.0,
    delay_sec: float = 2.0,
    proxy: str = "",
    ffmpeg_bin: str = "ffmpeg",
    tmp_dir: Path | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[list[AnchorHit], int]:
    if sample_times is None:
        times: list[float] = []
        t = 15.0
        while t + 12.0 < duration_sec:
            times.append(round(t, 2))
            t += max(20.0, step_sec)
    else:
        times = sample_times
    proxy_val = proxy or (os.environ.get("SHAZAM_PROXY") or "").strip()
    return asyncio.run(
        _identify_with_shazam_async(
            audio_path,
            times,
            duration_sec,
            delay_sec=delay_sec,
            proxy=proxy_val,
            ffmpeg_bin=ffmpeg_bin,
            tmp_dir=tmp_dir,
            log_fn=log_fn,
        )
    )


def build_center_sample_points(
    segment_bounds: list[tuple[float, float]],
    duration_sec: float,
    *,
    clip_sec: float = 12.0,
) -> list[float]:
    """Pick 1 interior center clip per segment (conserves Shazam budget for binary search)."""
    pts: list[float] = []
    for s0, s1 in segment_bounds:
        mid = (s0 + s1 - clip_sec) / 2.0
        clamped = max(0.0, min(max(0.0, duration_sec - clip_sec), mid))
        pts.append(round(clamped, 2))
    dedup: list[float] = []
    for p in sorted(pts):
        if not dedup or p - dedup[-1] >= clip_sec:
            dedup.append(p)
    return dedup


def refine_transition_windows_shazam(
    entries: list[TracklistEntry],
    initial_spans: dict[int, tuple[float, float]],
    duration_sec: float,
    recognize_at_fn: Callable[[float], AnchorHit | None],
    *,
    target_gap_sec: float = 45.0,
    max_iters_per_gap: int = 3,
    max_queries: int = 24,
    clip_sec: float = 12.0,
    log_fn: Callable[[str], None] | None = None,
) -> tuple[dict[int, tuple[float, float]], int, int]:
    """Binary-search wide anchor gaps to narrow real transitions before audio refinement."""
    spans: dict[int, tuple[float, float]] = dict(initial_spans)
    queries = 0
    extra_hits = 0

    for i in range(1, len(entries)):
        if queries >= max_queries:
            break
        left_idxs = [j for j in range(i) if j in spans]
        right_idxs = [j for j in range(i, len(entries)) if j in spans]
        if not left_idxs or not right_idxs:
            continue
        lo = spans[max(left_idxs)][1]
        hi = spans[min(right_idxs)][0]
        if hi - lo <= target_gap_sec:
            continue

        iters = 0
        while hi - lo > target_gap_sec and iters < max_iters_per_gap and queries < max_queries:
            iters += 1
            mid = (lo + hi) / 2.0
            probe_start = max(0.0, min(max(0.0, duration_sec - clip_sec), mid - clip_sec / 2.0))
            queries += 1
            hit = recognize_at_fn(probe_start)
            if hit is None:
                # No match often means we landed right in the blended transition zone.
                if hi - lo > 120.0 and iters == 1:
                    alt = max(0.0, min(max(0.0, duration_sec - clip_sec), lo + (hi - lo) * 0.35 - clip_sec / 2.0))
                    if queries < max_queries:
                        queries += 1
                        hit = recognize_at_fn(alt)
                        if hit is None:
                            if log_fn:
                                log_fn(f"Shazam bsearch T{i:02d} [{lo:.0f}..{hi:.0f}s] -> blend/no-match, stop")
                            break
                else:
                    if log_fn:
                        log_fn(f"Shazam bsearch T{i:02d} [{lo:.0f}..{hi:.0f}s] -> blend/no-match, stop")
                    break

            matched_idx = match_anchor_to_track_index(hit, entries)
            if matched_idx is None:
                if log_fn:
                    log_fn(f"Shazam bsearch T{i:02d} t={probe_start:.0f}s -> unmatched ({hit.artist} - {hit.title})")
                break

            extra_hits += 1
            ts = hit.time_sec
            if matched_idx < i:
                lo = max(lo, ts)
                old = spans.get(matched_idx)
                spans[matched_idx] = (min(old[0], ts), max(old[1], ts)) if old else (ts, ts)
                if log_fn:
                    log_fn(f"Shazam bsearch T{i:02d} t={ts:.0f}s -> track {matched_idx + 1} (lo={lo:.0f}s, hi={hi:.0f}s)")
            else:
                hi = min(hi, ts)
                old = spans.get(matched_idx)
                spans[matched_idx] = (min(old[0], ts), max(old[1], ts)) if old else (ts, ts)
                if log_fn:
                    log_fn(f"Shazam bsearch T{i:02d} t={ts:.0f}s -> track {matched_idx + 1} (lo={lo:.0f}s, hi={hi:.0f}s)")
            if hi <= lo + 2.0:
                break

    return spans, queries, extra_hits


# ---------------------------------------------------------------------------
# Export helpers (TXT, CUE, ID3-tagged MP3 cutting)
# ---------------------------------------------------------------------------


def format_tracklist_txt(tracks: list[SplitSegment]) -> str:
    lines = []
    use_hours = tracks[-1].end_sec >= 3600 if tracks else False
    for seg in tracks:
        ts = format_timestamp(seg.start_sec, include_hours=use_hours)
        lines.append(f"{ts} {seg.artist} - {seg.title}")
    return "\n".join(lines) + ("\n" if lines else "")


def format_cue_sheet(
    tracks: list[SplitSegment],
    *,
    audio_filename: str,
    mix_title: str = "DJ Mix",
    performer: str = "Various Artists",
) -> str:
    safe_audio = audio_filename.replace('"', "'")
    safe_title = mix_title.replace('"', "'")
    safe_perf = performer.replace('"', "'")
    file_type = "WAVE" if audio_filename.lower().endswith(".wav") else "MP3"
    lines = [
        f'PERFORMER "{safe_perf}"',
        f'TITLE "{safe_title}"',
        f'FILE "{safe_audio}" {file_type}',
    ]
    for seg in tracks:
        tr_title = seg.title.replace('"', "'")
        tr_perf = seg.artist.replace('"', "'")
        lines.extend(
            [
                f"  TRACK {seg.index:02d} AUDIO",
                f'    TITLE "{tr_title}"',
                f'    PERFORMER "{tr_perf}"',
                f"    INDEX 01 {format_cue_time(seg.start_sec)}",
            ]
        )
    return "\n".join(lines) + "\n"


def _write_cut_id3_tags(mp3_path: Path, seg: SplitSegment, album: str, total: int) -> None:
    try:
        from mutagen.id3 import ID3, ID3NoHeaderError, TALB, TIT2, TPE1, TRCK  # type: ignore
    except Exception:
        return
    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()
    tags.add(TIT2(encoding=3, text=seg.title))
    tags.add(TPE1(encoding=3, text=seg.artist))
    tags.add(TALB(encoding=3, text=album))
    tags.add(TRCK(encoding=3, text=f"{seg.index}/{total}"))
    tags.save(str(mp3_path), v2_version=3)


def cut_tracks(
    audio_path: Path,
    tracks: list[SplitSegment],
    out_dir: Path,
    *,
    mix_title: str = "DJ Mix",
    stream_copy: bool = True,
    ffmpeg_bin: str = "ffmpeg",
) -> list[SplitSegment]:
    """Slice ``audio_path`` into numbered MP3 files inside ``out_dir``."""
    out_resolved = out_dir.resolve()
    out_resolved.mkdir(parents=True, exist_ok=True)
    updated: list[SplitSegment] = []
    total = len(tracks)
    src_ext = audio_path.suffix.lower()
    copy_m4a = bool(stream_copy and src_ext == ".m4a")
    copy_mp3 = bool(stream_copy and src_ext == ".mp3")
    out_ext = ".m4a" if copy_m4a else ".mp3"
    for seg in tracks:
        base = sanitize_filename(f"{seg.artist} - {seg.title}", fallback=f"Track {seg.index}")
        dest = (out_resolved / f"{seg.index:02d} - {base}{out_ext}").resolve()
        if not dest.is_relative_to(out_resolved):
            raise ValueError(f"Refusing to write outside output dir: {dest}")
        dur = max(0.5, seg.end_sec - seg.start_sec)
        cmd = [
            ffmpeg_bin,
            "-v", "error", "-y",
            "-ss", f"{seg.start_sec:.3f}",
            "-t", f"{dur:.3f}",
            "-i", str(audio_path),
        ]
        if copy_mp3:
            cmd.extend(["-vn", "-c", "copy", str(dest)])
        elif copy_m4a:
            cmd.extend(
                [
                    "-vn",
                    "-c", "copy",
                    "-movflags", "+faststart",
                    "-metadata", f"title={seg.title}",
                    "-metadata", f"artist={seg.artist}",
                    "-metadata", f"album={mix_title}",
                    "-metadata", f"track={seg.index}/{total}",
                    str(dest),
                ]
            )
        else:
            cmd.extend(["-vn", "-acodec", "libmp3lame", "-b:a", "320k", str(dest)])
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=180)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"ffmpeg cut failed for track {seg.index}: {err}")
        if out_ext == ".mp3":
            _write_cut_id3_tags(dest, seg, mix_title, total)
        updated.append(
            SplitSegment(
                index=seg.index,
                artist=seg.artist,
                title=seg.title,
                start_sec=seg.start_sec,
                end_sec=seg.end_sec,
                confidence=seg.confidence,
                source=seg.source,
                output_file=dest.name,
            )
        )
    return updated


def analyze_mix(
    audio_path: Path,
    tracklist_text: str,
    *,
    profile: str = "auto",
    use_shazam: bool = False,
    shazam_step_sec: float = 60.0,
    anchors_override: list[AnchorHit] | None = None,
    recognize_at_fn: Callable[[float], AnchorHit | None] | None = None,
    cut_output_dir: Path | None = None,
    stream_copy: bool = True,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    log_fn: Callable[[str], None] | None = None,
) -> MixAnalysisResult:
    """Analyze a DJ mix and return exact track boundaries, ``.txt``, and ``.cue``."""
    prof = normalize_profile(profile)
    entries = parse_tracklist_text(tracklist_text)
    if not entries:
        raise ValueError("Tracklist is empty — provide at least 1 track line")

    duration = probe_duration_sec(audio_path, ffprobe_bin=ffprobe_bin)
    if log_fn:
        log_fn(f"Audio duration={duration:.1f}s | tracks={len(entries)} | profile={prof}")

    transitions: list[TransitionResult] = []
    mode = "novelty_dp"
    anchors_found = 0
    shazam_queries = 0
    has_hints = any(e.hint_sec is not None for e in entries)

    if len(entries) == 1:
        segments = [
            SplitSegment(1, entries[0].artist, entries[0].title, 0.0, round(duration, 2), 1.0, "single")
        ]
    elif has_hints and all(e.hint_sec is not None for e in entries):
        mode = "hint_refined"
        for i in range(1, len(entries)):
            h_prev = float(entries[i - 1].hint_sec or 0.0)
            h_cur = float(entries[i].hint_sec or 0.0)
            w0 = max(h_prev + 5.0, h_cur - 20.0)
            w1 = min(duration - 1.0, h_cur + 20.0)
            if w1 <= w0 + 1.0:
                w0 = max(0.0, h_cur - 5.0)
                w1 = min(duration, h_cur + 5.0)
            transitions.append(
                find_exact_transition(
                    audio_path, w0, w1, profile=prof, total_duration_sec=duration, ffmpeg_bin=ffmpeg_bin
                )
            )
    else:
        # Stage 1: breakdown-masked, perc-weighted novelty DP in a single decode pass.
        initial_transitions, full_feats = _find_n_transitions_with_features(
            audio_path,
            duration,
            len(entries),
            profile=prof,
            ffmpeg_bin=ffmpeg_bin,
            log_fn=log_fn,
        )
        spans: dict[int, tuple[float, float]] = {}
        if anchors_override is not None:
            anchors = list(anchors_override)
            anchors_found = len(anchors)
            spans = align_anchors_to_tracklist(anchors, entries) if anchors else {}
            if len(spans) >= 2 and recognize_at_fn is not None:
                max_ref_q = min(24, max(8, len(entries) * 2))
                if log_fn:
                    log_fn(f"Shazam binary-search refinement (budget={max_ref_q} clips)")
                spans, bq, bh = refine_transition_windows_shazam(
                    entries,
                    spans,
                    duration,
                    recognize_at_fn,
                    max_queries=max_ref_q,
                    log_fn=log_fn,
                )
                shazam_queries += bq
                anchors_found += bh
        elif use_shazam:
            # Stage 2a + 2b in ONE reused Shazam session (no client leaks, 15s timeout).
            bounds: list[tuple[float, float]] = []
            cur_s = 0.0
            for tr in initial_transitions:
                bounds.append((cur_s, tr.time_sec))
                cur_s = tr.time_sec
            bounds.append((cur_s, duration))
            sample_pts = (
                build_center_sample_points(bounds, duration)
                if len(entries) >= 6
                else build_smart_sample_points(bounds, duration)
            )
            max_ref_q = min(24, max(8, len(entries) * 2))
            if log_fn:
                log_fn(
                    f"Smart Shazam scan: {len(sample_pts)} interior clips (single session, timeout=15s)"
                )
            proxy_val = (os.environ.get("SHAZAM_PROXY") or "").strip()
            spans, shazam_queries, anchors_found = asyncio.run(
                _run_shazam_scan_and_bsearch_async(
                    audio_path,
                    entries,
                    sample_pts,
                    duration,
                    delay_sec=1.5,
                    proxy=proxy_val,
                    max_refine_queries=max_ref_q,
                    ffmpeg_bin=ffmpeg_bin,
                    log_fn=log_fn,
                )
            )

        if len(spans) >= 2:
            mode = "shazam_beat_refined"
            pad = PROFILES[prof]["window_sec"] + 2.0
            for i in range(1, len(entries)):
                prev_end = max((spans[j][1] for j in range(i) if j in spans), default=0.0)
                next_start = min((spans[j][0] for j in range(i, len(entries)) if j in spans), default=duration)
                if next_start <= prev_end + 1.0:
                    prev_end = transitions[-1].time_sec + 1.0 if transitions else 0.0
                    next_start = min(duration, prev_end + max(30.0, duration / len(entries)))
                if full_feats is not None and len(full_feats.bands) >= 12:
                    if log_fn:
                        log_fn(
                            f"Refining post-Shazam T{i:02d}/{len(entries)-1} [{prev_end:.0f}s..{next_start:.0f}s] in-memory"
                        )
                    read_start = max(0.0, prev_end - pad)
                    read_end = min(duration, next_start + pad)
                    s_i = int(math.floor(read_start / full_feats.frame_step))
                    e_i = int(math.ceil(read_end / full_feats.frame_step))
                    sub_feats = full_feats.slice_frames(s_i, e_i)
                    actual_read_start = max(0, s_i) * full_feats.frame_step
                    transitions.append(
                        _refine_transition_from_features(
                            sub_feats,
                            actual_read_start,
                            prev_end,
                            next_start,
                            profile=prof,
                        )
                    )
                else:
                    if log_fn:
                        log_fn(
                            f"Refining post-Shazam T{i:02d}/{len(entries)-1} [{prev_end:.0f}s..{next_start:.0f}s]"
                        )
                    transitions.append(
                        find_exact_transition(
                            audio_path,
                            prev_end,
                            next_start,
                            profile=prof,
                            total_duration_sec=duration,
                            ffmpeg_bin=ffmpeg_bin,
                        )
                    )
        else:
            mode = "novelty_dp"
            transitions = initial_transitions

    if len(entries) > 1:
        segments = []
        cur_start = 0.0
        for i, entry in enumerate(entries):
            if i < len(transitions):
                tr = transitions[i]
                end_sec = max(cur_start + 0.5, min(duration, tr.time_sec))
                conf = tr.confidence
            else:
                end_sec = duration
                conf = transitions[-1].confidence if transitions else 1.0
            segments.append(
                SplitSegment(
                    index=entry.index,
                    artist=entry.artist,
                    title=entry.title,
                    start_sec=round(cur_start, 2),
                    end_sec=round(end_sec, 2),
                    confidence=conf,
                    source=mode,
                )
            )
            cur_start = end_sec

    bpms = [tr.bpm for tr in transitions if tr.bpm > 0]
    avg_bpm = round(sum(bpms) / len(bpms), 1) if bpms else 0.0

    mix_title = audio_path.stem
    if cut_output_dir is not None:
        segments = cut_tracks(
            audio_path,
            segments,
            cut_output_dir,
            mix_title=mix_title,
            stream_copy=stream_copy,
            ffmpeg_bin=ffmpeg_bin,
        )

    txt = format_tracklist_txt(segments)
    cue = format_cue_sheet(segments, audio_filename=audio_path.name, mix_title=mix_title)
    return MixAnalysisResult(
        input_name=audio_path.name,
        duration_sec=round(duration, 2),
        profile=prof,
        mode=mode,
        tracks=segments,
        transitions=transitions,
        tracklist_txt=txt,
        cue_content=cue,
        anchors_found=anchors_found,
        shazam_queries=shazam_queries,
        avg_bpm=avg_bpm,
    )
