"""Standalone VK public audio -> TG Drive (rclone mount) -> Plexamp sync worker.

Uses a personal VK service token (``VK_SERVICE_TOKEN``) and ``wall.get`` to pull
MP3 attachments plus post cover artwork, parses structured release metadata
(Title, Style/Genre, Label, Release Date) from post text, excludes videos, DJ
sets, and Extended versions, writes clean ID3v2.3 tags (semicolon-separated
genres for Plex Music, no public names or links anywhere), saves tracks into
``<TGDRIVE_MUSIC_PATH>/vk/<Primary Artist>/<Album>/``, and refreshes Plex.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx
from mutagen.id3 import (
    APIC,
    ID3,
    ID3NoHeaderError,
    TALB,
    TCON,
    TDOR,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPUB,
    TRCK,
)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] [vk-sync] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("vk-sync")

_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE = re.compile(r"\s+")
_PRIMARY_SPLIT = re.compile(
    r"\s+(?:b2b|vs\.?|feat\.?|ft\.?|x|with|&)\s+|\s*[,;&/]\s*", re.IGNORECASE
)
_HASHTAG_RE = re.compile(r"#([A-Za-zА-Яа-яЁё0-9_@+-]{2,50})")
_NUMERIC_TAG_RE = re.compile(r"^\d{1,3}$")
_NORM_KEY_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)
_STOP_HASHTAGS = frozenset(
    {
        "new",
        "release",
        "music",
        "audio",
        "track",
        "single",
        "ep",
        "lp",
        "album",
        "premiere",
        "fresh",
        "exclusive",
        "musicvideo",
        "mix",
        "live",
        "compilation",
        "video",
        "podcast",
        "free",
        "selections",
        "videohhm",
        "besthhm",
        "thebassland",
        "музыка",
        "трек",
        "релиз",
        "премьера",
        "свежее",
        "новинка",
        "альбом",
        "сингл",
    }
)
_CRASH_RUBRIC_TAGS = frozenset(
    {"release", "mix", "live", "compilation", "video", "podcast"}
)
_CRASH_MIX_TAG_RE = re.compile(r"#c(?:h)?rash_(?:mix|live)\b", re.IGNORECASE)

# Structured VK release post parsers (e.g. Style / Genre, Label, Release Date, [club...|Artist — Title])
_STYLE_LINE_RE = re.compile(r"(?:^|\n)\s*(?:style|genre|жанр|стиль)\s*:\s*([^\n]+)", re.IGNORECASE)
_LABEL_LINE_RE = re.compile(r"(?:^|\n)\s*(?:label|лейбл)\s*:\s*([^\n]+)", re.IGNORECASE)
_DATE_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:release\s*date|release|released|date|дата\s*выхода)\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.((?:19|20)\d{2})\b")
_DM_PREFIX_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\b")
_MONTH_NAMES = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}
_TEXT_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+((?:19|20)\d{2})\b"
)
_BRACKET_YEAR_RE = re.compile(r"\[((?:19|20)\d{2})\]")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_VK_MENTION_RE = re.compile(
    r"\[(?:(?:club|public|id)\d+|https?://[^|\]]+)\|([^\]]+)\]", re.IGNORECASE
)
_VK_WALL_MENTION_URL_RE = re.compile(
    r"\[(https?://(?:www\.|m\.)?vk\.(?:com|ru)/wall-?\d+_\d+)\|[^\]]+\]", re.IGNORECASE
)
_VK_TAG_SUFFIX_RE = re.compile(r"@[A-Za-z0-9_]+")
_WORLD_EXCL_RE = re.compile(r"^\s*(?:world\s+exclusive|exclusive|premiere)\s*:\s*", re.IGNORECASE)
_INCL_MIX_RE = re.compile(
    r"\s*[\[(]\s*incl\.?\s+[^\]\)]{1,40}[\])]", re.IGNORECASE
)
_COUNT_BRACKET_RE = re.compile(r"\s*\[\d{1,3}/\d{1,3}\]\s*$")
_AKA_NKA_RE = re.compile(r"\s*\((?:aka|nka)\s+[^)]{1,60}\)", re.IGNORECASE)
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_META_LINE_RE = re.compile(
    r"^\s*(?:style|genre|label|release(?:\s*date)?|released|date|free\s+download|private\s+download|support|tracklist|весь\s+альбом|вся\s+компиляция|full\s+album|жанр|стиль|лейбл|дата\s*выхода|self-?release(?:d)?)\b",
    re.IGNORECASE,
)
_PLAIN_HEADER_HINT_RE = re.compile(
    r"\b(?:EP|LP|Album|Vol\.?|Volume|Mixtape|Pt\.?|Part|Remixes|Soundtrack|Compilation|Exclusives|Stories|Archives)\b",
    re.IGNORECASE,
)
_ALBUM_HINT_RE = re.compile(
    r"(?:^|\n)\s*(?:album|ep|lp|альбом|мини-альбом)\s*[:\-—]\s*([^\n]{2,80})",
    re.IGNORECASE,
)
_FULL_ALBUM_LINK_RE = re.compile(
    r"(?:весь\s+альбом|вся\s+компиляция|full\s+album)\s*:\s*(\S+)", re.IGNORECASE
)
_VK_PLAYLIST_ACT_RE = re.compile(r"audio_playlist(-?\d+)_(\d+)", re.IGNORECASE)
_VK_PLAYLIST_PATH_RE = re.compile(
    r"/music/(?:playlist|album)/(-?\d+)_(\d+)(?:_([A-Za-z0-9_-]+))?", re.IGNORECASE
)
_VK_WALL_POST_RE = re.compile(r"wall(-?\d+_\d+)", re.IGNORECASE)
_TITLE_SEP_RE = re.compile(r"\s+[—–-]\s+")
_CAMEL_SPLIT_RE = re.compile(r"([a-z])([A-Z])")

# Exclusion patterns
_EXTENDED_RE = re.compile(r"\bextended\b", re.IGNORECASE)
_DROP_MIX_RE = re.compile(r"\bhit\s*hot\s*drop\s*mix\b", re.IGNORECASE)
_SET_TITLE_RE = re.compile(
    r"\b(?:live\s*(?:@|at\b)|dj\s*set|essential\s*mix|radio\s*show|podcast|mixset|boiler\s*room|asot\s*\d+|abgt\s*\d+)\b",
    re.IGNORECASE,
)
_TRACKLIST_TEXT_RE = re.compile(r"(?:^|\n)\s*tracklist\s*:", re.IGNORECASE)

# Zero-trust external verification (iTunes Search API)
_REMIX_VARIANT_RE = re.compile(
    r"\b(?:remix|bootleg|flip|vip|rework|recut|reboot|mashup)\b", re.IGNORECASE
)
_FEAT_TAIL_RE = re.compile(r"\s*(?:feat\.?|ft\.?|with)\s+.*$", re.IGNORECASE)
_FEAT_PARENS_RE = re.compile(
    r"\s*[\[(]\s*(?:feat|ft)\.?\s+[^\]\)]*[\])]", re.IGNORECASE
)
_MIX_SUFFIX_PARENS_RE = re.compile(
    r"\s*[\[(]\s*(?:original|extended|radio)\s*(?:mix|edit|version)?\s*[\])]",
    re.IGNORECASE,
)
_MATCH_STOP_WORDS = frozenset(
    {
        "feat", "ft", "the", "and", "original", "mix", "radio", "edit",
        "extended", "version", "vip", "x",
    }
)
_ITUNES_ARTWORK_SIZE_RE = re.compile(r"/\d+x\d+bb\.(jpg|png|webp)$", re.IGNORECASE)
_VERIFY_MODES = frozenset({"off", "enrich", "inbox", "strict"})
_GENRE_ALIASES: dict[str, tuple[str, ...]] = {
    "dnb": ("drum", "jungle", "dnb"),
    "drumandbass": ("drum", "jungle", "dnb"),
    "drum & bass": ("drum", "jungle", "dnb"),
    "rnb": ("r&b", "rnb", "soul"),
    "r&b": ("r&b", "rnb", "soul"),
    "breaks": ("breakbeat", "breaks", "broken beat"),
}


@dataclass(frozen=True)
class SyncConfig:
    vk_service_token: str
    vk_api_version: str
    public_targets: list[str]
    vk_proxy_url: str
    music_path: Path
    vk_subdir: str
    plex_url: str
    plex_token: str
    plex_vk_section_id: str
    plex_vk_mount_path: str
    rclone_rc_url: str
    data_dir: Path
    interval_seconds: int
    max_tracks_per_run: int
    min_duration_sec: int
    max_duration_sec: int
    posts_per_public: int
    skip_extended: bool = True
    skip_posts_with_video: bool = False
    max_release_age_days: int = 365
    camoucat_base_url: str = ""
    camoucat_auth_token: str = ""
    ffmpeg_bin: str = "ffmpeg"
    verify_mode: str = "off"
    verify_countries: tuple[str, ...] = ("US", "GB")
    verify_max_dur_diff_sec: int = 5
    verify_allowed_genres: tuple[str, ...] = ()
    inbox_subdir: str = "_inbox"


@dataclass(frozen=True)
class PlaylistRef:
    owner_id: str
    playlist_id: str
    access_hash: str = ""


@dataclass(frozen=True)
class ParsedPostMeta:
    """Structured release metadata extracted from a VK post body (no public references)."""

    release_artist: str
    release_title: str
    genres: list[str]
    label: str
    release_date: str
    year: int
    is_tracklist_post: bool
    has_full_album_link: bool


@dataclass(frozen=True)
class VerifiedTrackMeta:
    """Zero-trust track metadata resolved from an external catalog (e.g. iTunes)."""

    artist: str
    title: str
    album_artist: str
    album: str
    release_date: str
    genre: str
    cover_url: str
    duration_sec: int
    country: str
    score: float
    dur_diff_sec: int
    track_no: int | None = None
    track_total: int | None = None
    source: str = "itunes"


def _env_str(name: str, default: str = "") -> str:
    val = (os.environ.get(name) or "").strip()
    return val if val else default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env_str(name).lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _env_int(name: str, default: int, *, lo: int, hi: int) -> int:
    raw = _env_str(name)
    try:
        val = int(raw) if raw else default
    except ValueError:
        val = default
    return max(lo, min(hi, val))


def load_config() -> SyncConfig:
    raw_targets = _env_str("VK_PUBLIC_IDS")
    targets = [t.strip() for t in raw_targets.split(",") if t.strip()]
    raw_verify_mode = _env_str("VK_VERIFY_MODE", "off").lower()
    verify_mode = raw_verify_mode if raw_verify_mode in _VERIFY_MODES else "off"
    raw_countries = _env_str("VK_VERIFY_COUNTRIES", "US,GB")
    countries = tuple(
        c.strip().upper()
        for c in raw_countries.split(",")
        if c.strip() and len(c.strip()) == 2 and c.strip().isalpha()
    ) or ("US", "GB")
    raw_allowed = _env_str("VK_ALLOWED_GENRES")
    allowed_genres = tuple(g.strip() for g in raw_allowed.split(",") if g.strip())
    return SyncConfig(
        vk_service_token=_env_str("VK_SERVICE_TOKEN"),
        vk_api_version=_env_str("VK_API_VERSION", "5.199"),
        public_targets=targets,
        vk_proxy_url=_env_str("VK_PROXY_URL"),
        music_path=Path(_env_str("TGDRIVE_MUSIC_PATH", "/mnt/teldrive-music")),
        vk_subdir=_env_str("PLEX_VK_SUBDIR", "vk").strip("/") or "vk",
        plex_url=_env_str("PLEX_URL").rstrip("/"),
        plex_token=_env_str("PLEX_TOKEN"),
        plex_vk_section_id=_env_str("PLEX_VK_SECTION_ID"),
        plex_vk_mount_path=_env_str("PLEX_VK_MOUNT_PATH", "/music/vk").rstrip("/"),
        rclone_rc_url=_env_str("RCLONE_RC_URL").rstrip("/"),
        data_dir=Path(_env_str("VK_SYNC_DATA_DIR", "/data")),
        interval_seconds=_env_int("VK_SYNC_INTERVAL_MIN", 30, lo=1, hi=1440) * 60,
        max_tracks_per_run=_env_int("VK_MAX_TRACKS_PER_RUN", 20, lo=1, hi=200),
        min_duration_sec=_env_int("VK_MIN_DURATION_SEC", 60, lo=0, hi=36000),
        max_duration_sec=_env_int("VK_MAX_DURATION_SEC", 1500, lo=60, hi=86400),
        posts_per_public=_env_int("VK_POSTS_PER_PUBLIC", 20, lo=1, hi=100),
        skip_extended=_env_bool("VK_SKIP_EXTENDED", True),
        skip_posts_with_video=_env_bool("VK_SKIP_POSTS_WITH_VIDEO", False),
        max_release_age_days=_env_int("VK_MAX_RELEASE_AGE_DAYS", 365, lo=0, hi=36500),
        camoucat_base_url=_env_str("CAMOUCAT_BASE_URL").rstrip("/"),
        camoucat_auth_token=_env_str("CAMOUCAT_AUTH_TOKEN"),
        ffmpeg_bin=_env_str("FFMPEG_BIN", "ffmpeg"),
        verify_mode=verify_mode,
        verify_countries=countries,
        verify_max_dur_diff_sec=_env_int("VK_VERIFY_MAX_DUR_DIFF_SEC", 5, lo=1, hi=15),
        verify_allowed_genres=allowed_genres,
        inbox_subdir=_env_str("VK_INBOX_SUBDIR", "_inbox").strip("/") or "_inbox",
    )


def sanitize_fs_component(value: str, fallback: str = "Unknown", max_len: int = 100) -> str:
    cleaned = _INVALID_FS_CHARS.sub(" ", str(value or ""))
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def extract_primary_artist(artist: str, fallback: str = "Unknown Artist") -> str:
    raw = (artist or "").strip()
    if not raw:
        return fallback
    first = _PRIMARY_SPLIT.split(raw, maxsplit=1)[0].strip()
    return sanitize_fs_component(first or raw, fallback=fallback, max_len=80)


def normalize_dedup_key(artist: str, title: str) -> str:
    a = _NORM_KEY_RE.sub("", (artist or "").lower())
    t = _NORM_KEY_RE.sub("", (title or "").lower())
    return f"{a}::{t}"


def is_safe_media_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "0.0.0.0"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass
    return True


def _clean_genre_token(raw: str) -> str:
    token = _VK_TAG_SUFFIX_RE.sub("", raw or "")
    token = token.lstrip("#").strip()
    low_prefix = token.lower()
    if low_prefix.startswith(("crash_", "chrash_")):
        token = token.split("_", 1)[1]
    token = token.replace("_", " ").strip()
    if not token:
        return ""
    if " " not in token:
        token = _CAMEL_SPLIT_RE.sub(r"\1 \2", token)
        token = re.sub(r"\bDrumand\s*Bass\b", "Drum & Bass", token, flags=re.IGNORECASE)
    token = _MULTI_SPACE.sub(" ", token).strip()
    if token.lower() == "uk":
        return "UK"
    return token.title() if token.islower() else token


def _is_ignored_hashtag(tag_raw: str) -> bool:
    base = tag_raw.split("@", 1)[0].strip().lower()
    if not base:
        return True
    if base.startswith(("crash_", "chrash_")):
        sub = base.split("_", 1)[1].replace("_", "")
        return (not sub) or (sub in _CRASH_RUBRIC_TAGS) or bool(_NUMERIC_TAG_RE.match(sub))
    norm = base.replace("_", "")
    if not norm or _NUMERIC_TAG_RE.match(norm):
        return True
    if norm.startswith(("speeeedy", "fem")):
        return True
    return norm in _STOP_HASHTAGS


def extract_genres_from_post(text: str) -> list[str]:
    """Extract ordered genre list (first = primary genre for Plex).

    Prefers structured ``Style:`` / ``Genre:`` lines (split by ``/``, ``,``, or
    hashtags), falling back to non-rubric post hashtags when absent.
    """
    seen: set[str] = set()
    genres: list[str] = []

    def _push(raw: str) -> None:
        cleaned = _clean_genre_token(raw)
        key = cleaned.lower()
        if not cleaned or key in _STOP_HASHTAGS or key in seen:
            return
        seen.add(key)
        genres.append(cleaned)

    m_style = _STYLE_LINE_RE.search(text or "")
    if m_style:
        style_raw = m_style.group(1).strip()
        if "#" in style_raw:
            for tag in _HASHTAG_RE.findall(style_raw):
                if not _is_ignored_hashtag(tag):
                    _push(tag)
        else:
            for part in re.split(r"[/,|;>]+", style_raw):
                _push(part)
        if genres:
            return genres

    for raw_tag in _HASHTAG_RE.findall(text or ""):
        if _is_ignored_hashtag(raw_tag):
            continue
        _push(raw_tag)
    # Collapse adjacent "UK" + "Garage" tags (e.g. #crash_uk #crash_garage).
    if "UK" in genres and "Garage" in genres:
        idx_uk = genres.index("UK")
        idx_g = genres.index("Garage")
        if idx_g == idx_uk + 1:
            genres[idx_uk : idx_g + 1] = ["UK Garage"]
    return genres


def _extract_label(text: str) -> str:
    m = _LABEL_LINE_RE.search(text or "")
    if not m:
        return ""
    raw = _VK_MENTION_RE.sub(r"\1", m.group(1))
    raw = _VK_TAG_SUFFIX_RE.sub("", raw)
    raw = raw.replace("#", "").strip()
    return _MULTI_SPACE.sub(" ", raw)[:120]


def _extract_release_date(text: str, fallback_year: int) -> tuple[str, int]:
    m = _DATE_LINE_RE.search(text or "")
    if m:
        raw = m.group(1).strip()
        m_iso = _ISO_DATE_RE.search(raw)
        if m_iso:
            iso = m_iso.group(1)
            return iso, int(iso[:4])
        m_dmy = _DMY_DATE_RE.search(raw)
        if m_dmy:
            day, month, yr = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
            if 1 <= month <= 12 and 1 <= day <= 31:
                return f"{yr:04d}-{month:02d}-{day:02d}", yr
            return str(yr), yr
        m_txt = _TEXT_DATE_RE.search(raw)
        if m_txt:
            day = int(m_txt.group(1))
            month = _MONTH_NAMES.get(m_txt.group(2).lower(), 0)
            yr = int(m_txt.group(3))
            if month and 1 <= day <= 31:
                return f"{yr:04d}-{month:02d}-{day:02d}", yr
        m_yr = _YEAR_RE.search(raw)
        if m_yr:
            yr = int(m_yr.group(1))
            m_dm = _DM_PREFIX_RE.findall(raw)
            if m_dm:
                day, month = int(m_dm[-1][0]), int(m_dm[-1][1])
                if 1 <= month <= 12 and 1 <= day <= 31:
                    return f"{yr:04d}-{month:02d}-{day:02d}", yr
            return str(yr), yr
    # Catch throwback brackets like "Artist - Track [2016]" when Release Date is omitted.
    first_lines = "\n".join((text or "").splitlines()[:4])
    m_br = _BRACKET_YEAR_RE.search(first_lines)
    if m_br:
        yr = int(m_br.group(1))
        return str(yr), yr
    return str(fallback_year), fallback_year


def _clean_header_line(raw: str) -> str:
    cleaned = _VK_MENTION_RE.sub(r"\1", raw or "")
    cleaned = _VK_TAG_SUFFIX_RE.sub("", cleaned)
    cleaned = cleaned.replace("#", "")
    cleaned = _WORLD_EXCL_RE.sub("", cleaned)
    cleaned = _INCL_MIX_RE.sub("", cleaned)
    cleaned = _COUNT_BRACKET_RE.sub("", cleaned)
    cleaned = _AKA_NKA_RE.sub("", cleaned)
    cleaned = _BRACKET_YEAR_RE.sub("", cleaned)
    if "(" in cleaned and ")" not in cleaned:
        cleaned = cleaned + ")"
    return _MULTI_SPACE.sub(" ", cleaned).strip(" -—–")


def _extract_release_header(text: str) -> tuple[str, str]:
    """Extract ``(artist, release_title)`` from ``[club...|Artist — Title]`` or plain release line."""
    src = text or ""
    for m in _VK_MENTION_RE.finditer(src):
        line_start = src.rfind("\n", 0, m.start()) + 1
        line_end = src.find("\n", m.end())
        full_line = src[line_start : line_end if line_end != -1 else len(src)]
        if _META_LINE_RE.match(full_line):
            continue
        inner = _clean_header_line(m.group(1))
        parts = _TITLE_SEP_RE.split(inner, maxsplit=1)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
        full_clean = _clean_header_line(full_line)
        full_parts = _TITLE_SEP_RE.split(full_clean, maxsplit=1)
        if len(full_parts) == 2:
            return full_parts[0].strip(), full_parts[1].strip()
        return "", inner

    for raw_line in src.splitlines()[:6]:
        line = raw_line.strip()
        if not line or _META_LINE_RE.match(line):
            continue
        # Skip hashtag-only rubric lines like "#fem_release #fem_exclusive".
        without_tags = _HASHTAG_RE.sub("", line).strip()
        if not without_tags or without_tags in ("-", "—", "–"):
            continue
        if _CYRILLIC_RE.search(line):
            continue
        cleaned = _clean_header_line(line)
        if not cleaned or len(cleaned) > 120:
            continue
        parts = _TITLE_SEP_RE.split(cleaned, maxsplit=1)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
        if _PLAIN_HEADER_HINT_RE.search(cleaned):
            return "", cleaned
    return "", ""


def parse_post_metadata(text: str, post_ts: int) -> ParsedPostMeta:
    """Parse Style/Genre, Label, Release Date, and release header from a VK post."""
    fallback_year = datetime.fromtimestamp(post_ts, tz=timezone.utc).year
    release_artist, release_title = _extract_release_header(text)
    release_date, year = _extract_release_date(text, fallback_year)
    return ParsedPostMeta(
        release_artist=release_artist,
        release_title=release_title,
        genres=extract_genres_from_post(text),
        label=_extract_label(text),
        release_date=release_date,
        year=year,
        is_tracklist_post=bool(_TRACKLIST_TEXT_RE.search(text or "")),
        has_full_album_link=bool(
            _FULL_ALBUM_LINK_RE.search(text or "")
            or _VK_WALL_MENTION_URL_RE.search(text or "")
        ),
    )


def extract_album_name(
    post_text: str,
    *,
    artist_group_size: int,
    track_title: str,
    year: int,
    release_title: str = "",
) -> str:
    """Infer album/EP name from structured header or post text, else clean Single label."""
    if artist_group_size > 1:
        if release_title:
            return sanitize_fs_component(release_title, fallback=f"Singles ({year})", max_len=90)
        m = _ALBUM_HINT_RE.search(post_text or "")
        if m:
            return sanitize_fs_component(m.group(1), fallback=f"Singles ({year})", max_len=90)
        return f"Singles ({year})"
    title_clean = sanitize_fs_component(track_title, fallback="Track", max_len=80)
    return f"{title_clean} - Single"


def is_release_too_old(
    release_date: str,
    max_age_days: int,
    *,
    now_date: datetime | None = None,
) -> bool:
    """Return ``True`` when parsed ``Release Date`` is older than ``max_age_days``."""
    if max_age_days <= 0 or not release_date:
        return False
    today = (now_date or datetime.now(timezone.utc)).date()
    m_iso = _ISO_DATE_RE.search(release_date)
    if m_iso:
        try:
            rel_day = datetime.strptime(m_iso.group(1), "%Y-%m-%d").date()
            return (today - rel_day).days > max_age_days
        except ValueError:
            return False
    m_yr = _YEAR_RE.search(release_date)
    if m_yr:
        rel_year = int(m_yr.group(1))
        cutoff_year = today.year - max(1, max_age_days // 365)
        return rel_year < cutoff_year
    return False


def is_excluded_audio(
    *,
    artist: str,
    title: str,
    duration: int,
    cfg: SyncConfig,
    is_tracklist_post: bool,
) -> str | None:
    """Return a short exclusion reason when an audio item should be skipped, else ``None``."""
    combined = f"{artist} - {title}"
    if _DROP_MIX_RE.search(combined):
        return "promo_mix"
    if cfg.skip_extended and _EXTENDED_RE.search(title or ""):
        return "extended"
    if duration < cfg.min_duration_sec:
        return "too_short"
    if duration > cfg.max_duration_sec:
        return "too_long_or_set"
    if duration >= 1200 and (is_tracklist_post or _SET_TITLE_RE.search(combined)):
        return "dj_set"
    return None


def _match_tokens(value: str) -> set[str]:
    text = (value or "").lower()
    text = _FEAT_PARENS_RE.sub(" ", text)
    text = _NORM_KEY_RE.sub(" ", text)
    return {t for t in text.split() if len(t) > 1 and t not in _MATCH_STOP_WORDS}


def _build_itunes_query(artist: str, title: str) -> str:
    clean_artist = _FEAT_TAIL_RE.sub("", artist or "")
    clean_artist = re.split(r"[,&x/]", clean_artist)[0].strip() if clean_artist else ""
    clean_title = _FEAT_PARENS_RE.sub("", title or "")
    clean_title = _MIX_SUFFIX_PARENS_RE.sub("", clean_title).strip()
    return _MULTI_SPACE.sub(" ", f"{clean_artist} {clean_title}").strip()


def _upgrade_itunes_artwork_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or not is_safe_media_url(raw):
        return ""
    upgraded = _ITUNES_ARTWORK_SIZE_RE.sub(r"/600x600bb.\1", raw)
    return upgraded if is_safe_media_url(upgraded) else raw


def _score_itunes_candidate(
    vk_artist: str,
    vk_title: str,
    vk_duration: int,
    item: dict[str, Any],
    *,
    max_dur_diff_sec: int = 5,
) -> tuple[float, int]:
    cand_artist = str(item.get("artistName") or "")
    cand_title = str(item.get("trackName") or "")
    cand_ms = int(item.get("trackTimeMillis") or 0)
    if cand_ms <= 0:
        return -1.0, 999
    cand_dur = round(cand_ms / 1000)
    dur_diff = abs(cand_dur - vk_duration)
    if vk_duration > 0 and dur_diff > max_dur_diff_sec:
        return -1.0, dur_diff

    va_tok = _match_tokens(vk_artist)
    vt_tok = _match_tokens(vk_title)
    ca_tok = _match_tokens(cand_artist)
    ct_tok = _match_tokens(cand_title)
    a_ov = len(va_tok & ca_tok) / max(1, len(va_tok)) if va_tok else 0.5
    t_ov = len(vt_tok & ct_tok) / max(1, len(vt_tok)) if vt_tok else 0.0
    if t_ov == 0.0:
        return -1.0, dur_diff

    vk_is_remix = bool(_REMIX_VARIANT_RE.search(vk_title or ""))
    cand_is_remix = bool(_REMIX_VARIANT_RE.search(cand_title or ""))
    remix_penalty = 0.30 if vk_is_remix != cand_is_remix else 0.0
    dur_bonus = max(0.0, (max_dur_diff_sec + 1 - dur_diff) * 0.03) if vk_duration > 0 else 0.0
    score = a_ov * 0.4 + t_ov * 0.6 + dur_bonus - remix_penalty
    return score, dur_diff


def matches_allowed_genres(genre: str, allowed_genres: tuple[str, ...]) -> bool:
    """Return ``True`` when ``allowed_genres`` is empty or matches the verified genre."""
    if not allowed_genres:
        return True
    low = (genre or "").strip().lower()
    if not low:
        return False
    for raw in allowed_genres:
        needle = raw.strip().lower()
        if not needle:
            continue
        aliases = _GENRE_ALIASES.get(needle, (needle,))
        if any(alias in low for alias in aliases):
            return True
    return False


def verify_track_itunes(
    client: httpx.Client,
    *,
    artist: str,
    title: str,
    duration: int,
    countries: tuple[str, ...] = ("US", "GB"),
    max_dur_diff_sec: int = 5,
    cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] | None = None,
) -> VerifiedTrackMeta | None:
    """Resolve authoritative track metadata from iTunes Search API with duration guard."""
    query = _build_itunes_query(artist, title)
    if not query:
        return None
    cache_key = (query.lower(), normalize_dedup_key(artist, title), duration)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    best: VerifiedTrackMeta | None = None
    for country in countries:
        url = (
            "https://itunes.apple.com/search"
            f"?country={quote(country)}&media=music&entity=song&limit=8&term={quote(query)}"
        )
        try:
            resp = client.get(url, timeout=10.0)
            if resp.status_code != 200:
                continue
            results = (resp.json() or {}).get("results") or []
        except Exception as exc:
            logger.debug("iTunes verify lookup failed (%s): %s", country, exc)
            continue

        for item in results:
            if not isinstance(item, dict):
                continue
            score, dur_diff = _score_itunes_candidate(
                artist, title, duration, item, max_dur_diff_sec=max_dur_diff_sec
            )
            if score < 0.55:
                continue
            cand_artist = str(item.get("artistName") or "").strip() or artist
            cand_title = str(item.get("trackName") or "").strip() or title
            raw_album_artist = str(item.get("collectionArtistName") or "").strip()
            album_artist = raw_album_artist or extract_primary_artist(cand_artist)
            cand_album = sanitize_fs_component(
                str(item.get("collectionName") or "").strip(),
                fallback=f"{cand_title} - Single",
                max_len=90,
            )
            rel_date = str(item.get("releaseDate") or "")[:10]
            genre = str(item.get("primaryGenreName") or "").strip()
            cover_url = _upgrade_itunes_artwork_url(str(item.get("artworkUrl100") or ""))
            cand_dur = round(int(item.get("trackTimeMillis") or 0) / 1000)
            raw_tr = item.get("trackNumber")
            raw_tt = item.get("trackCount")
            tr_no = int(raw_tr) if isinstance(raw_tr, int) and raw_tr > 0 else None
            tr_total = int(raw_tt) if isinstance(raw_tt, int) and raw_tt > 0 else None
            candidate = VerifiedTrackMeta(
                artist=cand_artist,
                title=cand_title,
                album_artist=album_artist,
                album=cand_album,
                release_date=rel_date,
                genre=genre,
                cover_url=cover_url,
                duration_sec=cand_dur,
                country=country,
                score=round(score, 3),
                dur_diff_sec=dur_diff,
                track_no=tr_no,
                track_total=tr_total,
            )
            if best is None or candidate.score > best.score:
                best = candidate
        if best is not None and best.score >= 0.72 and best.dur_diff_sec <= 2:
            break

    if cache is not None:
        cache[cache_key] = best
    return best


def pick_best_photo_url(attachments: list[dict[str, Any]]) -> str:
    """Return the largest image URL from the first ``photo`` attachment in a post."""
    for att in attachments or []:
        if att.get("type") != "photo":
            continue
        photo = att.get("photo") or {}
        sizes = photo.get("sizes") or []
        best_url = ""
        best_area = -1
        for sz in sizes:
            url = str(sz.get("url") or "")
            if not url or not is_safe_media_url(url):
                continue
            area = int(sz.get("width") or 0) * int(sz.get("height") or 0)
            if area >= best_area:
                best_area = area
                best_url = url
        if best_url:
            return best_url
    return ""


def build_track_dest_path(
    *,
    vk_root: Path,
    primary_artist: str,
    album: str,
    artist: str,
    title: str,
    track_no: int | None = None,
) -> Path:
    root_resolved = vk_root.resolve()
    safe_artist_dir = sanitize_fs_component(primary_artist, fallback="Unknown Artist", max_len=80)
    safe_album_dir = sanitize_fs_component(album, fallback="Singles", max_len=90)
    base_name = sanitize_fs_component(f"{artist} - {title}", fallback="Track", max_len=110)
    filename = f"{track_no:02d} - {base_name}.mp3" if track_no is not None else f"{base_name}.mp3"
    target = (root_resolved / safe_artist_dir / safe_album_dir / filename).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"Refusing to write outside VK root: {target}")
    return target


def write_id3_tags(
    mp3_path: Path,
    *,
    title: str,
    artist: str,
    album_artist: str,
    album: str,
    release_date: str,
    genres: list[str],
    label: str = "",
    track_no: int | None = None,
    track_total: int | None = None,
    cover_bytes: bytes | None = None,
    cover_mime: str = "image/jpeg",
) -> None:
    """Write clean ID3v2.3 tags (``;``-delimited genres for Plex, no public references)."""
    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.delall("COMM")
    tags.delall("WOAR")
    tags.delall("WXXX")
    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text=artist))
    tags.add(TPE2(encoding=3, text=album_artist))
    tags.add(TALB(encoding=3, text=album))
    if release_date:
        tags.add(TDRC(encoding=3, text=release_date))
        tags.add(TDOR(encoding=3, text=release_date[:4]))
    if label:
        tags.add(TPUB(encoding=3, text=label))
    if genres:
        # Plex Music ID3v2.3 splits multi-genres strictly on ';' (not mutagen's default '/').
        tags.add(TCON(encoding=3, text=";".join(genres)))
    if track_no is not None:
        trck_val = f"{track_no}/{track_total}" if track_total else str(track_no)
        tags.add(TRCK(encoding=3, text=trck_val))
    if cover_bytes:
        tags.delall("APIC")
        tags.add(
            APIC(
                encoding=3,
                mime=cover_mime,
                type=3,
                desc="Cover",
                data=cover_bytes,
            )
        )
    tags.save(str(mp3_path), v2_version=3)


class SyncStore:
    """Tiny WAL SQLite state store for deduplicating synced VK tracks."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), timeout=15.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS synced_tracks (
                vk_track_id TEXT PRIMARY KEY,
                dedup_key TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                synced_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_synced_dedup_key ON synced_tracks(dedup_key)"
        )
        self._conn.commit()

    def is_synced(self, vk_track_id: str, dedup_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM synced_tracks WHERE vk_track_id = ? OR dedup_key = ? LIMIT 1",
            (vk_track_id, dedup_key),
        ).fetchone()
        return row is not None

    def mark_synced(self, vk_track_id: str, dedup_key: str, dest_path: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._conn.execute(
            """
            INSERT OR REPLACE INTO synced_tracks (vk_track_id, dedup_key, dest_path, synced_at)
            VALUES (?, ?, ?, ?)
            """,
            (vk_track_id, dedup_key, dest_path, now_iso),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def _fetch_wall_posts(client: httpx.Client, cfg: SyncConfig, target: str) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "count": cfg.posts_per_public,
        "v": cfg.vk_api_version,
        "access_token": cfg.vk_service_token,
    }
    if target.lstrip("-").isdigit():
        params["owner_id"] = target if target.startswith("-") else f"-{target}"
    else:
        params["domain"] = target
    resp = client.get("https://api.vk.com/method/wall.get", params=params)
    resp.raise_for_status()
    payload = resp.json()
    if "error" in payload:
        err = payload["error"]
        raise RuntimeError(f"VK API error {err.get('error_code')}: {err.get('error_msg')}")
    return list((payload.get("response") or {}).get("items") or [])


def _download_cover(client: httpx.Client, url: str) -> tuple[bytes | None, str]:
    if not url or not is_safe_media_url(url):
        return None, "image/jpeg"
    try:
        resp = client.get(url, timeout=20.0)
        if resp.status_code != 200:
            return None, "image/jpeg"
        ct = (resp.headers.get("content-type") or "image/jpeg").split(";", 1)[0].strip().lower()
        if ct not in ("image/jpeg", "image/png", "image/webp"):
            ct = "image/jpeg"
        data = resp.content
        if len(data) < 64 or len(data) > 8 * 1024 * 1024:
            return None, ct
        return data, ct
    except Exception as exc:
        logger.warning("Cover download skipped: %s", exc)
        return None, "image/jpeg"


def parse_vk_playlist_url(url: str) -> PlaylistRef | None:
    """Extract ``(owner_id, playlist_id, access_hash)`` from a VK playlist/album URL."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host and not (
        host == "vk.com"
        or host.endswith(".vk.com")
        or host == "vk.ru"
        or host.endswith(".vk.ru")
    ):
        return None
    qs = parse_qs(parsed.query)
    access_hash = (qs.get("access_hash") or [""])[0].strip()

    for act in qs.get("act") or []:
        m = _VK_PLAYLIST_ACT_RE.search(act)
        if m:
            return PlaylistRef(
                owner_id=m.group(1),
                playlist_id=m.group(2),
                access_hash=access_hash,
            )

    m_path = _VK_PLAYLIST_PATH_RE.search(parsed.path or "")
    if m_path:
        return PlaylistRef(
            owner_id=m_path.group(1),
            playlist_id=m_path.group(2),
            access_hash=(m_path.group(3) or access_hash).strip(),
        )
    return None


def parse_vk_wall_post_ref(url: str) -> str | None:
    """Extract ``-owner_post`` ID from a VK wall post URL."""
    m = _VK_WALL_POST_RE.search(url or "")
    return m.group(1) if m else None


def _extract_playlist_ref_from_attachments(attachments: list[dict[str, Any]]) -> PlaylistRef | None:
    for att in attachments or []:
        atype = att.get("type")
        if atype == "audio_playlist":
            pl = att.get("audio_playlist") or {}
            oid = str(pl.get("owner_id") or "").strip()
            pid = str(pl.get("id") or "").strip()
            ahash = str(pl.get("access_key") or pl.get("access_hash") or "").strip()
            if oid and pid:
                return PlaylistRef(owner_id=oid, playlist_id=pid, access_hash=ahash)
        elif atype == "link":
            link_url = str((att.get("link") or {}).get("url") or "")
            ref = parse_vk_playlist_url(link_url)
            if ref is not None:
                return ref
    return None


def _fetch_wall_post_by_id(client: httpx.Client, cfg: SyncConfig, post_ref: str) -> dict[str, Any] | None:
    resp = client.get(
        "https://api.vk.com/method/wall.getById",
        params={
            "posts": post_ref,
            "v": cfg.vk_api_version,
            "access_token": cfg.vk_service_token,
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    if "error" in payload:
        return None
    raw_resp = payload.get("response")
    items = raw_resp.get("items") if isinstance(raw_resp, dict) else raw_resp
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0]
    return None


def _resolve_playlist_ref(
    client: httpx.Client, cfg: SyncConfig, post: dict[str, Any], post_text: str
) -> PlaylistRef | None:
    direct = _extract_playlist_ref_from_attachments(post.get("attachments") or [])
    if direct is not None:
        return direct
    m = _FULL_ALBUM_LINK_RE.search(post_text or "")
    hint_url = m.group(1).strip().rstrip(".,;)") if m else ""
    if not hint_url:
        m_inline = _VK_WALL_MENTION_URL_RE.search(post_text or "")
        hint_url = m_inline.group(1).strip() if m_inline else ""
    if not hint_url:
        return None
    parsed = parse_vk_playlist_url(hint_url)
    if parsed is not None:
        return parsed
    wall_ref = parse_vk_wall_post_ref(hint_url)
    if wall_ref and cfg.vk_service_token:
        try:
            linked_post = _fetch_wall_post_by_id(client, cfg, wall_ref)
            if linked_post is not None:
                return _extract_playlist_ref_from_attachments(linked_post.get("attachments") or [])
        except Exception as exc:
            logger.warning("Failed resolving linked album post %s: %s", wall_ref, exc)
    return None


def _fetch_playlist_via_camoucat(
    client: httpx.Client, cfg: SyncConfig, ref: PlaylistRef
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch full playlist tracks via Camoucat's authenticated VK browser session."""
    if not cfg.camoucat_base_url:
        return "", []
    headers: dict[str, str] = {}
    if cfg.camoucat_auth_token:
        headers["X-Camoucat-Token"] = cfg.camoucat_auth_token
    body: dict[str, Any] = {
        "owner_id": ref.owner_id,
        "playlist_id": ref.playlist_id,
        "access_hash": ref.access_hash,
        "timeout_s": 90,
    }
    if cfg.vk_proxy_url:
        body["proxy_url"] = cfg.vk_proxy_url
    try:
        resp = client.post(
            f"{cfg.camoucat_base_url}/vk/playlist",
            json=body,
            headers=headers,
            timeout=120.0,
        )
    except Exception as exc:
        logger.warning("Camoucat playlist request failed: %s", exc)
        return "", []
    if resp.status_code == 401:
        try:
            err = (resp.json() or {}).get("error") or "unauthorized"
        except Exception:
            err = "unauthorized"
        logger.warning(
            "Camoucat VK session unavailable (%s) — complete QR login on /vk/qr-login/start",
            err,
        )
        return "", []
    if resp.status_code >= 400:
        logger.warning("Camoucat playlist returned HTTP %s", resp.status_code)
        return "", []
    data = resp.json()
    if not isinstance(data, dict) or not data.get("ok"):
        return "", []
    title = str(data.get("title") or "").strip()
    tracks = [t for t in (data.get("tracks") or []) if isinstance(t, dict)]
    return title, tracks


def _download_hls_to_temp(m3u8_url: str, tmp_path: Path, ffmpeg_bin: str = "ffmpeg") -> int:
    if not is_safe_media_url(m3u8_url):
        raise ValueError("Refusing unsafe HLS URL")
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "https,tls,tcp,crypto,file",
        "-i",
        m3u8_url,
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "320k",
        "-f",
        "mp3",
        str(tmp_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:200]
        raise RuntimeError(f"ffmpeg HLS conversion failed (rc={proc.returncode}): {err}")
    total = tmp_path.stat().st_size if tmp_path.exists() else 0
    if total < 10_000:
        raise RuntimeError(f"Converted MP3 too small ({total} bytes)")
    return total


def _download_mp3_to_temp(client: httpx.Client, url: str, tmp_path: Path) -> int:
    if not is_safe_media_url(url):
        raise ValueError("Refusing unsafe audio URL")
    total = 0
    with client.stream("GET", url, timeout=120.0) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Audio download HTTP {resp.status_code}")
        with tmp_path.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=65536):
                fh.write(chunk)
                total += len(chunk)
                if total > 300 * 1024 * 1024:
                    raise RuntimeError("Audio file exceeds 300 MB safety cap")
    if total < 10_000:
        raise RuntimeError(f"Downloaded file too small ({total} bytes)")
    return total


def _refresh_rclone_and_plex(cfg: SyncConfig, refreshed_dirs: set[Path]) -> None:
    if not refreshed_dirs:
        return
    if cfg.rclone_rc_url:
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    f"{cfg.rclone_rc_url}/vfs/refresh",
                    json={"dir": cfg.vk_subdir, "recursive": "true"},
                )
                if resp.status_code >= 400:
                    logger.warning("rclone vfs/refresh returned HTTP %s", resp.status_code)
        except Exception as exc:
            logger.warning("rclone vfs/refresh failed: %s", exc)

    if not (cfg.plex_url and cfg.plex_token and cfg.plex_vk_section_id):
        logger.warning(
            "Skipping Plex refresh: PLEX_URL, PLEX_TOKEN, or PLEX_VK_SECTION_ID not set"
        )
        return

    vk_root = (cfg.music_path / cfg.vk_subdir).resolve()
    refresh_url = f"{cfg.plex_url}/library/sections/{cfg.plex_vk_section_id}/refresh"
    with httpx.Client(timeout=15.0) as client:
        for album_dir in sorted(refreshed_dirs):
            params: dict[str, str] = {"X-Plex-Token": cfg.plex_token}
            try:
                rel = album_dir.resolve().relative_to(vk_root)
                params["path"] = f"{cfg.plex_vk_mount_path}/{rel.as_posix()}"
            except ValueError:
                pass
            try:
                resp = client.get(refresh_url, params=params)
                if resp.status_code >= 400:
                    logger.warning("Plex refresh HTTP %s for %s", resp.status_code, album_dir)
                else:
                    logger.info("Triggered Plex refresh path=%s", params.get("path", "<all>"))
            except Exception as exc:
                logger.warning("Plex refresh failed for %s: %s", album_dir, exc)


def _sync_post(
    *,
    client: httpx.Client,
    cfg: SyncConfig,
    store: SyncStore,
    vk_root: Path,
    post: dict[str, Any],
    remaining_budget: int,
    verify_cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] | None = None,
) -> tuple[int, set[Path]]:
    attachments = post.get("attachments") or []
    has_video = any(att.get("type") == "video" for att in attachments)
    if cfg.skip_posts_with_video and has_video:
        return 0, set()

    audios = [att["audio"] for att in attachments if att.get("type") == "audio" and att.get("audio")]
    post_text = str(post.get("text") or "")
    if _CRASH_MIX_TAG_RE.search(post_text):
        return 0, set()
    post_ts = int(post.get("date") or time.time())
    meta = parse_post_metadata(post_text, post_ts)

    playlist_ref = _resolve_playlist_ref(client, cfg, post, post_text)
    if not audios and playlist_ref is None:
        return 0, set()

    # In zero-trust verify modes, release age is validated per track against catalog data.
    if cfg.verify_mode == "off" and is_release_too_old(meta.release_date, cfg.max_release_age_days):
        logger.debug(
            "Skipped old release (date=%s, max_age_days=%s): %s",
            meta.release_date,
            cfg.max_release_age_days,
            meta.release_title or "post",
        )
        return 0, set()

    playlist_title = ""
    if playlist_ref is not None and cfg.camoucat_base_url:
        pl_title, pl_tracks = _fetch_playlist_via_camoucat(client, cfg, playlist_ref)
        if pl_tracks and (not audios or len(pl_tracks) > len(audios)):
            logger.info(
                "Expanded album playlist %s_%s via camoucat (%s tracks vs %s attached)",
                playlist_ref.owner_id,
                playlist_ref.playlist_id,
                len(pl_tracks),
                len(audios),
            )
            audios = pl_tracks
            playlist_title = pl_title
    elif meta.has_full_album_link or playlist_ref is not None:
        logger.info(
            "Post references a full album/compilation link (camoucat unavailable; "
            "syncing up to %s attached audio tracks): %s",
            len(audios),
            meta.release_title or "album",
        )

    if not audios:
        return 0, set()

    # Filter out Extended versions, promo mixes, videos/sets, and unplayable tracks.
    eligible: list[dict[str, Any]] = []
    for a in audios:
        url = str(a.get("url") or "")
        if not url or "audio_api_unavailable" in url:
            continue
        is_hls = bool(a.get("is_hls")) or ".m3u8" in urlparse(url).path.lower()
        if is_hls and not cfg.ffmpeg_bin:
            continue
        duration = int(a.get("duration") or 0)
        artist = (str(a.get("artist") or "")).strip() or "Unknown Artist"
        title = (str(a.get("title") or "")).strip() or "Untitled"
        reason = is_excluded_audio(
            artist=artist,
            title=title,
            duration=duration,
            cfg=cfg,
            is_tracklist_post=meta.is_tracklist_post,
        )
        if reason:
            logger.debug("Skipped track (%s): %s - %s (%ss)", reason, artist, title, duration)
            continue
        eligible.append(a)

    if not eligible:
        return 0, set()

    distinct_primary = {extract_primary_artist(str(a.get("artist") or "")) for a in eligible}
    is_various_artists = len(distinct_primary) > 1
    group_size = len(eligible)
    effective_release_title = meta.release_title or playlist_title
    inbox_root = cfg.music_path / cfg.inbox_subdir

    post_photo_url = pick_best_photo_url(attachments)
    cover_cache: dict[str, tuple[bytes | None, str]] = {}
    cover_written_dirs: set[Path] = set()

    synced_count = 0
    touched_dirs: set[Path] = set()

    for seq, a in enumerate(eligible, start=1):
        if synced_count >= remaining_budget:
            break
        owner_id = a.get("owner_id")
        audio_id = a.get("id")
        url = str(a.get("url") or "")
        is_hls = bool(a.get("is_hls")) or ".m3u8" in urlparse(url).path.lower()
        raw_artist = (str(a.get("artist") or "")).strip() or "Unknown Artist"
        raw_title = (str(a.get("title") or "")).strip() or "Untitled"
        duration = int(a.get("duration") or 0)

        vk_track_id = f"{owner_id}_{audio_id}"
        dedup_key = normalize_dedup_key(raw_artist, raw_title)
        if store.is_synced(vk_track_id, dedup_key):
            continue

        verified: VerifiedTrackMeta | None = None
        if cfg.verify_mode != "off":
            verified = verify_track_itunes(
                client,
                artist=raw_artist,
                title=raw_title,
                duration=duration,
                countries=cfg.verify_countries,
                max_dur_diff_sec=cfg.verify_max_dur_diff_sec,
                cache=verify_cache,
            )

        if verified is not None:
            ver_dedup = normalize_dedup_key(verified.artist, verified.title)
            if store.is_synced(vk_track_id, ver_dedup):
                continue
            if is_release_too_old(verified.release_date, cfg.max_release_age_days):
                logger.info(
                    "Skipped old verified track (%s): %s - %s",
                    verified.release_date,
                    verified.artist,
                    verified.title,
                )
                continue
            if not matches_allowed_genres(verified.genre, cfg.verify_allowed_genres):
                logger.info(
                    "Skipped disallowed genre (%s): %s - %s",
                    verified.genre or "none",
                    verified.artist,
                    verified.title,
                )
                continue
            dedup_key = ver_dedup
            target_root = vk_root
            use_artist = verified.artist
            use_title = verified.title
            use_album_artist = verified.album_artist
            use_album = verified.album
            use_release_date = verified.release_date
            use_genres = [verified.genre] if verified.genre else []
            use_label = ""
            use_cover_url = verified.cover_url
            is_multi_album = bool(verified.track_total and verified.track_total > 1)
            use_track_no = verified.track_no if is_multi_album else None
            use_track_total = verified.track_total if is_multi_album else None
            write_folder_cover = is_multi_album
            notify_plex = True
            meta_src = f"itunes:{verified.country}:d{verified.dur_diff_sec}s"
        elif cfg.verify_mode == "strict":
            logger.info("Skipped unverified track (strict): %s - %s (%ss)", raw_artist, raw_title, duration)
            continue
        elif cfg.verify_mode == "inbox":
            target_root = inbox_root
            target_root.mkdir(parents=True, exist_ok=True)
            use_artist = raw_artist
            use_title = raw_title
            use_album_artist = extract_primary_artist(raw_artist)
            use_album = f"{sanitize_fs_component(raw_title, fallback='Track', max_len=80)} - Single"
            use_release_date = ""
            use_genres = []
            use_label = ""
            use_cover_url = ""
            use_track_no = None
            use_track_total = None
            write_folder_cover = False
            notify_plex = False
            meta_src = "inbox:unverified"
        else:
            target_root = vk_root
            use_artist = raw_artist
            use_title = raw_title
            use_album_artist = (
                "Various Artists" if is_various_artists else extract_primary_artist(raw_artist)
            )
            use_album = extract_album_name(
                post_text,
                artist_group_size=group_size,
                track_title=raw_title,
                year=meta.year,
                release_title=effective_release_title,
            )
            use_release_date = meta.release_date
            use_genres = meta.genres
            use_label = meta.label
            use_cover_url = post_photo_url
            use_track_no = seq if group_size > 1 else None
            use_track_total = group_size if group_size > 1 else None
            write_folder_cover = group_size > 1
            notify_plex = True
            meta_src = "vk_post"

        dest = build_track_dest_path(
            vk_root=target_root,
            primary_artist=use_album_artist,
            album=use_album,
            artist=use_artist,
            title=use_title,
            track_no=use_track_no,
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")

        try:
            cover_bytes: bytes | None = None
            cover_mime = "image/jpeg"
            if use_cover_url:
                if use_cover_url not in cover_cache:
                    cover_cache[use_cover_url] = _download_cover(client, use_cover_url)
                cover_bytes, cover_mime = cover_cache[use_cover_url]
            if is_hls:
                size_bytes = _download_hls_to_temp(url, tmp_path, cfg.ffmpeg_bin)
            else:
                size_bytes = _download_mp3_to_temp(client, url, tmp_path)
            write_id3_tags(
                tmp_path,
                title=use_title,
                artist=use_artist,
                album_artist=use_album_artist,
                album=use_album,
                release_date=use_release_date,
                genres=use_genres,
                label=use_label,
                track_no=use_track_no,
                track_total=use_track_total,
                cover_bytes=cover_bytes,
                cover_mime=cover_mime,
            )
            os.replace(tmp_path, dest)
            if write_folder_cover and cover_bytes and dest.parent not in cover_written_dirs:
                ext = ".png" if cover_mime == "image/png" else ".jpg"
                cover_file = dest.parent / f"cover{ext}"
                if not cover_file.exists():
                    cover_file.write_bytes(cover_bytes)
                cover_written_dirs.add(dest.parent)
            store.mark_synced(vk_track_id, dedup_key, str(dest))
            synced_count += 1
            if notify_plex:
                touched_dirs.add(dest.parent)
            logger.info(
                "Synced %s - %s | src=%s | album=%s | date=%s | label=%s | genres=%s | bytes=%s",
                use_artist,
                use_title,
                meta_src,
                use_album,
                use_release_date or "-",
                use_label or "-",
                ";".join(use_genres) or "-",
                size_bytes,
            )
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            logger.warning("Failed syncing %s - %s: %s", use_artist, use_title, exc)

    return synced_count, touched_dirs


def run_once(cfg: SyncConfig, store: SyncStore) -> int:
    if not cfg.vk_service_token or not cfg.public_targets:
        logger.info("VK_SERVICE_TOKEN or VK_PUBLIC_IDS not set — idle.")
        return 0

    vk_root = cfg.music_path / cfg.vk_subdir
    vk_root.mkdir(parents=True, exist_ok=True)

    client_kwargs: dict[str, Any] = {"timeout": 30.0, "follow_redirects": True}
    if cfg.vk_proxy_url:
        client_kwargs["proxy"] = cfg.vk_proxy_url

    total_synced = 0
    touched_dirs: set[Path] = set()
    verify_cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] = {}
    with httpx.Client(**client_kwargs) as client:
        for idx, target in enumerate(cfg.public_targets, start=1):
            if total_synced >= cfg.max_tracks_per_run:
                break
            try:
                posts = _fetch_wall_posts(client, cfg, target)
            except Exception as exc:
                logger.warning("Failed fetching wall for target #%s: %s", idx, exc)
                continue
            for post in posts:
                if total_synced >= cfg.max_tracks_per_run:
                    break
                added, dirs = _sync_post(
                    client=client,
                    cfg=cfg,
                    store=store,
                    vk_root=vk_root,
                    post=post,
                    remaining_budget=cfg.max_tracks_per_run - total_synced,
                    verify_cache=verify_cache,
                )
                total_synced += added
                touched_dirs.update(dirs)

    _refresh_rclone_and_plex(cfg, touched_dirs)
    return total_synced


def main() -> None:
    cfg = load_config()
    stop_event = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    store = SyncStore(cfg.data_dir / "vk_sync.db")
    logger.info(
        "Started vk-sync (targets=%s, interval=%ss, max_per_run=%s, skip_extended=%s, root=%s/%s)",
        len(cfg.public_targets),
        cfg.interval_seconds,
        cfg.max_tracks_per_run,
        cfg.skip_extended,
        cfg.music_path,
        cfg.vk_subdir,
    )
    try:
        while not stop_event.is_set():
            try:
                count = run_once(cfg, store)
                if count > 0:
                    logger.info("Cycle complete: synced %s new track(s)", count)
            except Exception as exc:
                logger.exception("Unexpected error during sync cycle: %s", exc)
            stop_event.wait(cfg.interval_seconds)
    finally:
        store.close()
        logger.info("Stopped vk-sync cleanly")


if __name__ == "__main__":
    main()
