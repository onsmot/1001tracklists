"""Background cue-point analyzer endpoints for the drag-and-drop cue editor.

Supports two execution paths without shell interpolation:
1. Reuse cached/scraped timecodes directly when >= 2 valid cues already exist.
2. Download audio via ``download_and_prepare_audio`` and run ``analyze_librosa.py``
   either in-env (when ``librosa`` is installed) or via the isolated
   ``setcast-splitter:arm64`` Docker image (when Docker CLI + socket are available).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from backend.core import MediaSource, utc_now_iso
from backend.modules.audio import (
    download_and_prepare_audio,
    search_external_media_sources,
)
from backend.modules.catalog import assert_safe_tracklist_url
from backend.modules.pipeline import compute_cue_status

from .state import SetCastServerState, parse_tracks_from_payload

logger = logging.getLogger("api.cue_editor")

SAFE_JOB_ID_RE = re.compile(r"^cue-[a-f0-9]{12}$")
_TRACKLIST_ID_RE = re.compile(r"/tracklist/([a-z0-9]+)", re.I)
_SHORT_ID_RE = re.compile(r"^https?://1001\.tl/([a-z0-9]+)", re.I)
_SAFE_IMAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$")
_SAFE_TID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,80}$")
_MAX_JOBS_IN_MEMORY = 50
_MAX_CACHED_AUDIO_FILES = 3
_MAX_HISTORY_ENTRIES = 40
_MEDIA_TOKEN_TTL_SECONDS = 7200
_ACTIVE_STATUSES = ("queued", "scraping", "downloading", "analyzing", "saving")
_history_lock = threading.Lock()


def _resolve_audio_cache_dir() -> Path:
    data_dir = Path(os.environ.get("DATA_DIR") or "/app/data").resolve()
    return (data_dir / "cue_audio").resolve()


def _resolve_history_file() -> Path:
    return _resolve_audio_cache_dir() / "history.json"


def _load_history_entries() -> list[dict[str, Any]]:
    history_file = _resolve_history_file()
    if not history_file.is_file():
        return []
    try:
        raw = json.loads(history_file.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [e for e in raw if isinstance(e, dict) and e.get("tracklistId")]
    except Exception as exc:
        logger.warning("Failed to read cue analysis history: %s", exc)
    return []


def _save_history_entries(entries: list[dict[str, Any]]) -> None:
    cache_dir = _resolve_audio_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    history_file = _resolve_history_file()
    tmp_file = cache_dir / "history.json.tmp"
    trimmed = entries[:_MAX_HISTORY_ENTRIES]
    tmp_file.write_text(
        json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp_file.replace(history_file)


def _record_analysis_history(
    *,
    tracklist_id: str,
    url: str,
    title: str,
    performer: str,
    mode: str,
    track_count: int,
    duration_seconds: int | None,
    cue_status: str,
) -> None:
    if not _SAFE_TID_RE.match(tracklist_id):
        return
    now = utc_now_iso()
    entry = {
        "tracklistId": tracklist_id,
        "url": url,
        "title": title or tracklist_id,
        "performer": performer,
        "mode": mode,
        "trackCount": max(0, int(track_count)),
        "durationSeconds": (
            int(round(duration_seconds))
            if isinstance(duration_seconds, (int, float)) and duration_seconds > 0
            else None
        ),
        "cueStatus": cue_status,
        "updatedAt": now,
    }
    with _history_lock:
        existing = [
            e
            for e in _load_history_entries()
            if str(e.get("tracklistId") or "") != tracklist_id
        ]
        existing.insert(0, entry)
        _save_history_entries(existing)


def _signing_key(state: SetCastServerState) -> bytes:
    secret = (state.admin_secret or state.media_signing_secret).encode("utf-8")
    return secret


def mint_cue_audio_token(state: SetCastServerState, tracklist_id: str) -> str:
    exp = int(time.time()) + _MEDIA_TOKEN_TTL_SECONDS
    payload = f"{tracklist_id}:{exp}".encode("utf-8")
    sig = hmac.new(_signing_key(state), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_cue_audio_token(
    state: SetCastServerState, tracklist_id: str, token: str
) -> bool:
    if not token or not _SAFE_TID_RE.match(tracklist_id):
        return False
    parts = token.split(".", 1)
    if len(parts) != 2 or not parts[0].isdigit():
        return False
    exp = int(parts[0])
    if exp < int(time.time()):
        return False
    payload = f"{tracklist_id}:{exp}".encode("utf-8")
    expected = hmac.new(_signing_key(state), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts[1], expected)


def resolve_cached_audio_path(tracklist_id: str) -> Path | None:
    if not _SAFE_TID_RE.match(tracklist_id):
        return None
    cache_dir = _resolve_audio_cache_dir()
    if not cache_dir.exists():
        return None
    for ext in (".mp3", ".m4a"):
        candidate = (cache_dir / f"{tracklist_id}{ext}").resolve()
        if candidate.parent == cache_dir and candidate.is_file():
            return candidate
    return None


def _prune_audio_cache(cache_dir: Path, keep_id: str) -> None:
    if not cache_dir.exists():
        return
    audio_files = [
        p
        for p in cache_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".mp3", ".m4a")
    ]
    if len(audio_files) <= _MAX_CACHED_AUDIO_FILES:
        return
    audio_files.sort(key=lambda p: p.stat().st_mtime)
    to_drop = len(audio_files) - _MAX_CACHED_AUDIO_FILES
    for p in audio_files:
        if to_drop <= 0:
            break
        if p.stem == keep_id:
            continue
        p.unlink(missing_ok=True)
        (cache_dir / f"{p.stem}.peaks.json").unlink(missing_ok=True)
        to_drop -= 1


def _extract_tracklist_id(url: str) -> str:
    m = _TRACKLIST_ID_RE.search(url) or _SHORT_ID_RE.search(url)
    if m:
        return m.group(1)
    return ""


def _count_valid_cues(raw_tracks: list[dict[str, Any]]) -> int:
    count = 0
    for t in raw_tracks:
        if not isinstance(t, dict):
            continue
        sec = t.get("cueSeconds")
        if isinstance(sec, (int, float)) and sec > 0:
            count += 1
            continue
        fmt = str(t.get("cueFormatted") or "").strip()
        if fmt and fmt != "00:00":
            count += 1
    return count


def _resolve_work_base_dir() -> Path:
    configured = (os.environ.get("SPLITTER_WORK_DIR") or "").strip()
    if configured:
        return Path(configured).resolve()
    return Path("/tmp/plex_split_jobs").resolve()


def _resolve_splitter_image() -> str:
    raw = (os.environ.get("SPLITTER_IMAGE") or "setcast-splitter:arm64").strip()
    if not _SAFE_IMAGE_RE.match(raw):
        return "setcast-splitter:arm64"
    return raw


def _librosa_installed() -> bool:
    try:
        import librosa  # noqa: F401

        return True
    except Exception:
        return False


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    return Path("/var/run/docker.sock").exists()


def _set_job(state: SetCastServerState, job_id: str, **updates: Any) -> dict[str, Any]:
    with state.cue_analysis_lock:
        job = state.cue_analysis_jobs.get(job_id)
        if job is None:
            return {}
        job.update(updates)
        job["updatedAt"] = utc_now_iso()
        return dict(job)


def _prune_old_jobs(state: SetCastServerState) -> None:
    if len(state.cue_analysis_jobs) <= _MAX_JOBS_IN_MEMORY:
        return
    ordered = sorted(
        state.cue_analysis_jobs.items(),
        key=lambda kv: str(kv[1].get("createdAt") or ""),
    )
    to_remove = len(ordered) - _MAX_JOBS_IN_MEMORY
    for jid, data in ordered:
        if to_remove <= 0:
            break
        if data.get("status") not in _ACTIVE_STATUSES:
            state.cue_analysis_jobs.pop(jid, None)
            to_remove -= 1


def _probe_audio_duration(audio_path: Path) -> int | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            val = float(res.stdout.strip())
            if val > 0:
                return int(round(val))
    except Exception:
        return None
    return None


def _run_librosa_analysis(
    job_dir: Path,
    base_dir: Path,
    job_id: str,
    audio_path: Path,
    meta_path: Path,
    out_meta_path: Path,
    cover_path: Path | None,
) -> tuple[bool, str]:
    repo_root = Path(__file__).resolve().parents[2]
    local_script = repo_root / "services" / "plex_export" / "analyze_librosa.py"

    if _librosa_installed() and local_script.exists():
        cmd = [
            sys.executable,
            str(local_script),
            "--metadata-json",
            str(meta_path),
            "--audio",
            str(audio_path),
            "--out-metadata",
            str(out_meta_path),
        ]
        if cover_path and cover_path.exists():
            cmd.extend(["--cover", str(cover_path)])
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            return False, f"Ошибка librosa (код {proc.returncode}): {tail}"
        return True, ""

    if _docker_available():
        image = _resolve_splitter_image()
        host_base = (os.environ.get("SPLITTER_HOST_DIR") or "").strip()
        if host_base:
            mount_src = str(Path(host_base).resolve() / job_id)
        else:
            if not job_dir.resolve().is_relative_to(base_dir.resolve()):
                return False, "Некорректный путь рабочей папки анализатора."
            mount_src = str(job_dir.resolve())

        script_in_container = "/work/analyze_librosa.py"
        export_script = repo_root / "services" / "plex_export" / "export_one_set.py"
        if local_script.exists() and export_script.exists():
            shutil.copyfile(local_script, job_dir / "analyze_librosa.py")
            shutil.copyfile(export_script, job_dir / "export_one_set.py")
            script_in_container = "/data/analyze_librosa.py"

        cmd = [
            "docker",
            "run",
            "--rm",
            "--cpus=1.0",
            "--memory=3g",
            "--cpu-shares=256",
            "-v",
            f"{mount_src}:/data",
            image,
            "nice",
            "-n",
            "19",
            "python",
            script_in_container,
            "--metadata-json",
            "/data/metadata.json",
            "--audio",
            f"/data/{audio_path.name}",
            "--out-metadata",
            "/data/analyzed.json",
        ]
        if cover_path and cover_path.exists():
            cmd.extend(["--cover", f"/data/{cover_path.name}"])

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=2400,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            return False, f"Ошибка контейнера анализатора (код {proc.returncode}): {tail}"
        return True, ""

    return (
        False,
        "Автоанализ librosa недоступен в этом контейнере: подключите Docker socket "
        "и SPLITTER_WORK_DIR/SPLITTER_HOST_DIR или установите librosa.",
    )


def _run_analysis_worker(
    state: SetCastServerState,
    job_id: str,
    safe_url: str,
    tracklist_id: str,
    force_scrape: bool,
    force_analyze: bool,
    fallback_tracks: list[dict[str, Any]],
) -> None:
    base_dir = _resolve_work_base_dir()
    job_dir = (base_dir / job_id).resolve()
    if job_dir.parent != base_dir.resolve():
        _set_job(state, job_id, status="failed", error="Некорректный каталог задачи.")
        return

    dl_dir = job_dir / "work"
    try:
        _set_job(
            state,
            job_id,
            status="scraping",
            progressText="Получаем метаданные и треклист...",
        )

        metadata: dict[str, Any] | None = None
        if not force_scrape and tracklist_id:
            cached = state.store.get_cached_tracklist_details(tracklist_id)
            if cached is not None:
                metadata = cached.to_dict()

        if metadata is None or not (metadata.get("tracks") or []):
            try:
                with state.scraper.role_scope("manual"):
                    details = state.scraper.fetch_tracklist_details(
                        safe_url, force_refresh=force_scrape
                    )
                state.store.save_tracklist_details(details)
                metadata = details.to_dict()
            except Exception as scrape_exc:
                if fallback_tracks:
                    metadata = {
                        "id": tracklist_id,
                        "url": safe_url,
                        "title": tracklist_id,
                        "performer": "",
                        "tracks": fallback_tracks,
                        "mediaSources": [],
                    }
                else:
                    raise RuntimeError(
                        f"Не удалось получить треклист с 1001Tracklists: {scrape_exc}"
                    ) from scrape_exc

        assert metadata is not None
        raw_tracks = metadata.get("tracks") or []
        if not raw_tracks and fallback_tracks:
            raw_tracks = fallback_tracks
            metadata["tracks"] = raw_tracks

        if not raw_tracks:
            raise RuntimeError("В треклисте нет ни одного трека для расстановки таймкодов.")

        resolved_tid = str(metadata.get("id") or tracklist_id).strip()
        title = str(metadata.get("title") or resolved_tid).strip()
        performer = str(metadata.get("performer") or "").strip()

        _set_job(state, job_id, tracklistId=resolved_tid, title=title, performer=performer)

        # Short-circuit if valid timecodes already exist and caller didn't force librosa.
        if not force_analyze and _count_valid_cues(raw_tracks) >= 2:
            parsed = parse_tracks_from_payload(raw_tracks)
            cue_status = compute_cue_status(parsed)
            state.store.save_cue_points(
                tracklist_id=resolved_tid,
                tracks=parsed,
                cue_status=cue_status,
                source="tracklist_cues",
                audio_url=None,
                updated_by="cue-editor",
            )
            _record_analysis_history(
                tracklist_id=resolved_tid,
                url=safe_url,
                title=title,
                performer=performer,
                mode="tracklist_cues",
                track_count=len(parsed),
                duration_seconds=None,
                cue_status=cue_status,
            )
            _set_job(
                state,
                job_id,
                status="completed",
                mode="tracklist_cues",
                progressText="Готово: использованы таймкоды из треклиста.",
                tracks=[t.to_dict() for t in parsed],
                cueStatus=cue_status,
            )
            return

        # Pre-check analyzer availability before spending bandwidth downloading audio.
        if not _librosa_installed() and not _docker_available():
            raise RuntimeError(
                "Автоанализ librosa недоступен в этом контейнере: подключите Docker socket "
                "(и SPLITTER_WORK_DIR / SPLITTER_HOST_DIR) в docker-compose.yml либо используйте "
                "локальную команду анализа на VPS."
            )

        _set_job(
            state,
            job_id,
            status="downloading",
            progressText="Ищем и скачиваем аудио сета...",
        )
        raw_sources = metadata.get("mediaSources") or []
        media_sources = [
            MediaSource.from_dict(s) for s in raw_sources if isinstance(s, dict)
        ]
        if not any(s.downloadable for s in media_sources):
            found = search_external_media_sources(
                title=title,
                performer=performer,
                date=str(metadata.get("date") or ""),
                duration=str(metadata.get("duration") or ""),
                proxy_url=state.scraper.proxy_url,
                existing_urls={s.url for s in media_sources},
                min_score=35.0,
                max_results=5,
            )
            media_sources.extend(found)
            metadata["mediaSources"] = [s.to_dict() for s in media_sources]

        if not any(s.downloadable for s in media_sources):
            raise RuntimeError("Не найден скачиваемый аудиоисточник для этого сета.")

        job_dir.mkdir(parents=True, exist_ok=True)
        dl_dir.mkdir(parents=True, exist_ok=True)

        data_dir = Path(os.environ.get("DATA_DIR") or "/app/data")
        yt_cookies = data_dir / "youtube-cookies.txt"
        mc_cookies = data_dir / "mixcloud-cookies.txt"

        result = download_and_prepare_audio(
            job_id=f"cue_{resolved_tid}",
            media_sources=media_sources,
            audio_format="mp3",
            title=title,
            performer=performer or "Various Artists",
            album=str(metadata.get("setTitle") or title),
            genre=str(metadata.get("genres") or "Electronic"),
            date=str(metadata.get("date") or ""),
            artwork_url=str(metadata.get("artworkUrl") or ""),
            allow_large_mtproto=True,
            youtube_cookies_path=str(yt_cookies) if yt_cookies.exists() else None,
            mixcloud_cookies_path=str(mc_cookies) if mc_cookies.exists() else None,
            proxy_url=state.scraper.proxy_url,
            data_dir=dl_dir,
            on_stage=lambda stage, msg: _set_job(
                state, job_id, progressText=f"[{stage}] {msg}"
            ),
        )

        src_audio = Path(result.audio_paths[0])
        audio_path = job_dir / f"source{src_audio.suffix.lower() or '.mp3'}"
        shutil.move(str(src_audio), str(audio_path))
        cover_path: Path | None = None
        if result.cover_hq_path and Path(result.cover_hq_path).exists():
            cover_path = job_dir / "cover.jpg"
            shutil.copyfile(result.cover_hq_path, cover_path)
        shutil.rmtree(dl_dir, ignore_errors=True)

        duration_seconds = _probe_audio_duration(audio_path)

        meta_path = job_dir / "metadata.json"
        out_meta_path = job_dir / "analyzed.json"
        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        _set_job(
            state,
            job_id,
            status="analyzing",
            progressText="Анализ аудио (MFCC + Chroma CQT + суб-бас)...",
            durationSeconds=duration_seconds,
        )

        ok, err_msg = _run_librosa_analysis(
            job_dir=job_dir,
            base_dir=base_dir,
            job_id=job_id,
            audio_path=audio_path,
            meta_path=meta_path,
            out_meta_path=out_meta_path,
            cover_path=cover_path,
        )
        if not ok or not out_meta_path.exists():
            raise RuntimeError(err_msg or "Анализатор не вернул файл analyzed.json.")

        _set_job(
            state,
            job_id,
            status="saving",
            progressText="Сохраняем таймкоды в SQLite...",
        )
        analyzed = json.loads(out_meta_path.read_text(encoding="utf-8"))
        parsed_tracks = parse_tracks_from_payload(analyzed.get("tracks"))
        if not parsed_tracks:
            raise RuntimeError("Анализатор вернул пустой список треков.")

        analyzed_duration = analyzed.get("durationSeconds")
        if isinstance(analyzed_duration, (int, float)) and analyzed_duration > 0:
            duration_seconds = int(round(analyzed_duration))

        # Keep a bounded cache of analyzed audio + compact waveform peaks for browser scrubbing.
        raw_peaks = analyzed.get("waveformPeaks")
        peaks_list = (
            [float(p) for p in raw_peaks[:512] if isinstance(p, (int, float))]
            if isinstance(raw_peaks, list)
            else []
        )
        if _SAFE_TID_RE.match(resolved_tid) and audio_path.exists():
            cache_dir = _resolve_audio_cache_dir()
            cache_dir.mkdir(parents=True, exist_ok=True)
            ext = ".m4a" if audio_path.suffix.lower() == ".m4a" else ".mp3"
            cached_audio = (cache_dir / f"{resolved_tid}{ext}").resolve()
            if cached_audio.parent == cache_dir:
                shutil.copyfile(audio_path, cached_audio)
                peaks_file = cache_dir / f"{resolved_tid}.peaks.json"
                peaks_file.write_text(
                    json.dumps(
                        {
                            "peaks": peaks_list,
                            "durationSeconds": duration_seconds,
                        }
                    ),
                    encoding="utf-8",
                )
                _prune_audio_cache(cache_dir, keep_id=resolved_tid)

        cue_status = compute_cue_status(parsed_tracks)
        state.store.save_cue_points(
            tracklist_id=resolved_tid,
            tracks=parsed_tracks,
            cue_status=cue_status,
            source="librosa",
            audio_url=None,
            updated_by="librosa-analyzer",
        )
        _record_analysis_history(
            tracklist_id=resolved_tid,
            url=safe_url,
            title=title,
            performer=performer,
            mode="librosa",
            track_count=len(parsed_tracks),
            duration_seconds=duration_seconds,
            cue_status=cue_status,
        )

        _set_job(
            state,
            job_id,
            status="completed",
            mode="librosa",
            progressText=f"Готово: найдено {len(parsed_tracks)} треков (librosa).",
            tracks=[t.to_dict() for t in parsed_tracks],
            cueStatus=cue_status,
            durationSeconds=duration_seconds,
            hasAudio=resolve_cached_audio_path(resolved_tid) is not None,
        )
    except Exception as exc:
        logger.warning("Cue analysis failed job=%s: %s", job_id, exc)
        _set_job(
            state,
            job_id,
            status="failed",
            error=str(exc),
            progressText="Ошибка анализа",
        )
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)
        shutil.rmtree(job_dir, ignore_errors=True)


def handle_start_cue_analysis(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Start a background cue-point analysis job for a 1001Tracklists URL."""
    raw_url = str(body.get("url") or "").strip()
    try:
        safe_url = assert_safe_tracklist_url(raw_url)
    except ValueError as exc:
        return 400, {"error": str(exc)}

    tracklist_id = str(body.get("tracklistId") or "").strip() or _extract_tracklist_id(
        safe_url
    )
    if not tracklist_id:
        return 400, {"error": "Не удалось извлечь ID треклиста из ссылки."}

    force_scrape = bool(body.get("forceScrape", False))
    force_analyze = bool(body.get("forceAnalyze", False))
    raw_fallback = body.get("tracks")
    fallback_tracks = (
        [t for t in raw_fallback if isinstance(t, dict)]
        if isinstance(raw_fallback, list)
        else []
    )

    with state.cue_analysis_lock:
        for existing in state.cue_analysis_jobs.values():
            if existing.get("status") in _ACTIVE_STATUSES:
                return (
                    409,
                    {
                        "error": "Сейчас уже выполняется анализ другого сета. Дождитесь завершения.",
                        "activeJobId": existing["id"],
                        "job": dict(existing),
                    },
                )

        job_id = f"cue-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        job: dict[str, Any] = {
            "id": job_id,
            "tracklistId": tracklist_id,
            "url": safe_url,
            "title": "",
            "performer": "",
            "status": "queued",
            "mode": None,
            "progressText": "Задача поставлена в очередь...",
            "error": None,
            "tracks": None,
            "cueStatus": None,
            "durationSeconds": None,
            "createdAt": now,
            "updatedAt": now,
        }
        state.cue_analysis_jobs[job_id] = job
        _prune_old_jobs(state)

    thread = threading.Thread(
        target=_run_analysis_worker,
        args=(
            state,
            job_id,
            safe_url,
            tracklist_id,
            force_scrape,
            force_analyze,
            fallback_tracks,
        ),
        daemon=True,
        name=f"cue-analyzer-{job_id}",
    )
    thread.start()
    return 202, {"job": dict(job)}


def handle_get_cue_analysis_job(
    state: SetCastServerState, job_id: str
) -> tuple[int, dict[str, Any]]:
    """Return status and result (when completed) for a cue analysis job."""
    clean_id = (job_id or "").strip()
    if not SAFE_JOB_ID_RE.match(clean_id):
        return 400, {"error": "Invalid analysis job ID"}
    with state.cue_analysis_lock:
        job = state.cue_analysis_jobs.get(clean_id)
        if job is None:
            return 404, {"error": "Analysis job not found"}
        return 200, {"job": dict(job)}


def handle_get_cue_media(
    state: SetCastServerState, tracklist_id: str
) -> tuple[int, dict[str, Any]]:
    """Return signed audio stream URL and precomputed waveform peaks when cached."""
    clean_id = (tracklist_id or "").strip()
    if not _SAFE_TID_RE.match(clean_id):
        return 400, {"error": "Invalid tracklist ID"}
    audio_path = resolve_cached_audio_path(clean_id)
    if audio_path is None:
        return 200, {
            "hasAudio": False,
            "audioUrl": None,
            "peaks": None,
            "durationSeconds": None,
        }
    token = mint_cue_audio_token(state, clean_id)
    audio_url = (
        f"/api/cue-editor/audio/{urllib.parse.quote(clean_id)}"
        f"?token={urllib.parse.quote(token)}"
    )
    peaks: list[float] | None = None
    duration_seconds: int | None = None
    peaks_file = _resolve_audio_cache_dir() / f"{clean_id}.peaks.json"
    if peaks_file.is_file():
        try:
            meta = json.loads(peaks_file.read_text(encoding="utf-8"))
            if isinstance(meta.get("peaks"), list):
                peaks = [
                    float(p) for p in meta["peaks"][:512] if isinstance(p, (int, float))
                ]
            if isinstance(meta.get("durationSeconds"), (int, float)):
                duration_seconds = int(round(meta["durationSeconds"]))
        except Exception:
            peaks = None
    return 200, {
        "hasAudio": True,
        "audioUrl": audio_url,
        "peaks": peaks,
        "durationSeconds": duration_seconds,
    }


def _read_cached_duration(tracklist_id: str) -> int | None:
    peaks_file = _resolve_audio_cache_dir() / f"{tracklist_id}.peaks.json"
    if not peaks_file.is_file():
        return None
    try:
        meta = json.loads(peaks_file.read_text(encoding="utf-8"))
        dur = meta.get("durationSeconds")
        if isinstance(dur, (int, float)) and dur > 0:
            return int(round(dur))
    except Exception:
        return None
    return None


def handle_list_cue_analysis_history(
    state: SetCastServerState,
) -> tuple[int, dict[str, Any]]:
    """Return merged history of previous cue analyses and saved cue edits."""
    merged: dict[str, dict[str, Any]] = {}

    with _history_lock:
        file_entries = _load_history_entries()

    for entry in file_entries:
        tid = str(entry.get("tracklistId") or "").strip()
        if not tid or not _SAFE_TID_RE.match(tid):
            continue
        merged[tid] = {
            "tracklistId": tid,
            "url": str(entry.get("url") or ""),
            "title": str(entry.get("title") or tid),
            "performer": str(entry.get("performer") or ""),
            "mode": str(entry.get("mode") or "librosa"),
            "trackCount": int(entry.get("trackCount") or 0),
            "durationSeconds": entry.get("durationSeconds"),
            "cueStatus": str(entry.get("cueStatus") or "none"),
            "updatedAt": str(entry.get("updatedAt") or ""),
            "hasAudio": resolve_cached_audio_path(tid) is not None,
        }

    # Include any previously saved cue_points rows (e.g. analyzed before history.json existed).
    list_fn = getattr(state.store, "list_cue_points", None)
    if callable(list_fn):
        for row in list_fn(50):
            tid = str(row.get("tracklistId") or "").strip()
            if not tid or not _SAFE_TID_RE.match(tid):
                continue
            tracks = row.get("tracks") or []
            row_updated = str(row.get("updatedAt") or "")
            existing = merged.get(tid)
            if existing and existing.get("updatedAt", "") >= row_updated:
                if existing["trackCount"] == 0 and tracks:
                    existing["trackCount"] = len(tracks)
                continue
            cached_details = state.store.get_cached_tracklist_details(tid)
            hist_rec = state.store.get_history_record(tid)
            title = (
                (existing["title"] if existing else "")
                or (cached_details.title if cached_details else "")
                or (hist_rec.title if hist_rec else "")
                or tid
            )
            performer = (
                (existing["performer"] if existing else "")
                or (cached_details.performer if cached_details else "")
                or (hist_rec.performer if hist_rec else "")
                or ""
            )
            url = (
                (existing["url"] if existing else "")
                or (cached_details.url if cached_details else "")
                or (hist_rec.tracklist_url if hist_rec else "")
                or f"https://www.1001tracklists.com/tracklist/{tid}/"
            )
            dur = (
                (existing["durationSeconds"] if existing else None)
                or _read_cached_duration(tid)
                or (hist_rec.duration_seconds if hist_rec else None)
            )
            source = str(row.get("source") or "manual")
            merged[tid] = {
                "tracklistId": tid,
                "url": url,
                "title": title,
                "performer": performer,
                "mode": source,
                "trackCount": len(tracks),
                "durationSeconds": dur,
                "cueStatus": str(row.get("cueStatus") or "none"),
                "updatedAt": row_updated,
                "hasAudio": resolve_cached_audio_path(tid) is not None,
            }

    items = sorted(
        merged.values(),
        key=lambda e: str(e.get("updatedAt") or ""),
        reverse=True,
    )[:_MAX_HISTORY_ENTRIES]
    return 200, {"items": items}


def handle_delete_cue_analysis_entry(
    state: SetCastServerState, tracklist_id: str
) -> tuple[int, dict[str, Any]]:
    """Remove an entry from cue analysis history and delete its cached audio/peaks."""
    clean_id = (tracklist_id or "").strip()
    if not _SAFE_TID_RE.match(clean_id):
        return 400, {"error": "Invalid tracklist ID"}

    with _history_lock:
        kept = [
            e
            for e in _load_history_entries()
            if str(e.get("tracklistId") or "") != clean_id
        ]
        _save_history_entries(kept)

    cache_dir = _resolve_audio_cache_dir()
    if cache_dir.exists():
        for ext in (".mp3", ".m4a", ".peaks.json"):
            candidate = (cache_dir / f"{clean_id}{ext}").resolve()
            if candidate.parent == cache_dir and candidate.is_file():
                candidate.unlink(missing_ok=True)

    delete_fn = getattr(state.store, "delete_cue_points", None)
    if callable(delete_fn):
        delete_fn(clean_id)

    return 200, {"ok": True, "tracklistId": clean_id}
