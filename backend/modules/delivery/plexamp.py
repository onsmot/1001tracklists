"""Plexamp / TG Drive (rclone mount) publisher for DJ sets and synced .lrc tracklists."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from backend.core import TrackItem, TracklistDetails, env_str

logger = logging.getLogger("plexamp")

_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE = re.compile(r"\s+")
_PRIMARY_SPLIT = re.compile(
    r"\s+(?:b2b|vs\.?|feat\.?|ft\.?|x|with|&)\s+|\s*[,;&/]\s*", re.IGNORECASE
)
_DATE_PREFIX = re.compile(r"(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class PlexampConfig:
    """Runtime settings for writing sets into TG Drive and refreshing Plex."""

    music_path: Path
    plex_url: str = ""
    plex_token: str = ""
    sets_section_id: str = ""
    rclone_rc_url: str = ""
    sets_subdir: str = "sets"
    plex_sets_mount_path: str = "/music/sets"


def load_plexamp_config() -> PlexampConfig | None:
    """Return :class:`PlexampConfig` when ``TGDRIVE_MUSIC_PATH`` is configured."""
    mode = env_str("TGDRIVE_MODE", "rclone_mount").lower()
    raw_path = env_str("TGDRIVE_MUSIC_PATH")
    if not raw_path or mode != "rclone_mount":
        return None
    plex_url = env_str("PLEX_URL").rstrip("/")
    return PlexampConfig(
        music_path=Path(raw_path),
        plex_url=plex_url,
        plex_token=env_str("PLEX_TOKEN"),
        sets_section_id=env_str("PLEX_SETS_SECTION_ID"),
        rclone_rc_url=env_str("RCLONE_RC_URL").rstrip("/"),
        sets_subdir=env_str("PLEX_SETS_SUBDIR", "sets").strip("/") or "sets",
        plex_sets_mount_path=env_str("PLEX_SETS_MOUNT_PATH", "/music/sets").rstrip("/"),
    )


def is_plexamp_configured() -> bool:
    """Return ``True`` when SetCast should publish sets to Plexamp / TG Drive."""
    return load_plexamp_config() is not None


def sanitize_fs_component(value: str, fallback: str = "Unknown", max_len: int = 120) -> str:
    """Make a safe single filesystem path segment (no slashes, control chars, or dot-dots)."""
    cleaned = _INVALID_FS_CHARS.sub(" ", str(value or ""))
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def extract_primary_artist(performer: str, fallback: str = "Various Artists") -> str:
    """Extract primary DJ/artist name for clean Plex Music top-level folders."""
    raw = (performer or "").strip()
    if not raw:
        return fallback
    first = _PRIMARY_SPLIT.split(raw, maxsplit=1)[0].strip()
    return sanitize_fs_component(first or raw, fallback=fallback, max_len=80)


def build_set_album_dir(config: PlexampConfig, details: TracklistDetails) -> Path:
    """Compute the validated target directory ``<music_path>/Sets/<DJ>/<YYYY-MM-DD> - <Title>``."""
    primary_dj = extract_primary_artist(details.performer or details.title)
    raw_date = (details.date or "").strip()
    m_date = _DATE_PREFIX.search(raw_date)
    date_part = m_date.group(1) if m_date else ""
    set_title = sanitize_fs_component(
        details.set_title or details.title, fallback=details.id or "DJ Set", max_len=110
    )
    album_name = f"{date_part} - {set_title}" if date_part else set_title

    sets_root = (config.music_path / config.sets_subdir).resolve()
    target = (sets_root / primary_dj / album_name).resolve()
    if not target.is_relative_to(sets_root):
        raise ValueError(f"Refusing to write outside sets root: {target}")
    return target


def build_lrc_content(tracks: list[TrackItem]) -> str:
    """Build synchronized ``.lrc`` tracklist text from tracks with ``cue_seconds``."""
    cued: list[tuple[int, str]] = []
    for idx, tr in enumerate(tracks or [], start=1):
        if tr.cue_seconds is None or tr.cue_seconds < 0:
            continue
        title = (tr.title or "").strip()
        if not title:
            continue
        pos = (tr.position or f"{idx:02d}").strip()
        cued.append((int(tr.cue_seconds), f"{pos}. {title}"))
    if not cued:
        return ""
    cued.sort(key=lambda pair: pair[0])
    lines = [
        f"[{sec // 60:02d}:{sec % 60:02d}.00] {label}"
        for sec, label in cued
    ]
    return "\n".join(lines) + "\n"


def build_tracklist_txt_content(tracks: list[TrackItem]) -> str:
    """Build plain ``tracklist.txt`` content (with timestamps when available)."""
    rows: list[tuple[int, int, str]] = []
    for idx, tr in enumerate(tracks or [], start=1):
        title = (tr.title or "").strip()
        if not title:
            continue
        pos_raw = (tr.position or f"{idx:02d}").strip()
        sort_key = int(pos_raw) if pos_raw.isdigit() else (10_000 + idx)
        if tr.cue_seconds is not None and tr.cue_seconds >= 0:
            sec = int(tr.cue_seconds)
            if sec >= 3600:
                ts = f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
            else:
                ts = f"{sec // 60:02d}:{sec % 60:02d}"
            line = f"{ts} {pos_raw}. {title}"
        elif (tr.cue_formatted or "").strip():
            line = f"{tr.cue_formatted.strip()} {pos_raw}. {title}"
        else:
            line = f"{pos_raw}. {title}"
        rows.append((sort_key, idx, line))
    if not rows:
        return ""
    rows.sort(key=lambda item: (item[0], item[1]))
    return "\n".join(line for _, _, line in rows) + "\n"


def _atomic_copy(src: Path, dst: Path) -> None:
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(dst: Path, content: str) -> None:
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def refresh_rclone_vfs(config: PlexampConfig, rel_subdir: str | None = None) -> bool:
    """Optionally poke ``rclone rc vfs/refresh`` after writing files to the mount."""
    if not config.rclone_rc_url:
        return False
    url = f"{config.rclone_rc_url}/vfs/refresh"
    payload = {"recursive": "true"}
    if rel_subdir:
        payload["dir"] = rel_subdir
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            if resp.status >= 400:
                logger.warning("rclone vfs/refresh returned HTTP %s", resp.status)
                return False
            return True
    except Exception as exc:
        logger.warning("rclone vfs/refresh failed: %s", exc)
        return False


def refresh_plex_library(
    config: PlexampConfig, album_dir: Path | None = None
) -> bool:
    """Trigger a partial (or full section) Plex library refresh for DJ sets."""
    if not (config.plex_url and config.plex_token and config.sets_section_id):
        logger.warning(
            "Skipping Plex refresh: PLEX_URL, PLEX_TOKEN, or PLEX_SETS_SECTION_ID not set"
        )
        return False
    params: dict[str, str] = {"X-Plex-Token": config.plex_token}
    if album_dir is not None:
        sets_root = (config.music_path / config.sets_subdir).resolve()
        try:
            rel = album_dir.resolve().relative_to(sets_root)
            params["path"] = f"{config.plex_sets_mount_path}/{rel.as_posix()}"
        except ValueError:
            pass
    url = (
        f"{config.plex_url}/library/sections/{config.sets_section_id}/refresh?"
        f"{urlencode(params)}"
    )
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            if resp.status >= 400:
                logger.warning(
                    "Plex refresh returned HTTP %s for section %s",
                    resp.status,
                    config.sets_section_id,
                )
                return False
            logger.info(
                "Triggered Plex refresh section=%s path=%s",
                config.sets_section_id,
                params.get("path", "<all>"),
            )
            return True
    except Exception as exc:
        logger.warning("Plex refresh failed: %s", exc)
        return False


def write_set_lrc_to_plexamp(
    *,
    details: TracklistDetails,
    tracks: list[TrackItem],
    config: PlexampConfig | None = None,
) -> Path | None:
    """Write or update the ``.lrc`` tracklist file for an already-published set."""
    cfg = config or load_plexamp_config()
    if cfg is None:
        return None
    lrc_text = build_lrc_content(tracks)
    if not lrc_text:
        return None
    album_dir = build_set_album_dir(cfg, details)
    if not album_dir.exists():
        logger.warning("Cannot update .lrc: album dir does not exist: %s", album_dir)
        return None
    base_name = sanitize_fs_component(
        details.set_title or details.title, fallback=details.id or "DJ Set", max_len=110
    )
    lrc_path = album_dir / f"{base_name}.lrc"
    _atomic_write_text(lrc_path, lrc_text)
    txt_text = build_tracklist_txt_content(tracks)
    if txt_text:
        _atomic_write_text(album_dir / "tracklist.txt", txt_text)
    refresh_rclone_vfs(cfg, cfg.sets_subdir)
    refresh_plex_library(cfg, album_dir)
    logger.info("Updated .lrc tracklist at %s", lrc_path)
    return lrc_path


def publish_to_plexamp(
    *,
    details: TracklistDetails,
    audio_paths: list[str],
    cover_hq_path: str | None = None,
    config: PlexampConfig | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Copy a prepared DJ set, its cover artwork, and synced ``.lrc`` to TG Drive and refresh Plex."""
    cfg = config or load_plexamp_config()
    if cfg is None:
        raise RuntimeError("TGDRIVE_MUSIC_PATH не настроен для публикации в Plexamp.")
    if not audio_paths:
        raise RuntimeError("Аудиофайл не готов — публикация в Plexamp пропущена.")

    album_dir = build_set_album_dir(cfg, details)
    album_dir.mkdir(parents=True, exist_ok=True)
    base_name = sanitize_fs_component(
        details.set_title or details.title, fallback=details.id or "DJ Set", max_len=110
    )
    total = len(audio_paths)
    copied_audio: list[str] = []

    for idx, raw_ap in enumerate(audio_paths):
        src = Path(raw_ap)
        if not src.exists():
            raise RuntimeError(f"Временный аудиофайл не найден: {src.name}")
        ext = src.suffix.lower() or ".m4a"
        filename = (
            f"{base_name} - Part {idx + 1}{ext}" if total > 1 else f"{base_name}{ext}"
        )
        dst = album_dir / filename
        if on_progress:
            on_progress(f"Запись в TG Drive / Plexamp ({idx + 1}/{total})...")
        _atomic_copy(src, dst)
        copied_audio.append(str(dst))

    cover_dst: str | None = None
    if cover_hq_path and Path(cover_hq_path).exists():
        dst_cover = album_dir / "cover.jpg"
        _atomic_copy(Path(cover_hq_path), dst_cover)
        cover_dst = str(dst_cover)

    lrc_dst: str | None = None
    lrc_text = build_lrc_content(details.tracks or [])
    if lrc_text:
        if total == 1:
            lrc_name = f"{Path(copied_audio[0]).stem}.lrc"
        else:
            lrc_name = f"{Path(copied_audio[0]).stem}.lrc"
        dst_lrc = album_dir / lrc_name
        _atomic_write_text(dst_lrc, lrc_text)
        lrc_dst = str(dst_lrc)

    txt_dst: str | None = None
    txt_text = build_tracklist_txt_content(details.tracks or [])
    if txt_text:
        dst_txt = album_dir / "tracklist.txt"
        _atomic_write_text(dst_txt, txt_text)
        txt_dst = str(dst_txt)

    if on_progress:
        on_progress("Обновление библиотеки Plexamp...")
    refresh_rclone_vfs(cfg, cfg.sets_subdir)
    plex_refreshed = refresh_plex_library(cfg, album_dir)

    logger.info(
        "Published set %s to Plexamp dir=%s files=%s lrc=%s txt=%s cover=%s plex_refreshed=%s",
        details.id,
        album_dir,
        len(copied_audio),
        bool(lrc_dst),
        bool(txt_dst),
        bool(cover_dst),
        plex_refreshed,
    )
    return {
        "targetDir": str(album_dir),
        "audioFiles": copied_audio,
        "lrcPath": lrc_dst,
        "tracklistPath": txt_dst,
        "coverPath": cover_dst,
        "plexRefreshed": plex_refreshed,
    }
