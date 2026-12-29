"""Standalone FastAPI test server & interactive playback UI for experimental mix splitting."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from splitter import (
    PROFILES,
    TRACKLIST_EXTS,
    SplitSegment,
    _write_cut_id3_tags,
    analyze_mix,
    cut_tracks,
    find_exact_transition,
    find_folder_tracklists,
    format_cue_sheet,
    format_tracklist_txt,
    normalize_profile,
    probe_duration_sec,
    rank_folder_tracklists,
    read_sidecar_tracklist,
    sanitize_filename,
)

logger = logging.getLogger("mix-splitter")
DATA_DIR = Path(os.environ.get("MIX_SPLITTER_DATA_DIR", "/data")).resolve()
JOBS_DIR = (DATA_DIR / "jobs").resolve()
AUDIO_CACHE_DIR = (DATA_DIR / "audio_cache").resolve()
MANUAL_CORRECTIONS_PATH = (DATA_DIR / "manual_corrections.json").resolve()
MEDIA_DIR = Path(os.environ.get("MIX_SPLITTER_MEDIA_DIR", "/media")).resolve()
PLEX_SETS_DIR = Path(
    os.environ.get("MIX_SPLITTER_PLEX_DIR")
    or os.environ.get("TGDRIVE_SETS_PATH")
    or str(MEDIA_DIR)
).resolve()
PLEX_URL = (os.environ.get("PLEX_URL") or "").strip().rstrip("/")
PLEX_TOKEN = (os.environ.get("PLEX_TOKEN") or "").strip()
PLEX_SETS_SECTION_ID = (os.environ.get("PLEX_SETS_SECTION_ID") or "").strip()
PLEX_SETS_MOUNT_PATH = (os.environ.get("PLEX_SETS_MOUNT_PATH") or "/music/sets").strip().rstrip("/")
RCLONE_RC_URL = (os.environ.get("RCLONE_RC_URL") or "").strip().rstrip("/")
AUTH_TOKEN = (os.environ.get("MIX_SPLITTER_TOKEN") or "").strip()
MAX_UPLOAD_BYTES = max(10, int(os.environ.get("MIX_SPLITTER_MAX_UPLOAD_MB", "500"))) * 1024 * 1024
AUDIO_CACHE_MAX_BYTES = max(0, int(os.environ.get("MIX_SPLITTER_CACHE_MAX_MB", "1024"))) * 1024 * 1024
ALLOWED_EXTS = frozenset({".mp3", ".m4a", ".flac", ".wav", ".ogg", ".aac"})
AUDIO_MIME_MAP: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".aac": "audio/aac",
}
JOB_ID_RE = re.compile(r"^[0-9a-f]{12,32}$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
STREAM_CHUNK_BYTES = 256 * 1024

JOBS_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
_CACHE_LOCK = threading.Lock()
_CACHE_INFLIGHT: set[str] = set()
_CACHE_UTIME_INTERVAL_SEC = 60.0
_CACHE_UTIME_LAST: dict[str, float] = {}
_CORRECTIONS_LOCK = threading.Lock()
_CUT_LOCK = threading.Lock()
_MATCH_TOKEN_RE = re.compile(r"[a-z0-9а-яё]+", re.IGNORECASE)
_COVER_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("cover.jpg", "image/jpeg"),
    ("cover.jpeg", "image/jpeg"),
    ("folder.jpg", "image/jpeg"),
    ("cover.png", "image/png"),
)
_RESULT_META_CACHE_LOCK = threading.Lock()
_RESULT_META_CACHE: dict[str, tuple[int, str, str]] = {}
app = FastAPI(title="Mix Splitter (Experimental)", docs_url="/docs", redoc_url=None)


def _check_auth(x_splitter_token: str | None) -> None:
    if not AUTH_TOKEN:
        return
    if not x_splitter_token or not hmac.compare_digest(x_splitter_token.strip(), AUTH_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Splitter-Token")


def _safe_media_path(rel_name: str) -> Path:
    if not rel_name or "\x00" in rel_name:
        raise HTTPException(status_code=400, detail="Invalid media path")
    candidate = (MEDIA_DIR / rel_name).resolve()
    if not candidate.is_relative_to(MEDIA_DIR):
        raise HTTPException(status_code=400, detail="Invalid media path")
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    if candidate.suffix.lower() not in ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported audio extension")
    return candidate


def _guess_audio_mime(path: Path) -> str:
    return AUDIO_MIME_MAP.get(path.suffix.lower(), "application/octet-stream")


def _parse_range_header(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    """Parse HTTP ``Range`` header into inclusive ``(start, end)``, or ``None`` for full file."""
    if not range_header or file_size <= 0:
        return None
    raw = range_header.strip()
    m = RANGE_RE.match(raw)
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return None
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise HTTPException(status_code=416, detail="Requested range not satisfiable")
        start = max(0, file_size - suffix)
        return start, file_size - 1
    start = int(start_s)
    end = int(end_s) if end_s else file_size - 1
    if start >= file_size or end < start:
        raise HTTPException(status_code=416, detail="Requested range not satisfiable")
    return start, min(end, file_size - 1)


def _iter_file_range(path: Path, start: int, end: int) -> Iterator[bytes]:
    remaining = end - start + 1
    with path.open("rb") as fh:
        fh.seek(start)
        while remaining > 0:
            chunk = fh.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _audio_cache_key_path(source: Path) -> tuple[str, Path, int] | None:
    if AUDIO_CACHE_MAX_BYTES <= 0:
        return None
    try:
        st = source.stat()
    except OSError:
        return None
    if st.st_size <= 0 or st.st_size > AUDIO_CACHE_MAX_BYTES:
        return None
    key = hashlib.sha1(
        f"{source.as_posix()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:24]
    ext = source.suffix.lower() if source.suffix.lower() in ALLOWED_EXTS else ".mp3"
    target = (AUDIO_CACHE_DIR / f"{key}{ext}").resolve()
    if not target.is_relative_to(AUDIO_CACHE_DIR):
        return None
    return key, target, st.st_size


def _evict_audio_cache(reserve_bytes: int = 0) -> None:
    if AUDIO_CACHE_MAX_BYTES <= 0 or not AUDIO_CACHE_DIR.is_dir():
        return
    entries: list[tuple[float, int, Path]] = []
    total = 0
    for p in AUDIO_CACHE_DIR.iterdir():
        if not p.is_file() or p.name.startswith("."):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        total += st.st_size
        entries.append((st.st_mtime, st.st_size, p))
    limit = max(0, AUDIO_CACHE_MAX_BYTES - reserve_bytes)
    if total <= limit:
        return
    entries.sort(key=lambda item: item[0])
    for _, size, p in entries:
        if total <= limit:
            break
        try:
            p.unlink(missing_ok=True)
            total -= size
        except OSError:
            continue


def _touch_cache_file(target: Path, *, force: bool = False) -> None:
    key = str(target)
    now = time.monotonic()
    if not force:
        with _CACHE_LOCK:
            last = _CACHE_UTIME_LAST.get(key, -1e9)
            if now - last < _CACHE_UTIME_INTERVAL_SEC:
                return
            _CACHE_UTIME_LAST[key] = now
    try:
        os.utime(target, None)
    except OSError:
        pass
    if force:
        with _CACHE_LOCK:
            _CACHE_UTIME_LAST[key] = now


def _cache_audio_file(source: Path, *, log_fn: Any = None) -> Path:
    """Sequentially copy a slow/FUSE media file into local SSD LRU cache for instant seeks."""
    if source.is_relative_to(AUDIO_CACHE_DIR) or source.is_relative_to(JOBS_DIR):
        return source
    info = _audio_cache_key_path(source)
    if info is None:
        return source
    key, target, expected_size = info
    if target.is_file():
        try:
            if target.stat().st_size == expected_size:
                _touch_cache_file(target)
                return target
        except OSError:
            pass
    with _CACHE_LOCK:
        if key in _CACHE_INFLIGHT:
            return source
        _CACHE_INFLIGHT.add(key)
    tmp_path: Path | None = None
    try:
        AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _evict_audio_cache(reserve_bytes=expected_size)
        if log_fn:
            log_fn(f"Caching audio locally ({expected_size / (1024 * 1024):.1f} MB) for fast seeking")
        fd, tmp_name = tempfile.mkstemp(prefix=".cache.", suffix=target.suffix, dir=str(AUDIO_CACHE_DIR))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as dst, source.open("rb") as src:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        os.replace(tmp_path, target)
        tmp_path = None
        _touch_cache_file(target, force=True)
        return target
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return source
    finally:
        with _CACHE_LOCK:
            _CACHE_INFLIGHT.discard(key)


def _get_or_warm_cached_audio(source: Path) -> Path:
    """Return local cached copy immediately if ready; else warm in background and stream source."""
    if source.is_relative_to(AUDIO_CACHE_DIR) or source.is_relative_to(JOBS_DIR):
        return source
    info = _audio_cache_key_path(source)
    if info is None:
        return source
    key, target, expected_size = info
    if target.is_file():
        try:
            if target.stat().st_size == expected_size:
                _touch_cache_file(target)
                return target
        except OSError:
            pass
    with _CACHE_LOCK:
        already_running = key in _CACHE_INFLIGHT
    if not already_running:
        threading.Thread(target=_cache_audio_file, args=(source,), daemon=True).start()
    return source


def _stream_audio_range(
    path: Path,
    range_header: str | None,
    if_none_match: str | None = None,
) -> Response:
    st = path.stat()
    file_size = st.st_size
    etag = f'"{file_size:x}-{st.st_mtime_ns:x}"'
    cache_ctrl = "private, max-age=3600"
    if not range_header and if_none_match and if_none_match.strip() == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": cache_ctrl, "Accept-Ranges": "bytes"},
        )
    mime = _guess_audio_mime(path)
    byte_range = _parse_range_header(range_header, file_size)
    if byte_range is None:
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Cache-Control": cache_ctrl,
            "ETag": etag,
        }
        return StreamingResponse(
            _iter_file_range(path, 0, max(0, file_size - 1)),
            status_code=200,
            media_type=mime,
            headers=headers,
        )
    start, end = byte_range
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(end - start + 1),
        "Cache-Control": cache_ctrl,
        "ETag": etag,
    }
    return StreamingResponse(
        _iter_file_range(path, start, end),
        status_code=206,
        media_type=mime,
        headers=headers,
    )


def _safe_sidecar_candidates(audio_path: Path) -> list[Path]:
    found: list[Path] = []
    for p in find_folder_tracklists(audio_path):
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp.is_relative_to(MEDIA_DIR) and rp.is_file():
            found.append(rp)
    return found


def _save_upload(upload: UploadFile, job_dir: Path) -> Path:
    raw_name = Path(upload.filename or "mix.mp3").name
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail=f"Unsupported audio format: {ext or 'none'}")
    safe_stem = sanitize_filename(Path(raw_name).stem, fallback="mix", max_len=80)
    dest = (job_dir / f"{safe_stem}{ext}").resolve()
    if not dest.is_relative_to(job_dir):
        raise HTTPException(status_code=400, detail="Invalid upload path")
    total = 0
    with dest.open("wb") as fh:
        while True:
            chunk = upload.file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                fh.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail="Upload exceeds size limit")
            fh.write(chunk)
    if total < 1024:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Audio file is empty or too small")
    return dest


def _build_tracks_zip(tracks_dir: Path, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for f in sorted(tracks_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in {".mp3", ".m4a"}:
                zf.write(f, arcname=f.name)


_TEST_UI_HTML = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Mix Splitter — Test</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: #0d1117; color: #e6edf3; }
    main { max-width: 1080px; margin: 0 auto; padding: 26px 18px 56px; }
    h1 { font-size: 22px; margin: 0 0 6px; letter-spacing: -0.01em; }
    p.sub { margin: 0 0 20px; color: #8b949e; font-size: 14px; }
    .card { background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 18px; margin-bottom: 16px; }
    label { display: block; font-size: 12px; color: #8b949e; margin-bottom: 6px; text-transform: uppercase; letter-spacing: .04em; }
    input[type=file], input[type=text], input[type=number], select, textarea {
      width: 100%; background: #0d1117; color: #e6edf3; border: 1px solid #30363d;
      border-radius: 6px; padding: 9px 10px; font-size: 14px; font-family: inherit;
    }
    textarea { min-height: 170px; font-family: ui-monospace, SFMono-Regular, monospace; font-size: 13px; resize: vertical; }
    .row { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-top: 12px; }
    .inline-bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
    .inline-bar select { width: auto; flex: 1 1 200px; padding: 6px 8px; font-size: 13px; }
    .checks { display: flex; flex-wrap: wrap; gap: 18px; margin-top: 14px; font-size: 14px; }
    .checks label { display: inline-flex; align-items: center; gap: 6px; margin: 0; text-transform: none; color: #e6edf3; font-size: 14px; letter-spacing: 0; }
    button {
      background: #238636; color: #fff; border: 0; border-radius: 6px;
      padding: 9px 16px; font-size: 14px; font-weight: 600; cursor: pointer;
    }
    button:disabled { opacity: 0.55; cursor: wait; }
    button.sec { background: #21262d; color: #e6edf3; border: 1px solid #30363d; font-weight: 500; padding: 6px 11px; font-size: 13px; }
    button.sec:hover { background: #30363d; }
    button.mini { background: #21262d; color: #e6edf3; border: 1px solid #30363d; font-weight: 500; padding: 3px 7px; font-size: 12px; border-radius: 5px; }
    button.mini:hover { background: #30363d; }
    button.play-btn { background: #1f6feb; color: #fff; border: 0; padding: 4px 8px; font-size: 12px; border-radius: 5px; font-weight: 600; }
    button.play-btn:hover { background: #388bfd; }
    #submit { margin-top: 16px; }
    .err { color: #f85149; font-size: 14px; margin-top: 10px; white-space: pre-wrap; }
    .hint { color: #8b949e; font-size: 12px; margin-top: 6px; }
    .hint.ok { color: #3fb950; }
    .meta { color: #c9d1d9; font-size: 13px; margin-bottom: 10px; line-height: 1.5; }
    .links { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 14px; }
    .links a { background: #21262d; color: #58a6ff; text-decoration: none; border: 1px solid #30363d; padding: 6px 12px; border-radius: 6px; font-size: 13px; }
    .save-btn { background: #238636; color: #fff; border: 0; padding: 6px 12px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; }
    .save-btn:hover:not(:disabled) { background: #2ea043; }
    .save-btn.dirty { background: #d29922; color: #0d1117; }
    .save-btn.dirty:hover:not(:disabled) { background: #e3b341; }
    .action-btn { background: #1f6feb; color: #fff; border: 0; padding: 6px 12px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; }
    .action-btn:hover:not(:disabled) { background: #388bfd; }
    .action-btn.plex { background: #9e6a03; color: #fff; }
    .action-btn.plex:hover:not(:disabled) { background: #bb8009; }
    .save-status { font-size: 12px; color: #8b949e; }
    .save-status.dirty { color: #e3b341; }
    .save-status.ok { color: #3fb950; }
    .save-status.err { color: #f85149; }
    audio { width: 100%; height: 38px; margin-top: 8px; }
    .player-box { background: #0d1117; border: 1px solid #30363d; border-radius: 8px; padding: 12px; margin-bottom: 14px; }
    .now-playing { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; font-size: 13px; color: #c9d1d9; margin-bottom: 6px; }
    .timeline { position: relative; display: flex; height: 28px; border-radius: 6px; overflow: hidden; border: 1px solid #30363d; margin-top: 10px; cursor: pointer; background: #161b22; }
    .seg-bar { height: 100%; border-right: 1px solid #0d1117; position: relative; transition: filter 0.12s; }
    .seg-bar:hover { filter: brightness(1.25); }
    .seg-bar.active { outline: 2px solid #fff; outline-offset: -2px; z-index: 2; }
    .playhead { position: absolute; top: 0; bottom: 0; width: 2px; background: #ffffff; box-shadow: 0 0 6px #ffffff; pointer-events: none; z-index: 3; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid #21262d; vertical-align: middle; }
    th { color: #8b949e; font-weight: 500; position: sticky; top: 0; background: #161b22; z-index: 4; box-shadow: 0 1px 0 #30363d; }
    .num { font-variant-numeric: tabular-nums; white-space: nowrap; }
    .step-row { display: inline-flex; align-items: center; gap: 4px; margin-top: 4px; font-size: 11px; color: #8b949e; font-weight: 400; }
    .step-row select { width: auto; padding: 1px 4px; font-size: 11px; border-radius: 4px; background: #0d1117; color: #e6edf3; border: 1px solid #30363d; }
    tr.active-row { background: rgba(31, 111, 235, 0.18); }
    .nudge { display: flex; flex-wrap: nowrap; gap: 3px; margin-top: 4px; }
    .diag { color: #8b949e; font-size: 11px; margin-top: 3px; }
    pre { background: #0d1117; border: 1px solid #30363d; border-radius: 6px; padding: 12px; overflow-x: auto; font-size: 12px; max-height: 260px; }
    .table-wrap { overflow-x: auto; overflow-y: auto; max-height: 360px; border: 1px solid #21262d; border-radius: 6px; }
    .hidden { display: none; }
    .badge { display: inline-block; padding: 1px 6px; border-radius: 4px; font-size: 11px; background: #21262d; border: 1px solid #30363d; color: #58a6ff; margin-left: 4px; }
  </style>
</head>
<body>
<main>
  <h1>Mix Splitter (тестовый сервис)</h1>
  <p class="sub">MFCC + Chroma + beat-sync + bass-swap + чтение треклиста из папки и прослушивание сетов/сегментов.</p>

  <form id="form" class="card">
    <div class="row">
      <div>
        <label for="audio">Аудиофайл микса (загрузка)</label>
        <input id="audio" type="file" accept=".mp3,.m4a,.flac,.wav,.ogg,.aac" />
      </div>
      <div>
        <label for="media_file">Или файл в /media</label>
        <input id="media_file" type="text" list="media_list" placeholder="начни вводить или выбери ниже" />
        <datalist id="media_list"></datalist>
      </div>
    </div>

    <div class="inline-bar">
      <select id="media_select">
        <option value="">Выбрать сет из /media (с отметкой [TL] если есть треклист)...</option>
      </select>
      <button id="btn_load_tl" type="button" class="sec">Загрузить треклист</button>
      <button id="btn_preview" type="button" class="sec">▶ Прослушать сет</button>
      <button id="btn_refresh" type="button" class="sec">Обновить список</button>
    </div>

    <div id="preview_wrap" class="hidden">
      <audio id="preview_player" controls preload="metadata"></audio>
    </div>

    <div style="margin-top:14px;">
      <div class="inline-bar" style="margin-top:0;justify-content:space-between;">
        <label for="tracklist" style="margin:0;">Треклист (подгружается из папки или вставь вручную)</label>
        <select id="sidecar_select" class="hidden" style="flex:0 1 260px;"></select>
      </div>
      <textarea id="tracklist" placeholder="Оставь пустым — если рядом с сетом лежит tracklist.txt / .cue / .lrc, подтянется автоматически.&#10;Или вставь вручную:&#10;01. Artist One - Intro Track&#10;02. Artist Two - Second Track"></textarea>
      <div id="tl_status" class="hint"></div>
    </div>

    <div class="row">
      <div>
        <label for="profile">Профиль жанра</label>
        <select id="profile">
          <option value="auto">auto (универсальный)</option>
          <option value="techno_long">techno_long (длинные сведения / 16 beats)</option>
          <option value="four_on_floor">four_on_floor (house / trance)</option>
          <option value="bass_breaks">bass_breaks (dnb / dubstep / breaks)</option>
        </select>
      </div>
      <div>
        <label for="shazam_step">Запасной шаг Shazam (сек)</label>
        <input id="shazam_step" type="number" min="20" max="240" value="60" />
      </div>
    </div>

    <div class="checks">
      <label><input id="use_shazam" type="checkbox" /> Умный shazamio (центры сегментов + бинарный поиск стыков, анти-429)</label>
      <label><input id="cut_mp3" type="checkbox" /> Нарезать в MP3 (ZIP)</label>
    </div>

    <button id="submit" type="submit">Разобрать микс</button>
    <div id="err" class="err"></div>
  </form>

  <section id="result" class="card hidden">
    <div id="meta" class="meta"></div>
    <div id="links" class="links"></div>
    <div class="inline-bar" style="margin: -6px 0 14px;">
      <button id="btn_save" type="button" class="save-btn" disabled>Сохранить правки</button>
      <button id="btn_split_mp3" type="button" class="action-btn" disabled>Поделить на MP3</button>
      <button id="btn_send_plex" type="button" class="action-btn plex" disabled>Отправить в Plex</button>
      <span id="save_status" class="save-status"></span>
    </div>

    <div id="player_box" class="player-box">
      <div class="now-playing">
        <span id="now_label">Плеер готов — нажми ▶ Трек или кликни по таймлайну</span>
        <div class="inline-bar" style="margin-top:0;">
          <label style="display:inline-flex;align-items:center;gap:5px;margin:0;text-transform:none;color:#c9d1d9;letter-spacing:0;">
            <input id="only_seg" type="checkbox" checked /> Только сегмент
          </label>
          <button id="btn_stop" type="button" class="sec">■ Стоп</button>
        </div>
      </div>
      <audio id="player" controls preload="auto"></audio>
      <div id="timeline" class="timeline" title="Кликни для перемотки"></div>
    </div>

    <div id="table_wrap" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Плеер</th>
            <th>
              <div>Начало (подгон)</div>
              <div class="step-row">
                <span>шаг</span>
                <select id="nudge_step" title="Крупный шаг подгона (±0.1с всегда доступен)">
                  <option value="0.5">0.5с</option>
                  <option value="1">1с</option>
                  <option value="2" selected>2с</option>
                  <option value="5">5с</option>
                  <option value="10">10с</option>
                </select>
              </div>
            </th>
            <th>Прод-сть</th>
            <th>Трек</th>
            <th>Точность</th>
          </tr>
        </thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>

    <h3 style="font-size:13px;color:#8b949e;margin:16px 0 6px;">tracklist.txt (обновляется при подгоне)</h3>
    <pre id="txt_out"></pre>
    <h3 style="font-size:13px;color:#8b949e;margin:16px 0 6px;">mix.cue (обновляется при подгоне)</h3>
    <pre id="cue_out"></pre>
  </section>
</main>
<script>
const SEG_COLORS = ['#1f6feb', '#238636', '#8957e5', '#d29922', '#db61a2', '#39c5cf', '#f78166', '#6e7681'];

let currentResult = null;
let segmentStopAt = null;
let activeRowIdx = -1;
let blobUrls = [];
let hasUnsavedEdits = false;
let coarseStep = 2;

const fmt = (sec) => {
  const s = Math.max(0, Math.round(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const p = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`;
};

const fmtExact = (sec) => {
  const s = Math.max(0, sec);
  const whole = Math.floor(s);
  const tenths = Math.round((s - whole) * 10);
  const adj = tenths === 10 ? whole + 1 : whole;
  const dec = tenths === 10 ? 0 : tenths;
  return `${fmt(adj)}.${dec}`;
};

const fmtCue = (sec) => {
  const totalFrames = Math.max(0, Math.round(Math.max(0, sec) * 75));
  const totalSec = Math.floor(totalFrames / 75);
  const frames = totalFrames % 75;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  const p = (n) => String(n).padStart(2, '0');
  return `${p(mins)}:${p(secs)}:${p(frames)}`;
};

const formatErrDetail = (detail, status) => {
  if (!detail) return 'HTTP ' + status;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      const loc = Array.isArray(item.loc) ? item.loc.slice(1).join('.') : '';
      return loc ? `${loc}: ${item.msg || JSON.stringify(item)}` : (item.msg || JSON.stringify(item));
    }).join('\\n');
  }
  return JSON.stringify(detail);
};

const clearBlobs = () => {
  for (const u of blobUrls) URL.revokeObjectURL(u);
  blobUrls = [];
};

const buildTxt = (tracks) => {
  if (!tracks.length) return '';
  const useHours = tracks[tracks.length - 1].end_sec >= 3600;
  return tracks.map((tr) => {
    const s = Math.max(0, Math.round(tr.start_sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const p = (n) => String(n).padStart(2, '0');
    const ts = useHours ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`;
    return `${ts} ${tr.artist} - ${tr.title}`;
  }).join('\\n') + '\\n';
};

const buildCue = (tracks, audioName) => {
  const safeAudio = (audioName || 'mix.mp3').replace(/"/g, "'");
  const title = safeAudio.replace(/\\.[^.]+$/, '');
  const ftype = safeAudio.toLowerCase().endsWith('.wav') ? 'WAVE' : 'MP3';
  const lines = [
    'PERFORMER "Various Artists"',
    `TITLE "${title}"`,
    `FILE "${safeAudio}" ${ftype}`,
  ];
  for (const tr of tracks) {
    const p = String(tr.index).padStart(2, '0');
    lines.push(`  TRACK ${p} AUDIO`);
    lines.push(`    TITLE "${String(tr.title).replace(/"/g, "'")}"`);
    lines.push(`    PERFORMER "${String(tr.artist).replace(/"/g, "'")}"`);
    lines.push(`    INDEX 01 ${fmtCue(tr.start_sec)}`);
  }
  return lines.join('\\n') + '\\n';
};

const loadMediaList = async () => {
  try {
    const resp = await fetch('/api/media');
    if (!resp.ok) return;
    const data = await resp.json();
    const dl = document.getElementById('media_list');
    const sel = document.getElementById('media_select');
    dl.replaceChildren();
    sel.replaceChildren();
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = 'Выбрать сет из /media (отметка [TL] — есть треклист)...';
    sel.appendChild(placeholder);

    const items = data.items || (data.files || []).map((f) => ({ file: f, has_tracklist: false, tracklists: [] }));
    for (const item of items) {
      const optD = document.createElement('option');
      optD.value = item.file;
      dl.appendChild(optD);

      const optS = document.createElement('option');
      optS.value = item.file;
      const prefix = (item.is_edited ? '[✓] ' : '') + (item.has_tracklist ? '[TL] ' : '');
      optS.textContent = prefix + item.file;
      sel.appendChild(optS);
    }
  } catch (_e) {}
};

const loadFolderTracklist = async (mediaFile, sourceName = '') => {
  const statusEl = document.getElementById('tl_status');
  const sidecarSel = document.getElementById('sidecar_select');
  const tlArea = document.getElementById('tracklist');
  if (!mediaFile) {
    statusEl.textContent = '';
    statusEl.className = 'hint';
    sidecarSel.classList.add('hidden');
    return;
  }
  statusEl.textContent = 'Проверяю треклист в папке...';
  statusEl.className = 'hint';
  try {
    const qs = new URLSearchParams({ file: mediaFile });
    if (sourceName) qs.set('source', sourceName);
    const resp = await fetch('/api/media/tracklist?' + qs.toString());
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      statusEl.textContent = formatErrDetail(err.detail, resp.status);
      sidecarSel.classList.add('hidden');
      return;
    }
    const data = await resp.json();
    const cands = data.candidates || [];
    sidecarSel.replaceChildren();
    if (cands.length > 0) {
      for (const c of cands) {
        const opt = document.createElement('option');
        opt.value = c.name;
        opt.textContent = c.name;
        if (c.name === data.selected) opt.selected = true;
        sidecarSel.appendChild(opt);
      }
      sidecarSel.classList.toggle('hidden', cands.length < 2);
      tlArea.value = data.content || '';
      statusEl.textContent = `Загружено из папки: ${data.selected} (${(data.content || '').split('\\n').filter((l) => l.trim()).length} строк)`;
      statusEl.className = 'hint ok';
    } else {
      sidecarSel.classList.add('hidden');
      statusEl.textContent = 'В папке с сетом нет .txt / .cue / .lrc — вставь треклист вручную.';
      statusEl.className = 'hint';
    }
    if (!sourceName && data.manual_job_id) {
      try {
        const jResp = await fetch(`/api/jobs/${encodeURIComponent(data.manual_job_id)}`);
        if (jResp.ok) {
          const saved = await jResp.json();
          if (saved && Array.isArray(saved.tracks) && saved.tracks.length > 0) {
            if (saved.tracklist_txt) tlArea.value = saved.tracklist_txt;
            showAnalysisResult(saved, { savedLabel: saved.edited_at || data.manual_updated_at || '' });
            statusEl.textContent = `Загружена сохранённая ручная разметка (${saved.tracks.length} треков${data.manual_updated_at ? ' · ' + data.manual_updated_at : ''})`;
            statusEl.className = 'hint ok';
          }
        }
      } catch (_je) {}
    }
  } catch (e) {
    statusEl.textContent = 'Не удалось прочитать папку: ' + (e.message || String(e));
    statusEl.className = 'hint';
  }
};

document.getElementById('media_select').addEventListener('change', (ev) => {
  const val = ev.target.value;
  if (!val) return;
  document.getElementById('media_file').value = val;
  loadFolderTracklist(val);
});

document.getElementById('media_file').addEventListener('change', (ev) => {
  const val = ev.target.value.trim();
  if (val) loadFolderTracklist(val);
});

document.getElementById('sidecar_select').addEventListener('change', (ev) => {
  const mediaFile = document.getElementById('media_file').value.trim();
  if (mediaFile && ev.target.value) loadFolderTracklist(mediaFile, ev.target.value);
});

document.getElementById('btn_load_tl').addEventListener('click', () => {
  const mediaFile = document.getElementById('media_file').value.trim();
  const src = document.getElementById('sidecar_select').value || '';
  if (!mediaFile) {
    document.getElementById('err').textContent = 'Сначала выбери или укажи файл в /media.';
    return;
  }
  loadFolderTracklist(mediaFile, src);
});

document.getElementById('btn_refresh').addEventListener('click', loadMediaList);

document.getElementById('btn_preview').addEventListener('click', () => {
  const mediaFile = document.getElementById('media_file').value.trim();
  const errEl = document.getElementById('err');
  errEl.textContent = '';
  if (!mediaFile) {
    errEl.textContent = 'Укажи файл в /media для предпрослушивания.';
    return;
  }
  const wrap = document.getElementById('preview_wrap');
  const p = document.getElementById('preview_player');
  p.src = '/api/media/stream?file=' + encodeURIComponent(mediaFile);
  wrap.classList.remove('hidden');
  p.play().catch(() => {});
});

const player = document.getElementById('player');
document.getElementById('btn_stop').addEventListener('click', () => {
  segmentStopAt = null;
  player.pause();
});

const updateActiveHighlight = (t) => {
  if (!currentResult || !currentResult.tracks.length) return;
  let found = -1;
  for (let i = 0; i < currentResult.tracks.length; i++) {
    const tr = currentResult.tracks[i];
    if (t >= tr.start_sec && t < tr.end_sec) {
      found = i;
      break;
    }
  }
  if (found === -1 && t >= currentResult.tracks[currentResult.tracks.length - 1].start_sec) {
    found = currentResult.tracks.length - 1;
  }
  if (found !== activeRowIdx) {
    activeRowIdx = found;
    document.querySelectorAll('#tbody tr').forEach((row, idx) => {
      row.classList.toggle('active-row', idx === found);
    });
    document.querySelectorAll('#timeline .seg-bar').forEach((bar, idx) => {
      bar.classList.toggle('active', idx === found);
    });
    if (found >= 0) {
      const tr = currentResult.tracks[found];
      document.getElementById('now_label').textContent =
        `Играет #${String(tr.index).padStart(2, '0')}: ${tr.artist} - ${tr.title} (${fmt(tr.start_sec)} — ${fmt(tr.end_sec)})`;
      const wrap = document.getElementById('table_wrap');
      const activeRow = document.querySelectorAll('#tbody tr')[found];
      if (wrap && activeRow) {
        const thead = wrap.querySelector('thead');
        const headH = thead ? thead.offsetHeight : 0;
        const rowTop = activeRow.offsetTop;
        const rowBot = rowTop + activeRow.offsetHeight;
        if (rowTop < wrap.scrollTop + headH) {
          wrap.scrollTop = Math.max(0, rowTop - headH);
        } else if (rowBot > wrap.scrollTop + wrap.clientHeight) {
          wrap.scrollTop = rowBot - wrap.clientHeight;
        }
      }
    }
  }
  const ph = document.getElementById('playhead');
  if (ph && currentResult.duration_sec > 0) {
    const pct = Math.max(0, Math.min(100, (t / currentResult.duration_sec) * 100));
    ph.style.left = pct.toFixed(3) + '%';
  }
};

player.addEventListener('timeupdate', () => {
  const t = player.currentTime || 0;
  if (segmentStopAt !== null && t >= segmentStopAt) {
    player.pause();
    segmentStopAt = null;
  }
  updateActiveHighlight(t);
});

const playFrom = (startSec, stopSec = null) => {
  const target = Math.max(0, startSec);
  segmentStopAt = stopSec;
  const go = () => {
    player.currentTime = target;
    player.play().catch(() => {});
  };
  if (player.readyState >= 1) {
    go();
  } else {
    player.addEventListener('loadedmetadata', go, { once: true });
    player.load();
  }
};

const renderLinksAndExports = () => {
  if (!currentResult) return;
  const txt = buildTxt(currentResult.tracks);
  const cue = buildCue(currentResult.tracks, currentResult.input_name);
  document.getElementById('txt_out').textContent = txt;
  document.getElementById('cue_out').textContent = cue;

  clearBlobs();
  const links = document.getElementById('links');
  links.replaceChildren();

  const txtUrl = URL.createObjectURL(new Blob([txt], { type: 'text/plain;charset=utf-8' }));
  const cueUrl = URL.createObjectURL(new Blob([cue], { type: 'text/plain;charset=utf-8' }));
  blobUrls.push(txtUrl, cueUrl);

  const items = [
    [txtUrl, 'Скачать tracklist.txt', 'tracklist.txt'],
    [cueUrl, 'Скачать mix.cue', 'mix.cue'],
    [`/api/jobs/${currentResult.job_id}/download/json`, 'Скачать result.json', ''],
  ];
  if (currentResult.has_zip) {
    items.push([`/api/jobs/${currentResult.job_id}/download/zip`, 'Скачать MP3 (ZIP)', '']);
  }
  for (const [href, label, downloadName] of items) {
    const a = document.createElement('a');
    a.href = href;
    a.textContent = label;
    if (downloadName) a.download = downloadName;
    links.appendChild(a);
  }
};

const renderTimeline = () => {
  const tl = document.getElementById('timeline');
  tl.replaceChildren();
  if (!currentResult || currentResult.duration_sec <= 0) return;
  const dur = currentResult.duration_sec;

  currentResult.tracks.forEach((tr, idx) => {
    const segLen = Math.max(0.5, tr.end_sec - tr.start_sec);
    const bar = document.createElement('div');
    bar.className = 'seg-bar';
    if (idx === activeRowIdx) bar.classList.add('active');
    bar.style.width = ((segLen / dur) * 100).toFixed(4) + '%';
    bar.style.background = SEG_COLORS[idx % SEG_COLORS.length];
    bar.title = `#${String(tr.index).padStart(2, '0')} ${tr.artist} - ${tr.title} (${fmt(tr.start_sec)} — ${fmt(tr.end_sec)})`;
    bar.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const rect = tl.getBoundingClientRect();
      const clickSec = Math.max(0, Math.min(dur, ((ev.clientX - rect.left) / rect.width) * dur));
      const onlySeg = document.getElementById('only_seg').checked;
      playFrom(clickSec, onlySeg ? tr.end_sec : null);
    });
    tl.appendChild(bar);
  });

  const ph = document.createElement('div');
  ph.id = 'playhead';
  ph.className = 'playhead';
  ph.style.left = '0%';
  tl.appendChild(ph);
};

const updateSaveUi = (msg = '', cls = '') => {
  const btn = document.getElementById('btn_save');
  const splitBtn = document.getElementById('btn_split_mp3');
  const plexBtn = document.getElementById('btn_send_plex');
  const st = document.getElementById('save_status');
  if (!btn || !st) return;
  const hasJob = Boolean(currentResult);
  btn.disabled = !hasJob;
  if (splitBtn) splitBtn.disabled = !hasJob;
  if (plexBtn) plexBtn.disabled = !hasJob;
  btn.classList.toggle('dirty', hasUnsavedEdits);
  btn.textContent = hasUnsavedEdits ? 'Сохранить правки *' : 'Сохранить правки';
  st.textContent = msg;
  st.className = 'save-status' + (cls ? ' ' + cls : '');
};

const nudgeStart = (idx, delta) => {
  if (!currentResult || idx <= 0 || idx >= currentResult.tracks.length) return;
  const prevTr = currentResult.tracks[idx - 1];
  const curTr = currentResult.tracks[idx];
  const minStart = prevTr.start_sec + 1.0;
  const maxStart = curTr.end_sec - 1.0;
  const nextVal = Math.max(minStart, Math.min(maxStart, Math.round((curTr.start_sec + delta) * 10) / 10));
  prevTr.end_sec = nextVal;
  curTr.start_sec = nextVal;
  hasUnsavedEdits = true;
  updateSaveUi('Есть несохранённые правки', 'dirty');
  renderTimeline();
  renderTable();
  renderLinksAndExports();
};

const setActionButtonsBusy = (busy) => {
  const disabled = busy || !currentResult;
  for (const id of ['btn_save', 'btn_split_mp3', 'btn_send_plex']) {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  }
};

const saveCurrentEdits = async () => {
  if (!currentResult) return false;
  const resp = await fetch(`/api/jobs/${currentResult.job_id}/save`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      tracks: currentResult.tracks.map((tr) => ({
        index: tr.index,
        start_sec: tr.start_sec,
        end_sec: tr.end_sec,
      })),
    }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(formatErrDetail(data.detail, resp.status));
  if (Array.isArray(data.tracks)) currentResult.tracks = data.tracks;
  hasUnsavedEdits = false;
  renderTimeline();
  renderTable();
  renderLinksAndExports();
  return data;
};

document.getElementById('btn_save').addEventListener('click', async () => {
  if (!currentResult) return;
  setActionButtonsBusy(true);
  updateSaveUi('Сохраняю...', '');
  try {
    const data = await saveCurrentEdits();
    const total = Number((data && data.manual_corrections_count) || 0);
    updateSaveUi(
      total > 0
        ? `Сохранено в result.json / tracklist.txt / mix.cue · ручных миксов: ${total}`
        : 'Сохранено в result.json / tracklist.txt / mix.cue',
      'ok'
    );
    loadMediaList();
  } catch (e) {
    updateSaveUi('Ошибка сохранения: ' + (e.message || String(e)), 'err');
  } finally {
    setActionButtonsBusy(false);
  }
});

document.getElementById('btn_split_mp3').addEventListener('click', async () => {
  if (!currentResult) return;
  setActionButtonsBusy(true);
  try {
    if (hasUnsavedEdits) {
      updateSaveUi('Сохраняю правки перед нарезкой...', '');
      await saveCurrentEdits();
    }
    updateSaveUi('Режу сет на MP3...', '');
    const resp = await fetch(`/api/jobs/${currentResult.job_id}/split-mp3`, { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(formatErrDetail(data.detail, resp.status));
    if (Array.isArray(data.tracks)) currentResult.tracks = data.tracks;
    currentResult.has_zip = Boolean(data.has_zip);
    renderLinksAndExports();
    const note = data.reused ? ' (готовый кэш)' : '';
    updateSaveUi(`Нарезано ${data.track_count} MP3${note} — доступна ссылка «Скачать MP3 (ZIP)»`, 'ok');
  } catch (e) {
    updateSaveUi('Ошибка нарезки MP3: ' + (e.message || String(e)), 'err');
  } finally {
    setActionButtonsBusy(false);
  }
});

document.getElementById('btn_send_plex').addEventListener('click', async () => {
  if (!currentResult) return;
  setActionButtonsBusy(true);
  try {
    if (hasUnsavedEdits) {
      updateSaveUi('Сохраняю правки перед отправкой в Plex...', '');
      await saveCurrentEdits();
    }
    updateSaveUi('Нарезаю MP3, ищу папку сета и обновляю Plex...', '');
    const resp = await fetch(`/api/jobs/${currentResult.job_id}/send-to-plex`, { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(formatErrDetail(data.detail, resp.status));
    if (Array.isArray(data.tracks)) currentResult.tracks = data.tracks;
    currentResult.has_zip = Boolean(data.has_zip);
    renderLinksAndExports();
    const target = data.rel_dir || data.target_dir || '';
    const refNote = data.plex_refreshed ? 'Plex обновлён' : (data.warning || 'требуется скан Plex');
    updateSaveUi(`В Plex добавлено ${data.copied_count} MP3 → ${target} (${refNote})`, data.plex_refreshed ? 'ok' : '');
  } catch (e) {
    updateSaveUi('Ошибка отправки в Plex: ' + (e.message || String(e)), 'err');
  } finally {
    setActionButtonsBusy(false);
  }
});

const fitTableToFiveRows = () => {
  const wrap = document.getElementById('table_wrap');
  if (!wrap) return;
  const rows = wrap.querySelectorAll('#tbody tr');
  if (rows.length <= 5) {
    wrap.style.maxHeight = 'none';
    return;
  }
  const thead = wrap.querySelector('thead');
  let h = thead ? thead.offsetHeight : 0;
  for (let i = 0; i < 5; i++) {
    h += rows[i].offsetHeight;
  }
  if (h < 120) {
    wrap.style.maxHeight = '';
    return;
  }
  wrap.style.maxHeight = (h + 2) + 'px';
};

document.getElementById('nudge_step').addEventListener('change', (ev) => {
  const val = parseFloat(ev.target.value);
  if (Number.isFinite(val) && val > 0) {
    coarseStep = val;
    renderTable();
  }
});

const renderTable = () => {
  const tbody = document.getElementById('tbody');
  tbody.replaceChildren();
  if (!currentResult) return;

  const transitions = currentResult.transitions || [];
  const stepDeltas = [-coarseStep, -0.1, 0.1, coarseStep];
  currentResult.tracks.forEach((tr, idx) => {
    const row = document.createElement('tr');
    if (idx === activeRowIdx) row.classList.add('active-row');

    const tdNum = document.createElement('td');
    tdNum.className = 'num';
    tdNum.textContent = String(tr.index).padStart(2, '0');
    row.appendChild(tdNum);

    const tdPlay = document.createElement('td');
    const playWrap = document.createElement('div');
    playWrap.className = 'nudge';
    playWrap.style.marginTop = '0';
    const bTrack = document.createElement('button');
    bTrack.type = 'button';
    bTrack.className = 'play-btn';
    bTrack.textContent = '▶ Трек';
    bTrack.addEventListener('click', () => {
      const onlySeg = document.getElementById('only_seg').checked;
      playFrom(tr.start_sec, onlySeg ? tr.end_sec : null);
    });
    playWrap.appendChild(bTrack);
    if (idx > 0) {
      const bTrans = document.createElement('button');
      bTrans.type = 'button';
      bTrans.className = 'mini';
      bTrans.textContent = '▶ -8с';
      bTrans.title = 'Прослушать переход за 8 секунд до стыка';
      bTrans.addEventListener('click', () => {
        playFrom(Math.max(0, tr.start_sec - 8), Math.min(currentResult.duration_sec, tr.start_sec + 10));
      });
      playWrap.appendChild(bTrans);
    }
    tdPlay.appendChild(playWrap);
    row.appendChild(tdPlay);

    const tdStart = document.createElement('td');
    const startVal = document.createElement('div');
    startVal.className = 'num';
    startVal.textContent = fmtExact(tr.start_sec);
    tdStart.appendChild(startVal);
    if (idx > 0) {
      const nWrap = document.createElement('div');
      nWrap.className = 'nudge';
      for (const d of stepDeltas) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'mini';
        b.textContent = (d > 0 ? '+' : '') + d;
        b.addEventListener('click', () => nudgeStart(idx, d));
        nWrap.appendChild(b);
      }
      tdStart.appendChild(nWrap);
    }
    row.appendChild(tdStart);

    const tdDur = document.createElement('td');
    tdDur.className = 'num';
    tdDur.textContent = fmtExact(Math.max(0, tr.end_sec - tr.start_sec));
    row.appendChild(tdDur);

    const tdName = document.createElement('td');
    const titleLine = document.createElement('div');
    titleLine.textContent = `${tr.artist} - ${tr.title}`;
    tdName.appendChild(titleLine);
    if (idx > 0 && transitions[idx - 1]) {
      const tx = transitions[idx - 1];
      const d = document.createElement('div');
      d.className = 'diag';
      const beatPart = tx.beat_synced && tx.bpm ? ` | ${tx.bpm} BPM (beat-sync)` : (tx.bpm ? ` | ~${tx.bpm} BPM` : '');
      d.textContent = `bass: ${fmtExact(tx.bass_swap_sec)} | harm: ${fmtExact(tx.harmonic_shift_sec)} | perc: ${fmtExact(tx.perc_peak_sec)}${beatPart}`;
      tdName.appendChild(d);
    }
    row.appendChild(tdName);

    const tdConf = document.createElement('td');
    tdConf.className = 'num';
    tdConf.textContent = `${Math.round((tr.confidence || 0) * 100)}%`;
    row.appendChild(tdConf);

    tbody.appendChild(row);
  });
  fitTableToFiveRows();
};

loadMediaList();

const showAnalysisResult = (data, opts = {}) => {
  const resEl = document.getElementById('result');
  currentResult = data;
  activeRowIdx = -1;
  hasUnsavedEdits = false;
  if (opts.savedLabel) {
    updateSaveUi(`Загружена сохранённая разметка (${opts.savedLabel})`, 'ok');
  } else {
    updateSaveUi('', '');
  }

  const metaParts = [
    `Файл: ${data.input_name}`,
    `Длительность: ${fmt(data.duration_sec)}`,
    `Режим: ${data.mode}`,
    `Профиль: ${data.profile}`,
  ];
  if (data.avg_bpm > 0) metaParts.push(`BPM: ~${data.avg_bpm}`);
  if (data.anchors_found > 0) metaParts.push(`Якорей: ${data.anchors_found}`);
  if (data.shazam_queries > 0) metaParts.push(`Shazam-запросов: ${data.shazam_queries}`);
  if (data.tracklist_source) metaParts.push(`Треклист из папки: ${data.tracklist_source}`);
  document.getElementById('meta').textContent = metaParts.join(' | ');

  if (data.profile) {
    const profSel = document.getElementById('profile');
    if (profSel) profSel.value = data.profile;
  }

  player.src = `/api/jobs/${data.job_id}/audio`;
  document.getElementById('now_label').textContent = 'Плеер готов — нажми ▶ Трек или кликни по таймлайну';

  resEl.classList.remove('hidden');
  renderTimeline();
  renderTable();
  renderLinksAndExports();
};

document.getElementById('form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById('submit');
  const errEl = document.getElementById('err');
  const resEl = document.getElementById('result');
  errEl.textContent = '';
  resEl.classList.add('hidden');
  segmentStopAt = null;
  player.pause();

  const tracklistVal = document.getElementById('tracklist').value.trim();
  const fileInput = document.getElementById('audio');
  const mediaFile = document.getElementById('media_file').value.trim();
  if (fileInput.files.length === 0 && !mediaFile) {
    errEl.textContent = 'Выбери аудиофайл или укажи путь в /media.';
    return;
  }
  if (!tracklistVal && !mediaFile) {
    errEl.textContent = 'Для загруженного файла вставь треклист (по одному треку на строку).';
    return;
  }
  btn.disabled = true;

  try {
    const fd = new FormData();
    if (fileInput.files.length > 0) fd.append('audio', fileInput.files[0]);
    if (mediaFile) fd.append('media_file', mediaFile);
    fd.append('tracklist', tracklistVal);
    fd.append('profile', document.getElementById('profile').value);
    fd.append('use_shazam', String(document.getElementById('use_shazam').checked));
    fd.append('shazam_step', document.getElementById('shazam_step').value || '60');
    fd.append('cut_mp3', String(document.getElementById('cut_mp3').checked));

    const resp = await fetch('/api/analyze', { method: 'POST', body: fd });
    const data = await resp.json();
    if (!resp.ok) throw new Error(formatErrDetail(data.detail, resp.status));

    showAnalysisResult(data);
  } catch (e) {
    errEl.textContent = e.message || String(e);
  } finally {
    btn.disabled = false;
  }
});
</script>
</body>
</html>
"""


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "profiles": sorted(PROFILES.keys())}


@app.get("/api/media")
def list_media(x_splitter_token: str | None = Header(default=None)) -> dict[str, Any]:
    _check_auth(x_splitter_token)
    if not MEDIA_DIR.is_dir():
        return {"files": [], "items": []}
    corrections = _load_manual_corrections()
    files: list[str] = []
    items: list[dict[str, Any]] = []
    for root, dirs, names in os.walk(MEDIA_DIR):
        root_path = Path(root)
        try:
            depth = len(root_path.relative_to(MEDIA_DIR).parts)
        except ValueError:
            continue
        if depth >= 4:
            dirs[:] = []
        dirs.sort()
        sorted_names = sorted(names)
        folder_sidecars = [
            name for name in sorted_names if Path(name).suffix.lower() in TRACKLIST_EXTS
        ]
        try:
            root_rel = root_path.resolve().relative_to(MEDIA_DIR)
        except (OSError, ValueError):
            continue
        for name in sorted_names:
            ext = Path(name).suffix.lower()
            if ext not in ALLOWED_EXTS:
                continue
            rel_path = root_rel / name if root_rel.parts else Path(name)
            rel = rel_path.as_posix()
            sidecars = rank_folder_tracklists(Path(name).stem, folder_sidecars) if folder_sidecars else []
            mc = corrections.get(rel)
            files.append(rel)
            items.append(
                {
                    "file": rel,
                    "has_tracklist": bool(sidecars),
                    "tracklists": sidecars,
                    "is_edited": isinstance(mc, dict),
                    "manual_job_id": str(mc.get("job_id") or "") if isinstance(mc, dict) else "",
                }
            )
            if len(files) >= 5000:
                return {"files": files, "items": items}
    return {"files": files, "items": items}


@app.get("/api/media/tracklist")
def get_media_tracklist(
    file: str = Query(..., min_length=1),
    source: str = Query(default=""),
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    _check_auth(x_splitter_token)
    audio_path = _safe_media_path(file.strip())
    sidecars = _safe_sidecar_candidates(audio_path)
    candidates = [
        {"name": p.name, "kind": p.suffix.lower().lstrip("."), "size": p.stat().st_size}
        for p in sidecars
    ]
    media_rel = audio_path.relative_to(MEDIA_DIR).as_posix()
    mc = _load_manual_corrections().get(media_rel)
    manual_fields = {
        "has_manual_edits": isinstance(mc, dict),
        "manual_job_id": str(mc.get("job_id") or "") if isinstance(mc, dict) else "",
        "manual_updated_at": str(mc.get("updated_at") or "") if isinstance(mc, dict) else "",
        "manual_cues_count": len(mc.get("cues") or []) if isinstance(mc, dict) else 0,
    }
    if not sidecars:
        return JSONResponse(
            {
                "media_file": media_rel,
                "selected": "",
                "content": "",
                "candidates": [],
                **manual_fields,
            }
        )

    chosen = sidecars[0]
    src_name = (source or "").strip()
    if src_name:
        if Path(src_name).name != src_name or Path(src_name).suffix.lower() not in TRACKLIST_EXTS:
            raise HTTPException(status_code=400, detail="Invalid tracklist filename")
        target = (audio_path.parent / src_name).resolve()
        if not target.is_relative_to(MEDIA_DIR) or not target.is_file():
            raise HTTPException(status_code=404, detail="Tracklist file not found in folder")
        chosen = target

    try:
        content = read_sidecar_tracklist(chosen)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return JSONResponse(
        {
            "media_file": media_rel,
            "selected": chosen.name,
            "content": content,
            "candidates": candidates,
            **manual_fields,
        }
    )


@app.get("/api/media/stream")
def stream_media(
    file: str = Query(..., min_length=1),
    range_header: str | None = Header(default=None, alias="Range"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    x_splitter_token: str | None = Header(default=None),
) -> Response:
    _check_auth(x_splitter_token)
    audio_path = _get_or_warm_cached_audio(_safe_media_path(file.strip()))
    return _stream_audio_range(audio_path, range_header, if_none_match=if_none_match)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(_TEST_UI_HTML)


@app.post("/api/window")
def api_window(
    media_file: str = Form(...),
    start_sec: float = Form(...),
    end_sec: float = Form(...),
    profile: str = Form("auto"),
    margin_sec: float = Form(0.0),
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    _check_auth(x_splitter_token)
    audio_path = _safe_media_path(media_file.strip())
    dur = probe_duration_sec(audio_path)
    res = find_exact_transition(
        audio_path,
        start_sec,
        end_sec,
        profile=normalize_profile(profile),
        margin_sec=max(0.0, margin_sec),
        total_duration_sec=dur,
    )
    return JSONResponse(
        {
            "time_sec": res.time_sec,
            "confidence": res.confidence,
            "bass_swap_sec": res.bass_swap_sec,
            "harmonic_shift_sec": res.harmonic_shift_sec,
            "perc_peak_sec": res.perc_peak_sec,
            "bpm": res.bpm,
            "beat_synced": res.beat_synced,
            "profile": res.profile,
            "candidates": [
                {"time_sec": c.time_sec, "score": c.score} for c in res.candidates
            ],
        }
    )


@app.post("/api/analyze")
def api_analyze(
    tracklist: str = Form(""),
    profile: str = Form("auto"),
    use_shazam: bool = Form(False),
    shazam_step: float = Form(60.0),
    cut_mp3: bool = Form(False),
    media_file: str = Form(""),
    audio: UploadFile | None = File(default=None),
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    _check_auth(x_splitter_token)

    job_id = uuid.uuid4().hex[:16]
    job_dir = (JOBS_DIR / job_id).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    uploaded_copy: Path | None = None
    media_rel = ""
    tracklist_source = ""

    try:
        if audio is not None and audio.filename:
            audio_path = _save_upload(audio, job_dir)
            uploaded_copy = audio_path
        elif media_file.strip():
            audio_path = _safe_media_path(media_file.strip())
            media_rel = audio_path.relative_to(MEDIA_DIR).as_posix()
        else:
            raise HTTPException(status_code=400, detail="Provide an audio upload or media_file name")

        tl_text = (tracklist or "").strip()
        if not tl_text and media_rel:
            sidecars = _safe_sidecar_candidates(audio_path)
            if sidecars:
                tl_text = read_sidecar_tracklist(sidecars[0]).strip()
                tracklist_source = sidecars[0].name
        if not tl_text:
            raise HTTPException(
                status_code=400,
                detail="Tracklist is required (paste it or place tracklist.txt / .cue / .lrc next to the mix)",
            )

        tracks_dir = (job_dir / "tracks") if cut_mp3 else None
        t0 = time.monotonic()

        def _log(msg: str) -> None:
            logger.info("[mix-splitter:%s] +%.1fs %s", job_id, time.monotonic() - t0, msg)

        _log(
            f"START file={audio_path.name} profile={normalize_profile(profile)} "
            f"shazam={bool(use_shazam)} cut_mp3={bool(cut_mp3)}"
            + (f" sidecar={tracklist_source}" if tracklist_source else "")
        )
        work_audio_path = _cache_audio_file(audio_path, log_fn=_log) if media_rel else audio_path
        result = analyze_mix(
            work_audio_path,
            tl_text,
            profile=normalize_profile(profile),
            use_shazam=bool(use_shazam),
            shazam_step_sec=max(20.0, min(240.0, float(shazam_step))),
            cut_output_dir=tracks_dir,
            log_fn=_log,
        )
        _log(
            f"DONE mode={result.mode} tracks={len(result.tracks)} "
            f"bpm={result.avg_bpm} shazam_q={result.shazam_queries}"
        )
        (job_dir / "tracklist.txt").write_text(result.tracklist_txt, encoding="utf-8")
        (job_dir / "mix.cue").write_text(result.cue_content, encoding="utf-8")
        payload = result.to_dict()
        payload["job_id"] = job_id
        payload["tracklist_source"] = tracklist_source
        if media_rel:
            payload["media_rel"] = media_rel
        elif uploaded_copy is not None:
            payload["source_file"] = uploaded_copy.name

        has_zip = False
        if tracks_dir is not None and tracks_dir.is_dir():
            zip_path = job_dir / "tracks.zip"
            _build_tracks_zip(tracks_dir, zip_path)
            has_zip = zip_path.exists() and zip_path.stat().st_size > 0
        payload["has_zip"] = has_zip
        (job_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return JSONResponse(payload)
    except HTTPException as exc:
        logger.warning("[mix-splitter:%s] HTTP %s: %s", job_id, exc.status_code, exc.detail)
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception as exc:
        logger.exception("[mix-splitter:%s] ERROR %s: %s", job_id, type(exc).__name__, exc)
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid job_id")
    job_dir = (JOBS_DIR / job_id).resolve()
    if not job_dir.is_relative_to(JOBS_DIR) or not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="Job not found")
    return job_dir


def _resolve_job_result_path(job_id: str) -> tuple[Path, Path]:
    job_dir = _resolve_job_dir(job_id)
    res_path = (job_dir / "result.json").resolve()
    if not res_path.is_relative_to(job_dir) or not res_path.is_file():
        raise HTTPException(status_code=404, detail="Job result not found")
    return job_dir, res_path


def _read_job_audio_meta(job_id: str, res_path: Path) -> tuple[str, str]:
    mtime_ns = res_path.stat().st_mtime_ns
    with _RESULT_META_CACHE_LOCK:
        cached = _RESULT_META_CACHE.get(job_id)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1], cached[2]
    data = json.loads(res_path.read_text(encoding="utf-8"))
    media_rel = str(data.get("media_rel") or "").strip()
    source_file = str(data.get("source_file") or "").strip()
    with _RESULT_META_CACHE_LOCK:
        if len(_RESULT_META_CACHE) >= 128:
            _RESULT_META_CACHE.clear()
        _RESULT_META_CACHE[job_id] = (mtime_ns, media_rel, source_file)
    return media_rel, source_file


@app.get("/api/jobs/{job_id}")
def get_job_result(
    job_id: str,
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    """Return saved result.json for a job so manual edits can be reopened in the UI."""
    _check_auth(x_splitter_token)
    _, res_path = _resolve_job_result_path(job_id)
    return JSONResponse(json.loads(res_path.read_text(encoding="utf-8")))


def _resolve_job_audio_path(job_dir: Path, media_rel: str, source_file: str) -> Path:
    if media_rel:
        return _safe_media_path(media_rel)
    if source_file and Path(source_file).name == source_file:
        audio_path = (job_dir / source_file).resolve()
        if (
            not audio_path.is_relative_to(job_dir)
            or not audio_path.is_file()
            or audio_path.suffix.lower() not in ALLOWED_EXTS
        ):
            raise HTTPException(status_code=404, detail="Uploaded audio not found")
        return audio_path
    raise HTTPException(status_code=404, detail="Audio source unavailable")


@app.get("/api/jobs/{job_id}/audio")
def stream_job_audio(
    job_id: str,
    range_header: str | None = Header(default=None, alias="Range"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    x_splitter_token: str | None = Header(default=None),
) -> Response:
    _check_auth(x_splitter_token)
    job_dir, res_path = _resolve_job_result_path(job_id)
    media_rel, source_file = _read_job_audio_meta(job_id, res_path)
    raw_path = _resolve_job_audio_path(job_dir, media_rel, source_file)
    audio_path = _get_or_warm_cached_audio(raw_path) if media_rel else raw_path
    return _stream_audio_range(audio_path, range_header, if_none_match=if_none_match)


@app.get("/api/jobs/{job_id}/download/{kind}")
def download_job_artifact(
    job_id: str,
    kind: str,
    x_splitter_token: str | None = Header(default=None),
) -> FileResponse:
    _check_auth(x_splitter_token)
    job_dir = _resolve_job_dir(job_id)

    mapping = {
        "txt": ("tracklist.txt", "text/plain; charset=utf-8"),
        "cue": ("mix.cue", "text/plain; charset=utf-8"),
        "json": ("result.json", "application/json"),
        "zip": ("tracks.zip", "application/zip"),
    }
    if kind not in mapping:
        raise HTTPException(status_code=400, detail="Unknown artifact kind")
    filename, media_type = mapping[kind]
    target = (job_dir / filename).resolve()
    if not target.is_relative_to(job_dir) or not target.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    return FileResponse(target, media_type=media_type, filename=filename)


class TrackBoundaryPatch(BaseModel):
    index: int | None = None
    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., ge=0.0)


class SaveJobEditsRequest(BaseModel):
    tracks: list[TrackBoundaryPatch] = Field(..., min_length=1)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_manual_corrections(*, strict: bool = False) -> dict[str, dict[str, Any]]:
    if not MANUAL_CORRECTIONS_PATH.is_file():
        return {}
    try:
        raw = json.loads(MANUAL_CORRECTIONS_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        if strict:
            raise ValueError("manual_corrections.json root is not an object")
        return {}
    except Exception as exc:
        if strict:
            logger.exception("Failed to load manual_corrections.json before write: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="Cannot read existing manual_corrections.json; refusing to overwrite.",
            ) from exc
        logger.warning("Failed to load manual_corrections.json: %s", exc, exc_info=True)
        return {}


@app.post("/api/jobs/{job_id}/save")
def save_job_edits(
    job_id: str,
    body: SaveJobEditsRequest,
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    """Persist manual boundary edits to job artifacts and manual_corrections.json."""
    _check_auth(x_splitter_token)
    job_dir, res_path = _resolve_job_result_path(job_id)

    data = json.loads(res_path.read_text(encoding="utf-8"))
    orig_tracks = data.get("tracks") or []
    if not orig_tracks or len(body.tracks) != len(orig_tracks):
        raise HTTPException(status_code=400, detail="Track count does not match job result")

    dur = float(data.get("duration_sec") or 0.0)
    if dur <= 0.0:
        raise HTTPException(status_code=400, detail="Invalid job duration")

    # Validate monotonic boundaries strictly against server duration and track count.
    starts: list[float] = [0.0]
    for i in range(1, len(body.tracks)):
        val = float(body.tracks[i].start_sec)
        if not math.isfinite(val):
            raise HTTPException(status_code=400, detail="Non-finite timestamp")
        val = round(val, 2)
        if val <= starts[-1] + 0.5 or val >= dur - 0.5:
            raise HTTPException(status_code=400, detail=f"Invalid boundary at track {i + 1}")
        starts.append(val)

    segments: list[SplitSegment] = []
    updated_tracks: list[dict[str, Any]] = []
    for i, orig in enumerate(orig_tracks):
        s_sec = starts[i]
        e_sec = starts[i + 1] if i + 1 < len(starts) else round(dur, 2)
        updated = dict(orig)
        updated["start_sec"] = s_sec
        updated["end_sec"] = e_sec
        updated["source"] = "manual"
        updated_tracks.append(updated)
        segments.append(
            SplitSegment(
                index=int(updated.get("index") or (i + 1)),
                artist=str(updated.get("artist") or "Unknown Artist"),
                title=str(updated.get("title") or "Untitled"),
                start_sec=s_sec,
                end_sec=e_sec,
                confidence=float(updated.get("confidence") or 0.0),
                source="manual",
                output_file=str(updated.get("output_file") or ""),
            )
        )

    audio_name = str(data.get("input_name") or "mix.mp3")
    mix_title = Path(audio_name).stem or "DJ Mix"
    tracklist_txt = format_tracklist_txt(segments)
    cue_content = format_cue_sheet(segments, audio_filename=audio_name, mix_title=mix_title)
    edited_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    data["tracks"] = updated_tracks
    data["tracklist_txt"] = tracklist_txt
    data["cue_content"] = cue_content
    data["manually_edited"] = True
    data["edited_at"] = edited_at

    _atomic_write_text(job_dir / "tracklist.txt", tracklist_txt)
    _atomic_write_text(job_dir / "mix.cue", cue_content)
    _atomic_write_text(res_path, json.dumps(data, ensure_ascii=False, indent=2))

    # Persist manifest-compatible verified cues for future train_pipeline.py runs.
    media_rel = str(data.get("media_rel") or "").strip()
    key = media_rel if media_rel else f"job:{job_id}"
    key_hash = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    tid_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(key).stem).strip("_")[:40] or job_id
    cues = [round(t, 2) for t in starts[1:]]
    entry = {
        "tid": f"manual_{tid_slug}_{key_hash}",
        "job_id": job_id,
        "rel_path": media_rel,
        "container_path": f"{MEDIA_DIR.as_posix().rstrip('/')}/{media_rel}" if media_rel else "",
        "title": mix_title,
        "genres": "",
        "profile": normalize_profile(str(data.get("profile") or "auto")),
        "duration_sec": round(dur, 2),
        "manual": True,
        "match_score": 1.0,
        "r60": 0.0,
        "coverage": 1.0,
        "n_tracks": len(updated_tracks),
        "cues": cues,
        "updated_at": edited_at,
    }
    with _CORRECTIONS_LOCK:
        corrections = _load_manual_corrections(strict=True)
        corrections[key] = entry
        if MANUAL_CORRECTIONS_PATH.is_file():
            try:
                shutil.copy2(
                    MANUAL_CORRECTIONS_PATH,
                    MANUAL_CORRECTIONS_PATH.with_suffix(".json.bak"),
                )
            except OSError as exc:
                logger.warning("Could not create manual_corrections.json.bak: %s", exc)
        _atomic_write_text(
            MANUAL_CORRECTIONS_PATH,
            json.dumps(corrections, ensure_ascii=False, indent=2),
        )
        corrections_count = len(corrections)

    logger.info("[mix-splitter:%s] SAVED manual edits (%d cues) key=%s", job_id, len(cues), key)
    return JSONResponse(
        {
            "saved": True,
            "job_id": job_id,
            "edited_at": edited_at,
            "tracks": updated_tracks,
            "cues": cues,
            "manual_corrections_count": corrections_count,
        }
    )


@app.get("/api/manual-corrections")
def list_manual_corrections(
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    """Export saved manual edits as a train_pipeline.py-compatible manifest list."""
    _check_auth(x_splitter_token)
    corrections = _load_manual_corrections()
    items = list(corrections.values())
    return JSONResponse({"count": len(items), "items": items})


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _build_segments_from_result(data: dict[str, Any]) -> list[SplitSegment]:
    raw_tracks = data.get("tracks") or []
    segments: list[SplitSegment] = []
    for idx, tr in enumerate(raw_tracks, start=1):
        if not isinstance(tr, dict):
            continue
        start_sec = max(0.0, float(tr.get("start_sec") or 0.0))
        end_sec = max(start_sec + 0.5, float(tr.get("end_sec") or (start_sec + 0.5)))
        segments.append(
            SplitSegment(
                index=int(tr.get("index") or idx),
                artist=str(tr.get("artist") or "Unknown Artist"),
                title=str(tr.get("title") or "Untitled"),
                start_sec=start_sec,
                end_sec=end_sec,
                confidence=float(tr.get("confidence") or 0.0),
                source=str(tr.get("source") or "split"),
                output_file=str(tr.get("output_file") or ""),
            )
        )
    if not segments:
        raise HTTPException(status_code=400, detail="No tracks found in job result")
    return segments


def _tracks_cut_signature(segments: list[SplitSegment]) -> str:
    payload = [
        [seg.index, seg.artist, seg.title, round(seg.start_sec, 3), round(seg.end_sec, 3)]
        for seg in segments
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def _build_lrc_content(segments: list[SplitSegment]) -> str:
    lines: list[str] = []
    for seg in segments:
        sec = max(0, int(seg.start_sec))
        lines.append(f"[{sec // 60:02d}:{sec % 60:02d}.00] {seg.index:02d}. {seg.artist} - {seg.title}")
    return ("\n".join(lines) + "\n") if lines else ""


def _norm_match_tokens(text: str) -> set[str]:
    return {tok.lower() for tok in _MATCH_TOKEN_RE.findall(text or "") if len(tok) >= 2}


def _find_plex_set_folder(data: dict[str, Any]) -> Path | None:
    """Locate the existing set album folder inside ``PLEX_SETS_DIR``."""
    if not PLEX_SETS_DIR.is_dir():
        return None
    media_rel = str(data.get("media_rel") or "").strip()
    if media_rel:
        candidate = (PLEX_SETS_DIR / media_rel).resolve()
        if candidate.is_relative_to(PLEX_SETS_DIR):
            folder = candidate.parent if candidate.parent != PLEX_SETS_DIR else None
            if folder is not None and folder.is_dir():
                return folder

    input_name = str(data.get("input_name") or data.get("source_file") or "").strip()
    query_tokens = _norm_match_tokens(Path(input_name).stem)
    if not query_tokens:
        return None
    best_dir: Path | None = None
    best_score = 0.0
    for root, dirs, names in os.walk(PLEX_SETS_DIR):
        root_path = Path(root)
        try:
            depth = len(root_path.relative_to(PLEX_SETS_DIR).parts)
        except ValueError:
            continue
        if depth >= 4:
            dirs[:] = []
        if depth == 0:
            continue
        dirs.sort()
        folder_tokens = _norm_match_tokens(f"{root_path.parent.name} {root_path.name}")
        audio_names = [n for n in names if Path(n).suffix.lower() in ALLOWED_EXTS]
        if not audio_names:
            continue
        for fname in audio_names:
            cand_tokens = folder_tokens | _norm_match_tokens(Path(fname).stem)
            if not cand_tokens:
                continue
            inter = len(query_tokens & cand_tokens)
            score = inter / max(1, min(len(query_tokens), len(cand_tokens)))
            if score > best_score:
                best_score = score
                best_dir = root_path.resolve()
    if best_dir is not None and best_score >= 0.7 and best_dir.is_relative_to(PLEX_SETS_DIR):
        return best_dir
    return None


def _read_album_cover(album_dir: Path) -> tuple[bytes | None, str]:
    for name, mime in _COVER_CANDIDATES:
        candidate = album_dir / name
        if candidate.is_file():
            try:
                raw = candidate.read_bytes()
                if raw:
                    return raw, mime
            except OSError:
                continue
    return None, "image/jpeg"


def _refresh_rclone_and_plex(album_dir: Path) -> tuple[bool, bool, str]:
    rclone_ok = False
    plex_ok = False
    warnings: list[str] = []
    if RCLONE_RC_URL:
        try:
            rel_dir = PLEX_SETS_MOUNT_PATH.strip("/").split("/")[-1] or "sets"
            req = urllib.request.Request(
                f"{RCLONE_RC_URL}/vfs/refresh",
                data=json.dumps({"dir": rel_dir, "recursive": "true"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                rclone_ok = resp.status < 400
                if not rclone_ok:
                    warnings.append(f"rclone HTTP {resp.status}")
        except Exception as exc:
            logger.warning("rclone vfs/refresh failed: %s", exc)
            warnings.append("rclone refresh недоступен")

    if PLEX_URL and PLEX_TOKEN and PLEX_SETS_SECTION_ID:
        params: dict[str, str] = {"X-Plex-Token": PLEX_TOKEN}
        try:
            rel = album_dir.resolve().relative_to(PLEX_SETS_DIR)
            params["path"] = f"{PLEX_SETS_MOUNT_PATH}/{rel.as_posix()}"
        except ValueError:
            pass
        url = (
            f"{PLEX_URL}/library/sections/{PLEX_SETS_SECTION_ID}/refresh?"
            f"{urllib.parse.urlencode(params)}"
        )
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=15.0) as resp:
                plex_ok = resp.status < 400
                if not plex_ok:
                    warnings.append(f"Plex HTTP {resp.status}")
        except Exception as exc:
            logger.warning("Plex refresh failed: %s", exc)
            warnings.append("Plex refresh недоступен")
    else:
        warnings.append("PLEX_URL/PLEX_TOKEN/PLEX_SETS_SECTION_ID не заданы")
    return rclone_ok, plex_ok, "; ".join(warnings)


def _cut_job_to_mp3(job_id: str, *, force: bool = False) -> dict[str, Any]:
    job_dir, res_path = _resolve_job_result_path(job_id)
    with _CUT_LOCK:
        data = json.loads(res_path.read_text(encoding="utf-8"))
        segments = _build_segments_from_result(data)
        sig = _tracks_cut_signature(segments)
        tracks_dir = job_dir / "tracks"
        zip_path = job_dir / "tracks.zip"
        existing_mp3 = sorted(tracks_dir.glob("*.mp3")) if tracks_dir.is_dir() else []
        if (
            not force
            and data.get("tracks_cut_sig") == sig
            and len(existing_mp3) == len(segments)
            and zip_path.is_file()
            and zip_path.stat().st_size > 0
        ):
            return {
                "ok": True,
                "job_id": job_id,
                "track_count": len(existing_mp3),
                "mp3_files": [p.name for p in existing_mp3],
                "zip_bytes": zip_path.stat().st_size,
                "has_zip": True,
                "reused": True,
                "tracks": data.get("tracks") or [],
            }

        media_rel = str(data.get("media_rel") or "").strip()
        source_file = str(data.get("source_file") or "").strip()
        raw_audio = _resolve_job_audio_path(job_dir, media_rel, source_file)
        work_audio = _cache_audio_file(raw_audio) if media_rel else raw_audio
        audio_name = str(data.get("input_name") or raw_audio.name)
        mix_title = Path(audio_name).stem or "DJ Mix"

        tmp_tracks_dir = job_dir / f".tracks_tmp_{uuid.uuid4().hex[:8]}"
        try:
            cut_segs = cut_tracks(
                work_audio,
                segments,
                tmp_tracks_dir,
                mix_title=mix_title,
                stream_copy=True,
                force_mp3=True,
            )
            if tracks_dir.exists():
                shutil.rmtree(tracks_dir, ignore_errors=True)
            os.replace(tmp_tracks_dir, tracks_dir)
        except Exception:
            shutil.rmtree(tmp_tracks_dir, ignore_errors=True)
            raise

        _build_tracks_zip(tracks_dir, zip_path)
        has_zip = zip_path.is_file() and zip_path.stat().st_size > 0
        updated_tracks: list[dict[str, Any]] = []
        raw_tracks = data.get("tracks") or []
        for idx, seg in enumerate(cut_segs):
            base = dict(raw_tracks[idx]) if idx < len(raw_tracks) and isinstance(raw_tracks[idx], dict) else {}
            base["output_file"] = seg.output_file
            updated_tracks.append(base)
        data["tracks"] = updated_tracks
        data["has_zip"] = has_zip
        data["tracks_cut_sig"] = sig
        _atomic_write_text(res_path, json.dumps(data, ensure_ascii=False, indent=2))
        mp3_files = sorted(p.name for p in tracks_dir.glob("*.mp3"))
        logger.info("[mix-splitter:%s] CUT %d MP3 tracks", job_id, len(mp3_files))
        return {
            "ok": True,
            "job_id": job_id,
            "track_count": len(mp3_files),
            "mp3_files": mp3_files,
            "zip_bytes": zip_path.stat().st_size if has_zip else 0,
            "has_zip": has_zip,
            "reused": False,
            "tracks": updated_tracks,
        }


def _publish_cut_mp3_to_plex(job_id: str) -> dict[str, Any]:
    job_dir, res_path = _resolve_job_result_path(job_id)
    data = json.loads(res_path.read_text(encoding="utf-8"))
    album_dir = _find_plex_set_folder(data)
    if album_dir is None:
        raise HTTPException(
            status_code=404,
            detail="Папка сета не найдена в библиотеке Plex (/media). Откройте сет из /media или проверьте MIX_MEDIA_DIR.",
        )

    cut_res = _cut_job_to_mp3(job_id, force=False)
    data = json.loads(res_path.read_text(encoding="utf-8"))
    segments = _build_segments_from_result(data)
    tracks_dir = job_dir / "tracks"
    total = len(segments)
    album_title = album_dir.name
    album_artist = album_dir.parent.name if album_dir.parent != PLEX_SETS_DIR else "Various Artists"
    cover_bytes, cover_mime = _read_album_cover(album_dir)

    copied_names: list[str] = []
    try:
        for seg in segments:
            src_name = seg.output_file
            if not src_name or Path(src_name).name != src_name:
                continue
            src = (tracks_dir / src_name).resolve()
            if not src.is_relative_to(tracks_dir) or not src.is_file():
                continue
            dst = (album_dir / src_name).resolve()
            if not dst.is_relative_to(album_dir):
                continue
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(album_dir))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                _write_cut_id3_tags(
                    tmp_path,
                    seg,
                    album_title,
                    total,
                    album_artist=album_artist,
                    cover_bytes=cover_bytes,
                    cover_mime=cover_mime,
                )
                os.replace(tmp_path, dst)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            copied_names.append(dst.name)

        audio_name = str(data.get("input_name") or "mix.mp3")
        txt_text = format_tracklist_txt(segments)
        cue_text = format_cue_sheet(segments, audio_filename=audio_name, mix_title=album_title)
        lrc_text = _build_lrc_content(segments)
        _atomic_write_text(album_dir / "tracklist.txt", txt_text)
        _atomic_write_text(album_dir / "mix.cue", cue_text)
        if lrc_text:
            _atomic_write_text(album_dir / f"{Path(audio_name).stem}.lrc", lrc_text)
    except OSError as exc:
        logger.warning("[mix-splitter:%s] Failed writing to Plex dir %s: %s", job_id, album_dir, exc)
        raise HTTPException(
            status_code=409,
            detail=f"Нет прав на запись в папку сета ({album_dir}). Убедитесь, что /media примонтирован как :rw,rslave.",
        ) from exc

    if not copied_names:
        raise HTTPException(status_code=500, detail="Не удалось подготовить нарезанные MP3-файлы.")

    rclone_ok, plex_ok, warning = _refresh_rclone_and_plex(album_dir)
    try:
        rel_dir = album_dir.resolve().relative_to(PLEX_SETS_DIR).as_posix()
    except ValueError:
        rel_dir = album_dir.name
    published_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    data["plex_published_at"] = published_at
    data["plex_target_dir"] = str(album_dir)
    data["plex_files_count"] = len(copied_names)
    data["plex_refreshed"] = plex_ok
    _atomic_write_text(res_path, json.dumps(data, ensure_ascii=False, indent=2))
    logger.info(
        "[mix-splitter:%s] PUBLISHED %d MP3 tracks to Plex dir=%s rclone=%s plex=%s",
        job_id,
        len(copied_names),
        rel_dir,
        rclone_ok,
        plex_ok,
    )
    return {
        "ok": True,
        "job_id": job_id,
        "target_dir": str(album_dir),
        "rel_dir": rel_dir,
        "copied_count": len(copied_names),
        "files": copied_names,
        "rclone_refreshed": rclone_ok,
        "plex_refreshed": plex_ok,
        "warning": warning,
        "reused_cut": cut_res["reused"],
        "has_zip": cut_res["has_zip"],
        "tracks": cut_res["tracks"],
    }


@app.post("/api/jobs/{job_id}/split-mp3")
def split_job_mp3(
    job_id: str,
    force: bool = Query(default=False),
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    """Slice a job's mix into MP3 tracks using the latest saved boundaries and build tracks.zip."""
    _check_auth(x_splitter_token)
    try:
        return JSONResponse(_cut_job_to_mp3(job_id, force=force))
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[mix-splitter:%s] split-mp3 failed: %s", job_id, exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/send-to-plex")
def send_job_to_plex(
    job_id: str,
    x_splitter_token: str | None = Header(default=None),
) -> JSONResponse:
    """Cut the job into MP3s, find the set's Plex album folder, add tracks + sidecars, and refresh Plex."""
    _check_auth(x_splitter_token)
    try:
        return JSONResponse(_publish_cut_mp3_to_plex(job_id))
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[mix-splitter:%s] send-to-plex failed: %s", job_id, exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

