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
import json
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

# Zero-trust external verification (iTunes Search API + Deezer API fallback)
_REMIX_VARIANT_RE = re.compile(
    r"\b(?:remix|bootleg|flip|vip|rework|recut|reboot|mashup)\b", re.IGNORECASE
)
_FEAT_TAIL_RE = re.compile(r"\s*(?:feat\.?|ft\.?|with)\s+.*$", re.IGNORECASE)
_FEAT_PARENS_RE = re.compile(
    r"\s*[\[(]\s*(?:feat|ft)\.?\s+[^\]\)]*[\])]", re.IGNORECASE
)
_ARTIST_COUNTRY_TAG_RE = re.compile(r"\s*\([A-Z]{2,3}\)\s*$")
_MIX_SUFFIX_PARENS_RE = re.compile(
    r"\s*[\[(]\s*(?:original|extended|radio)\s*(?:mix|edit|version)?\s*[\])]",
    re.IGNORECASE,
)
_BROAD_VERSION_PARENS_RE = re.compile(
    r"\s*[\[(][^\]\)]*(?:mix|edit|version|remix|rework|reprise|vip|dub|club|instrumental|acoustic|live|deluxe|bonus)[^\]\)]*[\])]",
    re.IGNORECASE,
)
_RELEASE_SINGLE_RE = re.compile(r"(?:\s-\s+single|\(\s*single\s*\)|\bsingle\s*$)", re.IGNORECASE)
_RELEASE_EP_RE = re.compile(r"\bEP\b")
_RELEASE_LP_RE = re.compile(
    r"(?:\bLP\b|\balbum\b|\bcompilation\b|\bmixtape\b|\bsoundtrack\b|\banthology\b)",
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
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "camoucat"})
_ITUNES_COOLDOWN_UNTIL = 0.0
_DEEZER_COOLDOWN_UNTIL = 0.0
_LAST_ITUNES_REQ_TS = 0.0
_LAST_DEEZER_REQ_TS = 0.0


def _pace_request(last_ts: float, delay_sec: float) -> float:
    now = time.monotonic()
    if delay_sec > 0.0 and last_ts > 0.0:
        wait_s = delay_sec - (now - last_ts)
        if wait_s > 0.0:
            time.sleep(wait_s)
            now = time.monotonic()
    return now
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
    verify_enable_deezer: bool = True
    catalog_delay_sec: float = 0.25
    inbox_subdir: str = "_inbox"
    plex_auto_categorize: bool = True
    plex_collection_single: str = "Синглы"
    plex_collection_ep: str = "EP"
    plex_collection_lp: str = "LP"
    plex_playlist_single: str = ""
    plex_playlist_ep: str = ""
    plex_playlist_lp: str = ""
    plex_playlist_all: str = ""
    plex_tag_mood_from_genre: bool = False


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
    label: str = ""
    record_type: str = ""


@dataclass
class ReleaseInfo:
    """Release-level metadata collected during sync for post-publish Plex categorization."""

    album_dir: Path
    album: str
    release_type: str  # "single" | "ep" | "lp"
    genres: list[str]
    label: str
    track_filenames: set[str]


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


def _env_float(name: str, default: float, *, lo: float, hi: float) -> float:
    raw = _env_str(name)
    try:
        val = float(raw) if raw else default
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
        verify_enable_deezer=_env_bool("VK_VERIFY_DEEZER", True),
        catalog_delay_sec=_env_float("VK_CATALOG_DELAY_SEC", 0.25, lo=0.0, hi=5.0),
        inbox_subdir=_env_str("VK_INBOX_SUBDIR", "_inbox").strip("/") or "_inbox",
        plex_auto_categorize=_env_bool("PLEX_AUTO_CATEGORIZE", True),
        plex_collection_single=_env_str("PLEX_COLLECTION_SINGLE", "Синглы"),
        plex_collection_ep=_env_str("PLEX_COLLECTION_EP", "EP"),
        plex_collection_lp=_env_str("PLEX_COLLECTION_LP", "LP"),
        plex_playlist_single=_env_str("PLEX_PLAYLIST_SINGLE"),
        plex_playlist_ep=_env_str("PLEX_PLAYLIST_EP"),
        plex_playlist_lp=_env_str("PLEX_PLAYLIST_LP"),
        plex_playlist_all=_env_str("PLEX_PLAYLIST_ALL"),
        plex_tag_mood_from_genre=_env_bool("PLEX_TAG_MOOD_FROM_GENRE", False),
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


def _clean_artist_for_search(artist: str) -> str:
    cleaned = _FEAT_TAIL_RE.sub("", artist or "")
    cleaned = re.split(r"[,;&/]", cleaned)[0].strip() if cleaned else ""
    cleaned = _ARTIST_COUNTRY_TAG_RE.sub("", cleaned).strip()
    cleaned = re.split(r"\s+(?:x|vs\.?|b2b|with)\s+", cleaned, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    cleaned = _ARTIST_COUNTRY_TAG_RE.sub("", cleaned).strip()
    return _MULTI_SPACE.sub(" ", cleaned).strip()


def _build_itunes_query(artist: str, title: str) -> str:
    clean_artist = _clean_artist_for_search(artist)
    clean_title = _FEAT_PARENS_RE.sub("", title or "")
    clean_title = _MIX_SUFFIX_PARENS_RE.sub("", clean_title).strip()
    return _MULTI_SPACE.sub(" ", f"{clean_artist} {clean_title}").strip()


def _build_catalog_queries(artist: str, title: str) -> list[str]:
    """Build ordered, deduplicated search queries from exact to simplified."""
    primary = _build_itunes_query(artist, title)
    simple_artist = _clean_artist_for_search(artist)
    simple_title = _FEAT_PARENS_RE.sub("", title or "")
    simple_title = _BROAD_VERSION_PARENS_RE.sub("", simple_title).strip()
    raw_candidates = [
        primary,
        _MULTI_SPACE.sub(" ", f"{simple_artist} {simple_title}").strip(),
    ]
    seen: set[str] = set()
    out: list[str] = []
    for q in raw_candidates:
        key = q.lower()
        if q and key not in seen:
            seen.add(key)
            out.append(q)
    return out


def _upgrade_itunes_artwork_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or not is_safe_media_url(raw):
        return ""
    upgraded = _ITUNES_ARTWORK_SIZE_RE.sub(r"/600x600bb.\1", raw)
    return upgraded if is_safe_media_url(upgraded) else raw


def _score_catalog_candidate(
    vk_artist: str,
    vk_title: str,
    vk_duration: int,
    cand_artist: str,
    cand_title: str,
    cand_dur: int,
    *,
    max_dur_diff_sec: int = 5,
) -> tuple[float, int]:
    if cand_dur <= 0:
        return -1.0, 999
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


def _score_itunes_candidate(
    vk_artist: str,
    vk_title: str,
    vk_duration: int,
    item: dict[str, Any],
    *,
    max_dur_diff_sec: int = 5,
) -> tuple[float, int]:
    cand_ms = int(item.get("trackTimeMillis") or 0)
    if cand_ms <= 0:
        return -1.0, 999
    return _score_catalog_candidate(
        vk_artist,
        vk_title,
        vk_duration,
        str(item.get("artistName") or ""),
        str(item.get("trackName") or ""),
        round(cand_ms / 1000),
        max_dur_diff_sec=max_dur_diff_sec,
    )


def _retry_after_sec(resp: Any, default: float = 5.0, cap: float = 30.0) -> float:
    headers = getattr(resp, "headers", None) or {}
    raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
    if raw:
        try:
            return max(1.0, min(cap, float(raw)))
        except ValueError:
            pass
    return default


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
    delay_sec: float = 0.0,
) -> VerifiedTrackMeta | None:
    """Resolve authoritative track metadata from iTunes Search API with duration guard."""
    global _ITUNES_COOLDOWN_UNTIL, _LAST_ITUNES_REQ_TS
    queries = _build_catalog_queries(artist, title)
    if not queries:
        return None
    cache_key = (queries[0].lower(), normalize_dedup_key(artist, title), duration)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    now = time.monotonic()
    if now < _ITUNES_COOLDOWN_UNTIL:
        logger.debug("iTunes cooldown active (%.1fs left), skipping %s - %s", _ITUNES_COOLDOWN_UNTIL - now, artist, title)
        return None

    best: VerifiedTrackMeta | None = None
    rate_limited = False
    for query in queries:
        for country in countries:
            _LAST_ITUNES_REQ_TS = _pace_request(_LAST_ITUNES_REQ_TS, delay_sec)
            url = (
                "https://itunes.apple.com/search"
                f"?country={quote(country)}&media=music&entity=song&limit=8&term={quote(query)}"
            )
            try:
                resp = client.get(url, timeout=10.0)
                if resp.status_code in (403, 429):
                    wait_s = _retry_after_sec(resp, default=15.0, cap=60.0)
                    _ITUNES_COOLDOWN_UNTIL = time.monotonic() + wait_s
                    logger.warning(
                        "iTunes rate-limited/blocked HTTP %s (country=%s) — cooling down for %.0fs",
                        resp.status_code,
                        country,
                        wait_s,
                    )
                    rate_limited = True
                    break
                if resp.status_code != 200:
                    logger.warning("iTunes search HTTP %s (country=%s, q=%s)", resp.status_code, country, query[:60])
                    continue
                results = (resp.json() or {}).get("results") or []
            except Exception as exc:
                logger.warning("iTunes verify lookup failed (%s, q=%s): %s", country, query[:50], exc)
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
                    source="itunes",
                )
                if best is None or candidate.score > best.score:
                    best = candidate
            if best is not None and best.score >= 0.72 and best.dur_diff_sec <= 2:
                break
        if rate_limited or (best is not None and best.score >= 0.72 and best.dur_diff_sec <= 2):
            break

    if cache is not None and not rate_limited:
        cache[cache_key] = best
    return best


def _fetch_deezer_album_detail(
    client: httpx.Client,
    alb_id: int,
    album_cache: dict[int, dict[str, Any]] | None,
    delay_sec: float,
) -> dict[str, Any]:
    global _LAST_DEEZER_REQ_TS
    if alb_id <= 0:
        return {}
    if album_cache is not None and alb_id in album_cache:
        return album_cache[alb_id]
    alb_detail: dict[str, Any] = {}
    try:
        _LAST_DEEZER_REQ_TS = _pace_request(_LAST_DEEZER_REQ_TS, delay_sec)
        aresp = client.get(f"https://api.deezer.com/album/{alb_id}", timeout=10.0)
        if aresp.status_code == 200:
            apayload = aresp.json() or {}
            if isinstance(apayload, dict) and not apayload.get("error"):
                alb_detail = apayload
    except Exception as exc:
        logger.debug("Deezer album lookup failed (id=%s): %s", alb_id, exc)
    if album_cache is not None:
        album_cache[alb_id] = alb_detail
    return alb_detail


def verify_track_deezer(
    client: httpx.Client,
    *,
    artist: str,
    title: str,
    duration: int,
    max_dur_diff_sec: int = 5,
    cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] | None = None,
    album_cache: dict[int, dict[str, Any]] | None = None,
    delay_sec: float = 0.0,
) -> VerifiedTrackMeta | None:
    """Fallback metadata verification via public Deezer API (no key required)."""
    global _DEEZER_COOLDOWN_UNTIL, _LAST_DEEZER_REQ_TS
    queries = _build_catalog_queries(artist, title)
    if not queries:
        return None
    cache_key = (f"dz:{queries[0].lower()}", normalize_dedup_key(artist, title), duration)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    now = time.monotonic()
    if now < _DEEZER_COOLDOWN_UNTIL:
        return None

    best_item: dict[str, Any] | None = None
    best_score = -1.0
    best_dur_diff = 999
    rate_limited = False
    for query in queries:
        _LAST_DEEZER_REQ_TS = _pace_request(_LAST_DEEZER_REQ_TS, delay_sec)
        url = f"https://api.deezer.com/search?q={quote(query)}&limit=8"
        try:
            resp = client.get(url, timeout=10.0)
            if resp.status_code in (403, 429):
                wait_s = _retry_after_sec(resp, default=10.0, cap=60.0)
                _DEEZER_COOLDOWN_UNTIL = time.monotonic() + wait_s
                logger.warning("Deezer rate-limited/blocked HTTP %s — cooling down for %.0fs", resp.status_code, wait_s)
                rate_limited = True
                break
            if resp.status_code != 200:
                logger.warning("Deezer search HTTP %s (q=%s)", resp.status_code, query[:60])
                continue
            payload = resp.json() or {}
            if isinstance(payload.get("error"), dict):
                err = payload["error"]
                code = err.get("code")
                if code == 4:
                    _DEEZER_COOLDOWN_UNTIL = time.monotonic() + 10.0
                    logger.warning("Deezer quota limit hit (code=4) — cooling down for 10s")
                    rate_limited = True
                    break
                continue
            results = payload.get("data") or []
        except Exception as exc:
            logger.warning("Deezer verify lookup failed (q=%s): %s", query[:50], exc)
            continue

        for item in results:
            if not isinstance(item, dict):
                continue
            cand_artist = str((item.get("artist") or {}).get("name") or "")
            cand_title = str(item.get("title") or "")
            cand_dur = int(item.get("duration") or 0)
            score, dur_diff = _score_catalog_candidate(
                artist,
                title,
                duration,
                cand_artist,
                cand_title,
                cand_dur,
                max_dur_diff_sec=max_dur_diff_sec,
            )
            if score < 0.55:
                continue
            if score > best_score:
                best_item = item
                best_score = score
                best_dur_diff = dur_diff
        if best_item is not None and best_score >= 0.72 and best_dur_diff <= 2:
            break

    result: VerifiedTrackMeta | None = None
    if best_item is not None:
        cand_artist = str((best_item.get("artist") or {}).get("name") or "").strip() or artist
        cand_title = str(best_item.get("title") or "").strip() or title
        alb = best_item.get("album") or {}
        alb_id_raw = alb.get("id")
        alb_id = int(alb_id_raw) if isinstance(alb_id_raw, int) and alb_id_raw > 0 else 0
        alb_detail = _fetch_deezer_album_detail(client, alb_id, album_cache, delay_sec)

        raw_alb_title = str(alb_detail.get("title") or alb.get("title") or "").strip()
        cand_album = sanitize_fs_component(
            raw_alb_title, fallback=f"{cand_title} - Single", max_len=90
        )
        alb_artist = str((alb_detail.get("artist") or {}).get("name") or "").strip() or extract_primary_artist(cand_artist)
        rel_date = str(alb_detail.get("release_date") or "")[:10]
        label = str(alb_detail.get("label") or "").strip()
        record_type = str(alb_detail.get("record_type") or "").strip().lower()
        genres_list = ((alb_detail.get("genres") or {}).get("data") or [])
        genre = str((genres_list[0] or {}).get("name") or "").strip() if genres_list else ""
        raw_cover = str(
            alb_detail.get("cover_xl")
            or alb_detail.get("cover_big")
            or alb.get("cover_xl")
            or alb.get("cover_big")
            or ""
        ).strip()
        cover_url = raw_cover if raw_cover and is_safe_media_url(raw_cover) else ""
        raw_tt = alb_detail.get("nb_tracks")
        tr_total = int(raw_tt) if isinstance(raw_tt, int) and raw_tt > 0 else None
        raw_tr = best_item.get("track_position")
        tr_no = int(raw_tr) if isinstance(raw_tr, int) and raw_tr > 0 else None
        result = VerifiedTrackMeta(
            artist=cand_artist,
            title=cand_title,
            album_artist=alb_artist,
            album=cand_album,
            release_date=rel_date,
            genre=genre,
            cover_url=cover_url,
            duration_sec=int(best_item.get("duration") or 0),
            country="DZ",
            score=round(best_score, 3),
            dur_diff_sec=best_dur_diff,
            track_no=tr_no,
            track_total=tr_total,
            source="deezer",
            label=label,
            record_type=record_type,
        )

    if cache is not None and not rate_limited:
        cache[cache_key] = result
    return result


def verify_track_catalog(
    client: httpx.Client,
    *,
    artist: str,
    title: str,
    duration: int,
    cfg: SyncConfig,
    cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] | None = None,
    album_cache: dict[int, dict[str, Any]] | None = None,
) -> VerifiedTrackMeta | None:
    """Try iTunes first, then fall back to Deezer when enabled."""
    hit = verify_track_itunes(
        client,
        artist=artist,
        title=title,
        duration=duration,
        countries=cfg.verify_countries,
        max_dur_diff_sec=cfg.verify_max_dur_diff_sec,
        cache=cache,
        delay_sec=cfg.catalog_delay_sec,
    )
    if hit is not None:
        return hit
    if not cfg.verify_enable_deezer:
        return None
    return verify_track_deezer(
        client,
        artist=artist,
        title=title,
        duration=duration,
        max_dur_diff_sec=cfg.verify_max_dur_diff_sec,
        cache=cache,
        album_cache=album_cache,
        delay_sec=cfg.catalog_delay_sec,
    )


def classify_release_type(
    *,
    album: str,
    track_total: int | None,
    group_size: int,
    record_type: str = "",
) -> str:
    """Classify a release into ``single``, ``ep``, or ``lp``."""
    rt = (record_type or "").strip().lower()
    if rt == "single":
        return "single"
    if rt == "ep":
        return "ep"
    if rt in ("album", "compile", "compilation"):
        return "lp"
    title = (album or "").strip()
    if _RELEASE_SINGLE_RE.search(title):
        return "single"
    if _RELEASE_EP_RE.search(title):
        return "ep"
    if _RELEASE_LP_RE.search(title):
        return "lp"
    count = max(int(track_total or 0), int(group_size or 0))
    if count <= 2:
        return "single"
    if count <= 6:
        return "ep"
    return "lp"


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


SKIPPED_OLD_TTL_S = 30 * 24 * 3600
SKIPPED_GENRE_TTL_S = 7 * 24 * 3600
CAMOUCAT_DONE_TTL_S = 7 * 24 * 3600
CAMOUCAT_URL_TTL_S = 3 * 3600
CAMOUCAT_EMPTY_TTL_S = 6 * 3600
CAMOUCAT_ERROR_TTL_S = 2 * 3600


class SyncStore:
    """Tiny WAL SQLite state store for deduplicating synced/skipped VK tracks and playlist cache."""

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
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS skipped_tracks (
                vk_track_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                max_age_days INTEGER NOT NULL,
                skipped_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS camoucat_playlists (
                playlist_key TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                tracks_json TEXT NOT NULL,
                status TEXT NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def is_synced(self, vk_track_id: str, dedup_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM synced_tracks WHERE vk_track_id = ? OR dedup_key = ? LIMIT 1",
            (vk_track_id, dedup_key),
        ).fetchone()
        return row is not None

    def is_skipped(
        self,
        vk_track_id: str,
        max_age_days: int,
        *,
        now_ts: float | None = None,
    ) -> bool:
        row = self._conn.execute(
            "SELECT reason, max_age_days, skipped_at FROM skipped_tracks WHERE vk_track_id = ?",
            (vk_track_id,),
        ).fetchone()
        if row is None:
            return False
        reason, cached_max_age, skipped_at = str(row[0]), int(row[1]), float(row[2])
        if reason.startswith("old:") and cached_max_age != max_age_days:
            return False
        ttl = SKIPPED_OLD_TTL_S if reason.startswith("old:") else SKIPPED_GENRE_TTL_S
        now = time.time() if now_ts is None else now_ts
        return (now - skipped_at) < ttl

    def mark_skipped(
        self,
        vk_track_id: str,
        reason: str,
        max_age_days: int,
        *,
        now_ts: float | None = None,
    ) -> None:
        ts = time.time() if now_ts is None else now_ts
        self._conn.execute(
            """
            INSERT OR REPLACE INTO skipped_tracks (vk_track_id, reason, max_age_days, skipped_at)
            VALUES (?, ?, ?, ?)
            """,
            (vk_track_id, reason, int(max_age_days), ts),
        )
        self._conn.commit()

    def get_camoucat_playlist(
        self,
        playlist_key: str,
    ) -> tuple[str, list[dict[str, Any]], str, float] | None:
        row = self._conn.execute(
            "SELECT title, tracks_json, status, fetched_at FROM camoucat_playlists WHERE playlist_key = ?",
            (playlist_key,),
        ).fetchone()
        if row is None:
            return None
        try:
            tracks = json.loads(row[1])
            if not isinstance(tracks, list):
                tracks = []
        except ValueError:
            tracks = []
        return str(row[0]), [t for t in tracks if isinstance(t, dict)], str(row[2]), float(row[3])

    def save_camoucat_playlist(
        self,
        playlist_key: str,
        title: str,
        tracks: list[dict[str, Any]],
        status: str,
        *,
        now_ts: float | None = None,
    ) -> None:
        ts = time.time() if now_ts is None else now_ts
        self._conn.execute(
            """
            INSERT OR REPLACE INTO camoucat_playlists (playlist_key, title, tracks_json, status, fetched_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (playlist_key, title, json.dumps(tracks, ensure_ascii=False), status, ts),
        )
        self._conn.commit()

    def mark_synced(self, vk_track_id: str, dedup_key: str, dest_path: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._conn.execute(
            """
            INSERT OR REPLACE INTO synced_tracks (vk_track_id, dedup_key, dest_path, synced_at)
            VALUES (?, ?, ?, ?)
            """,
            (vk_track_id, dedup_key, dest_path, now_iso),
        )
        self._conn.execute(
            "DELETE FROM skipped_tracks WHERE vk_track_id = ?",
            (vk_track_id,),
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
    client: httpx.Client,
    cfg: SyncConfig,
    ref: PlaylistRef,
    *,
    status_out: dict[str, str] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch full playlist tracks via Camoucat's authenticated VK browser session."""
    if not cfg.camoucat_base_url:
        if status_out is not None:
            status_out["status"] = "disabled"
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
    host = (urlparse(cfg.camoucat_base_url).hostname or "").lower()
    use_direct = bool(cfg.vk_proxy_url and host in _LOCAL_HOSTS)
    try:
        if use_direct:
            with httpx.Client(timeout=120.0) as local_client:
                resp = local_client.post(
                    f"{cfg.camoucat_base_url}/vk/playlist",
                    json=body,
                    headers=headers,
                    timeout=120.0,
                )
        else:
            resp = client.post(
                f"{cfg.camoucat_base_url}/vk/playlist",
                json=body,
                headers=headers,
                timeout=120.0,
            )
    except Exception as exc:
        logger.warning("Camoucat playlist request failed: %s", exc)
        if status_out is not None:
            status_out["status"] = "error"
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
        if status_out is not None:
            status_out["status"] = "auth"
        return "", []
    if resp.status_code >= 400:
        logger.warning("Camoucat playlist returned HTTP %s", resp.status_code)
        if status_out is not None:
            status_out["status"] = "error"
        return "", []
    data = resp.json()
    if not isinstance(data, dict) or not data.get("ok"):
        if status_out is not None:
            status_out["status"] = "error"
        return "", []
    title = str(data.get("title") or "").strip()
    tracks = [t for t in (data.get("tracks") or []) if isinstance(t, dict)]
    if status_out is not None:
        status_out["status"] = "ok" if tracks else "empty"
    return title, tracks


def _fetch_playlist_cached(
    client: httpx.Client,
    cfg: SyncConfig,
    store: SyncStore,
    ref: PlaylistRef,
    *,
    now_ts: float | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch VK playlist via Camoucat with persistent SQLite caching."""
    if not cfg.camoucat_base_url:
        return "", []
    now = time.time() if now_ts is None else now_ts
    playlist_key = f"{ref.owner_id}_{ref.playlist_id}"
    cached = store.get_camoucat_playlist(playlist_key)
    if cached is not None:
        c_title, c_tracks, c_status, fetched_at = cached
        age = now - fetched_at
        if c_status == "ok" and c_tracks:
            all_handled = all(
                store.is_synced(
                    f"{t.get('owner_id')}_{t.get('id')}",
                    normalize_dedup_key(
                        (str(t.get("artist") or "")).strip() or "Unknown Artist",
                        (str(t.get("title") or "")).strip() or "Untitled",
                    ),
                )
                or store.is_skipped(
                    f"{t.get('owner_id')}_{t.get('id')}",
                    cfg.max_release_age_days,
                    now_ts=now,
                )
                for t in c_tracks
            )
            if all_handled and age < CAMOUCAT_DONE_TTL_S:
                logger.debug("Camoucat cache hit (all handled): %s", playlist_key)
                return c_title, []
            if not all_handled and age < CAMOUCAT_URL_TTL_S:
                logger.debug("Camoucat cache hit (fresh URLs): %s", playlist_key)
                return c_title, c_tracks
        elif c_status == "empty" and age < CAMOUCAT_EMPTY_TTL_S:
            logger.debug("Camoucat cache hit (empty): %s", playlist_key)
            return c_title, []
        elif c_status == "error" and age < CAMOUCAT_ERROR_TTL_S:
            logger.debug("Camoucat cache hit (error): %s", playlist_key)
            return "", []

    status_box: dict[str, str] = {}
    title, tracks = _fetch_playlist_via_camoucat(client, cfg, ref, status_out=status_box)
    status = status_box.get("status", "")
    if status in ("ok", "empty", "error"):
        store.save_camoucat_playlist(playlist_key, title, tracks, status, now_ts=now)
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


def _plex_collection_name(cfg: SyncConfig, release_type: str) -> str:
    if release_type == "ep":
        return cfg.plex_collection_ep
    if release_type == "lp":
        return cfg.plex_collection_lp
    return cfg.plex_collection_single


def _plex_target_playlists(cfg: SyncConfig, release_type: str) -> list[str]:
    names: list[str] = []
    specific = (
        cfg.plex_playlist_ep
        if release_type == "ep"
        else cfg.plex_playlist_lp
        if release_type == "lp"
        else cfg.plex_playlist_single
    )
    for raw in (specific, cfg.plex_playlist_all):
        clean = (raw or "").strip()
        if clean and clean not in names:
            names.append(clean)
    return names


def _merge_plex_tags(existing_items: list[dict[str, Any]], new_tags: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in existing_items or []:
        tag = str((item or {}).get("tag") or "").strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            merged.append(tag)
    for raw in new_tags:
        tag = (raw or "").strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            merged.append(tag)
    return merged


def _plex_update_album_tags(
    client: httpx.Client,
    cfg: SyncConfig,
    album_key: str,
    *,
    collection: str = "",
    styles: list[str] | None = None,
    labels: list[str] | None = None,
    moods: list[str] | None = None,
) -> bool:
    headers = {"Accept": "application/json", "X-Plex-Token": cfg.plex_token}
    meta_resp = client.get(f"{cfg.plex_url}/library/metadata/{album_key}", headers=headers)
    if meta_resp.status_code >= 400:
        logger.warning("Plex album metadata HTTP %s for id=%s", meta_resp.status_code, album_key)
        return False
    meta_list = ((meta_resp.json() or {}).get("MediaContainer") or {}).get("Metadata") or []
    existing = meta_list[0] if meta_list and isinstance(meta_list[0], dict) else {}

    params: dict[str, str] = {
        "type": "9",
        "id": str(album_key),
        "X-Plex-Token": cfg.plex_token,
    }
    changed = False

    def _add_field(field_name: str, existing_key: str, incoming: list[str]) -> None:
        nonlocal changed
        clean_in = [t.strip() for t in incoming if t and t.strip()]
        if not clean_in:
            return
        cur_list = existing.get(existing_key) or []
        cur_lower = {str(x.get("tag") or "").strip().lower() for x in cur_list if isinstance(x, dict)}
        if all(t.lower() in cur_lower for t in clean_in):
            return
        merged = _merge_plex_tags(cur_list, clean_in)
        for i, val in enumerate(merged):
            params[f"{field_name}[{i}].tag.tag"] = val
        params[f"{field_name}.locked"] = "1"
        changed = True

    if collection:
        _add_field("collection", "Collection", [collection])
    if styles:
        _add_field("style", "Style", styles)
    if labels:
        _add_field("label", "Label", labels)
    if moods:
        _add_field("mood", "Mood", moods)

    if not changed:
        return False
    put_resp = client.put(
        f"{cfg.plex_url}/library/sections/{cfg.plex_vk_section_id}/all",
        params=params,
        headers=headers,
    )
    if put_resp.status_code >= 400:
        logger.warning("Plex tag update HTTP %s for album id=%s", put_resp.status_code, album_key)
        return False
    return True


def _plex_add_tracks_to_playlist(
    client: httpx.Client,
    cfg: SyncConfig,
    *,
    machine_id: str,
    playlist_title: str,
    track_keys: list[str],
    playlist_cache: dict[str, str],
    playlist_items_cache: dict[str, set[str]] | None = None,
) -> None:
    if not (machine_id and playlist_title and track_keys):
        return
    headers = {"Accept": "application/json", "X-Plex-Token": cfg.plex_token}
    pl_key = playlist_cache.get(playlist_title.lower(), "")
    if not pl_key:
        resp = client.get(
            f"{cfg.plex_url}/playlists",
            params={"playlistType": "audio", "X-Plex-Token": cfg.plex_token},
            headers=headers,
        )
        if resp.status_code == 200:
            for item in ((resp.json() or {}).get("MediaContainer") or {}).get("Metadata") or []:
                title = str(item.get("title") or "").strip()
                rkey = str(item.get("ratingKey") or "").strip()
                if title and rkey:
                    playlist_cache[title.lower()] = rkey
            pl_key = playlist_cache.get(playlist_title.lower(), "")

    item_uri = (
        f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/"
        + ",".join(track_keys)
    )
    if not pl_key:
        cresp = client.post(
            f"{cfg.plex_url}/playlists",
            params={
                "type": "audio",
                "title": playlist_title,
                "smart": "0",
                "uri": item_uri,
                "X-Plex-Token": cfg.plex_token,
            },
            headers=headers,
        )
        if cresp.status_code < 400:
            meta = ((cresp.json() or {}).get("MediaContainer") or {}).get("Metadata") or []
            if meta and meta[0].get("ratingKey"):
                new_pl_key = str(meta[0]["ratingKey"])
                playlist_cache[playlist_title.lower()] = new_pl_key
                if playlist_items_cache is not None:
                    playlist_items_cache[new_pl_key] = set(track_keys)
            logger.info("Created Plex playlist '%s' with %s track(s)", playlist_title, len(track_keys))
        else:
            logger.warning("Plex create playlist '%s' HTTP %s", playlist_title, cresp.status_code)
        return

    if playlist_items_cache is not None and pl_key in playlist_items_cache:
        existing_keys = playlist_items_cache[pl_key]
    else:
        existing_keys = set()
        iresp = client.get(
            f"{cfg.plex_url}/playlists/{pl_key}/items",
            params={"X-Plex-Token": cfg.plex_token},
            headers=headers,
        )
        if iresp.status_code == 200:
            for item in ((iresp.json() or {}).get("MediaContainer") or {}).get("Metadata") or []:
                rk = str(item.get("ratingKey") or "").strip()
                if rk:
                    existing_keys.add(rk)
            if playlist_items_cache is not None:
                playlist_items_cache[pl_key] = existing_keys
    new_keys = [k for k in track_keys if k not in existing_keys]
    if not new_keys:
        return
    add_uri = (
        f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/"
        + ",".join(new_keys)
    )
    aresp = client.put(
        f"{cfg.plex_url}/playlists/{pl_key}/items",
        params={"uri": add_uri, "X-Plex-Token": cfg.plex_token},
        headers=headers,
    )
    if aresp.status_code < 400:
        existing_keys.update(new_keys)
        logger.info("Added %s track(s) to Plex playlist '%s'", len(new_keys), playlist_title)
    else:
        logger.warning("Plex playlist append '%s' HTTP %s", playlist_title, aresp.status_code)


def _match_plex_tracks_by_prefix(
    tracks: list[dict[str, Any]],
    prefixes: dict[str, Any],
) -> dict[str, list[tuple[str, str]]]:
    """Map each matching Plex folder prefix to ``(album_rating_key, track_rating_key)`` pairs."""
    matched: dict[str, list[tuple[str, str]]] = {}
    for tr in tracks:
        rkey = str(tr.get("ratingKey") or "").strip()
        album_key = str(tr.get("parentRatingKey") or "").strip()
        if not (rkey and album_key):
            continue
        paths = [
            str(part.get("file") or "")
            for media in (tr.get("Media") or [])
            for part in (media.get("Part") or [])
        ]
        for fpath in paths:
            for prefix in prefixes:
                if fpath.startswith(prefix):
                    matched.setdefault(prefix, []).append((album_key, rkey))
    return matched


def _apply_plex_categorization(
    cfg: SyncConfig,
    release_meta: dict[Path, ReleaseInfo],
    *,
    poll_delays: tuple[float, ...] = (2.0, 4.0, 6.0),
    client: httpx.Client | None = None,
) -> int:
    """Poll Plex after library refresh and attach Collection, Style, Label, Mood, and Playlists."""
    if not (
        cfg.plex_auto_categorize
        and cfg.plex_url
        and cfg.plex_token
        and cfg.plex_vk_section_id
        and release_meta
    ):
        return 0

    vk_root = (cfg.music_path / cfg.vk_subdir).resolve()
    pending: dict[str, ReleaseInfo] = {}
    for album_dir, info in release_meta.items():
        try:
            rel = album_dir.resolve().relative_to(vk_root).as_posix()
        except ValueError:
            continue
        pending[f"{cfg.plex_vk_mount_path}/{rel}".rstrip("/") + "/"] = info
    if not pending:
        return 0

    headers = {"Accept": "application/json", "X-Plex-Token": cfg.plex_token}
    owns_client = client is None
    cli = client if client is not None else httpx.Client(timeout=20.0)
    categorized = 0
    try:
        machine_id = ""
        try:
            id_resp = cli.get(f"{cfg.plex_url}/identity", headers=headers)
            if id_resp.status_code == 200:
                machine_id = str(
                    ((id_resp.json() or {}).get("MediaContainer") or {}).get("machineIdentifier") or ""
                )
        except Exception as exc:
            logger.debug("Plex /identity lookup failed: %s", exc)

        playlist_cache: dict[str, str] = {}
        playlist_items_cache: dict[str, set[str]] = {}
        matched_albums: dict[str, tuple[ReleaseInfo, list[str]]] = {}

        for attempt, wait_s in enumerate(poll_delays):
            if not pending:
                break
            if wait_s > 0:
                time.sleep(wait_s)
            try:
                resp = cli.get(
                    f"{cfg.plex_url}/library/sections/{cfg.plex_vk_section_id}/all",
                    params={
                        "type": "10",
                        "sort": "addedAt:desc",
                        "X-Plex-Container-Size": "250",
                        "X-Plex-Token": cfg.plex_token,
                    },
                    headers=headers,
                )
                if resp.status_code >= 400:
                    logger.warning("Plex track scan HTTP %s", resp.status_code)
                    continue
                tracks = ((resp.json() or {}).get("MediaContainer") or {}).get("Metadata") or []
            except Exception as exc:
                logger.warning("Plex track scan failed (attempt %s): %s", attempt + 1, exc, exc_info=True)
                continue

            prefix_to_tracks = _match_plex_tracks_by_prefix(tracks, pending)
            for prefix in list(pending.keys()):
                hits = prefix_to_tracks.get(prefix)
                if not hits:
                    continue
                info = pending.pop(prefix)
                album_key = hits[0][0]
                track_keys = list(dict.fromkeys(rk for _, rk in hits))
                matched_albums[album_key] = (info, track_keys)

        for album_key, (info, track_keys) in matched_albums.items():
            col = _plex_collection_name(cfg, info.release_type)
            styles = list(info.genres[:4]) if info.genres else []
            labels = [info.label] if info.label else []
            moods = list(info.genres[:3]) if (cfg.plex_tag_mood_from_genre and info.genres) else []
            try:
                updated = _plex_update_album_tags(
                    cli,
                    cfg,
                    album_key,
                    collection=col,
                    styles=styles,
                    labels=labels,
                    moods=moods,
                )
                if updated:
                    categorized += 1
                    logger.info(
                        "Categorized Plex album id=%s '%s' -> collection='%s' type=%s label='%s' styles=%s",
                        album_key,
                        info.album,
                        col or "-",
                        info.release_type,
                        info.label or "-",
                        ";".join(styles) or "-",
                    )
                for pl_title in _plex_target_playlists(cfg, info.release_type):
                    _plex_add_tracks_to_playlist(
                        cli,
                        cfg,
                        machine_id=machine_id,
                        playlist_title=pl_title,
                        track_keys=track_keys,
                        playlist_cache=playlist_cache,
                        playlist_items_cache=playlist_items_cache,
                    )
            except Exception as exc:
                logger.warning(
                    "Plex categorization failed for album id=%s: %s",
                    album_key,
                    exc,
                    exc_info=True,
                )

        if pending:
            logger.info("Plex categorization deferred (%s dir(s) not indexed yet)", len(pending))
    finally:
        if owns_client:
            cli.close()
    return categorized


def _refresh_rclone_and_plex(
    cfg: SyncConfig,
    refreshed_dirs: set[Path],
    release_meta: dict[Path, ReleaseInfo] | None = None,
) -> None:
    if not refreshed_dirs:
        return
    with httpx.Client(timeout=20.0) as client:
        if cfg.rclone_rc_url:
            try:
                resp = client.post(
                    f"{cfg.rclone_rc_url}/vfs/refresh",
                    json={"dir": cfg.vk_subdir, "recursive": "true"},
                    timeout=10.0,
                )
                if resp.status_code >= 400:
                    logger.warning("rclone vfs/refresh returned HTTP %s", resp.status_code)
            except Exception as exc:
                logger.warning("rclone vfs/refresh failed: %s", exc, exc_info=True)

        if not (cfg.plex_url and cfg.plex_token and cfg.plex_vk_section_id):
            logger.warning(
                "Skipping Plex refresh: PLEX_URL, PLEX_TOKEN, or PLEX_VK_SECTION_ID not set"
            )
            return

        vk_root = (cfg.music_path / cfg.vk_subdir).resolve()
        refresh_url = f"{cfg.plex_url}/library/sections/{cfg.plex_vk_section_id}/refresh"
        for album_dir in sorted(refreshed_dirs):
            params: dict[str, str] = {"X-Plex-Token": cfg.plex_token}
            try:
                rel = album_dir.resolve().relative_to(vk_root)
                params["path"] = f"{cfg.plex_vk_mount_path}/{rel.as_posix()}"
            except ValueError:
                pass
            try:
                resp = client.get(refresh_url, params=params, timeout=15.0)
                if resp.status_code >= 400:
                    logger.warning("Plex refresh HTTP %s for %s", resp.status_code, album_dir)
                else:
                    logger.info("Triggered Plex refresh path=%s", params.get("path", "<all>"))
            except Exception as exc:
                logger.warning("Plex refresh failed for %s: %s", album_dir, exc)

        if release_meta:
            _apply_plex_categorization(cfg, release_meta, client=client)


def _filter_eligible_audios(
    audios: list[dict[str, Any]],
    cfg: SyncConfig,
    *,
    is_tracklist_post: bool,
) -> list[dict[str, Any]]:
    """Filter out unavailable, excluded, or unsupported HLS audio items."""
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
            is_tracklist_post=is_tracklist_post,
        )
        if reason:
            logger.debug("Skipped track (%s): %s - %s (%ss)", reason, artist, title, duration)
            continue
        eligible.append(a)
    return eligible


def _resolve_track_plan(
    *,
    cfg: SyncConfig,
    store: SyncStore,
    vk_track_id: str,
    raw_artist: str,
    raw_title: str,
    duration: int,
    verified: VerifiedTrackMeta | None,
    vk_root: Path,
    inbox_root: Path,
    post_text: str,
    meta: Any,
    effective_release_title: str,
    post_photo_url: str,
    is_various_artists: bool,
    group_size: int,
    seq: int,
) -> dict[str, Any] | None:
    """Resolve destination, tags, and Plex notification flags for a single audio item."""
    if verified is not None:
        ver_dedup = normalize_dedup_key(verified.artist, verified.title)
        if store.is_synced(vk_track_id, ver_dedup):
            return None
        if is_release_too_old(verified.release_date, cfg.max_release_age_days):
            store.mark_skipped(vk_track_id, f"old:{verified.release_date}", cfg.max_release_age_days)
            logger.info("Skipped old verified track (%s): %s - %s", verified.release_date, verified.artist, verified.title)
            return None
        if not matches_allowed_genres(verified.genre, cfg.verify_allowed_genres):
            store.mark_skipped(vk_track_id, f"genre:{verified.genre or 'none'}", cfg.max_release_age_days)
            logger.info("Skipped disallowed genre (%s): %s - %s", verified.genre or "none", verified.artist, verified.title)
            return None
        is_multi = bool(verified.track_total and verified.track_total > 1)
        return {
            "dedup_key": ver_dedup,
            "target_root": vk_root,
            "artist": verified.artist,
            "title": verified.title,
            "album_artist": verified.album_artist,
            "album": verified.album,
            "release_date": verified.release_date,
            "genres": [verified.genre] if verified.genre else [],
            "label": verified.label or "",
            "cover_url": verified.cover_url,
            "track_no": verified.track_no if is_multi else None,
            "track_total": verified.track_total if is_multi else None,
            "write_folder_cover": is_multi,
            "notify_plex": True,
            "meta_src": f"{verified.source}:{verified.country}:d{verified.dur_diff_sec}s",
            "record_type": verified.record_type,
        }
    if cfg.verify_mode == "strict":
        logger.info("Skipped unverified track (strict): %s - %s (%ss)", raw_artist, raw_title, duration)
        return None
    if cfg.verify_mode == "inbox":
        inbox_root.mkdir(parents=True, exist_ok=True)
        return {
            "dedup_key": normalize_dedup_key(raw_artist, raw_title),
            "target_root": inbox_root,
            "artist": raw_artist,
            "title": raw_title,
            "album_artist": extract_primary_artist(raw_artist),
            "album": f"{sanitize_fs_component(raw_title, fallback='Track', max_len=80)} - Single",
            "release_date": "",
            "genres": [],
            "label": "",
            "cover_url": "",
            "track_no": None,
            "track_total": None,
            "write_folder_cover": False,
            "notify_plex": False,
            "meta_src": "inbox:unverified",
            "record_type": "",
        }
    return {
        "dedup_key": normalize_dedup_key(raw_artist, raw_title),
        "target_root": vk_root,
        "artist": raw_artist,
        "title": raw_title,
        "album_artist": "Various Artists" if is_various_artists else extract_primary_artist(raw_artist),
        "album": extract_album_name(
            post_text,
            artist_group_size=group_size,
            track_title=raw_title,
            year=meta.year,
            release_title=effective_release_title,
        ),
        "release_date": meta.release_date,
        "genres": meta.genres,
        "label": meta.label,
        "cover_url": post_photo_url,
        "track_no": seq if group_size > 1 else None,
        "track_total": group_size if group_size > 1 else None,
        "write_folder_cover": group_size > 1,
        "notify_plex": True,
        "meta_src": "vk_post",
        "record_type": "",
    }


def _record_release_meta(
    release_meta_out: dict[Path, ReleaseInfo],
    dest: Path,
    plan: dict[str, Any],
    group_size: int,
) -> None:
    rel_type = classify_release_type(
        album=plan["album"],
        track_total=plan["track_total"],
        group_size=group_size,
        record_type=plan["record_type"],
    )
    existing = release_meta_out.get(dest.parent)
    if existing is None:
        release_meta_out[dest.parent] = ReleaseInfo(
            album_dir=dest.parent,
            album=plan["album"],
            release_type=rel_type,
            genres=list(plan["genres"]),
            label=plan["label"],
            track_filenames={dest.name},
        )
        return
    existing.track_filenames.add(dest.name)
    for g in plan["genres"]:
        if g and g not in existing.genres:
            existing.genres.append(g)
    if not existing.label and plan["label"]:
        existing.label = plan["label"]
    rank = {"single": 0, "ep": 1, "lp": 2}
    if rank.get(rel_type, 0) > rank.get(existing.release_type, 0):
        existing.release_type = rel_type


def _sync_post(
    *,
    client: httpx.Client,
    cfg: SyncConfig,
    store: SyncStore,
    vk_root: Path,
    post: dict[str, Any],
    remaining_budget: int,
    verify_cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] | None = None,
    album_cache: dict[int, dict[str, Any]] | None = None,
    release_meta_out: dict[Path, ReleaseInfo] | None = None,
) -> tuple[int, set[Path]]:
    attachments = post.get("attachments") or []
    if cfg.skip_posts_with_video and any(att.get("type") == "video" for att in attachments):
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

    if cfg.verify_mode == "off" and is_release_too_old(meta.release_date, cfg.max_release_age_days):
        logger.debug("Skipped old release (date=%s, max_age_days=%s): %s", meta.release_date, cfg.max_release_age_days, meta.release_title or "post")
        return 0, set()

    playlist_title = ""
    if playlist_ref is not None and cfg.camoucat_base_url:
        pl_title, pl_tracks = _fetch_playlist_cached(client, cfg, store, playlist_ref)
        if pl_tracks and (not audios or len(pl_tracks) > len(audios)):
            logger.info("Expanded album playlist %s_%s via camoucat (%s tracks vs %s attached)", playlist_ref.owner_id, playlist_ref.playlist_id, len(pl_tracks), len(audios))
            audios = pl_tracks
            playlist_title = pl_title
    elif meta.has_full_album_link or playlist_ref is not None:
        logger.info("Post references a full album/compilation link (camoucat unavailable; syncing up to %s attached audio tracks): %s", len(audios), meta.release_title or "album")

    if not audios:
        return 0, set()

    eligible = _filter_eligible_audios(audios, cfg, is_tracklist_post=meta.is_tracklist_post)
    if not eligible:
        return 0, set()

    is_various_artists = len({extract_primary_artist(str(a.get("artist") or "")) for a in eligible}) > 1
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
        url = str(a.get("url") or "")
        is_hls = bool(a.get("is_hls")) or ".m3u8" in urlparse(url).path.lower()
        raw_artist = (str(a.get("artist") or "")).strip() or "Unknown Artist"
        raw_title = (str(a.get("title") or "")).strip() or "Untitled"
        duration = int(a.get("duration") or 0)
        vk_track_id = f"{a.get('owner_id')}_{a.get('id')}"
        if store.is_synced(vk_track_id, normalize_dedup_key(raw_artist, raw_title)):
            continue
        if store.is_skipped(vk_track_id, cfg.max_release_age_days):
            continue

        verified: VerifiedTrackMeta | None = None
        if cfg.verify_mode != "off":
            verified = verify_track_catalog(
                client,
                artist=raw_artist,
                title=raw_title,
                duration=duration,
                cfg=cfg,
                cache=verify_cache,
                album_cache=album_cache,
            )

        plan = _resolve_track_plan(
            cfg=cfg,
            store=store,
            vk_track_id=vk_track_id,
            raw_artist=raw_artist,
            raw_title=raw_title,
            duration=duration,
            verified=verified,
            vk_root=vk_root,
            inbox_root=inbox_root,
            post_text=post_text,
            meta=meta,
            effective_release_title=effective_release_title,
            post_photo_url=post_photo_url,
            is_various_artists=is_various_artists,
            group_size=group_size,
            seq=seq,
        )
        if plan is None:
            continue

        dest = build_track_dest_path(
            vk_root=plan["target_root"],
            primary_artist=plan["album_artist"],
            album=plan["album"],
            artist=plan["artist"],
            title=plan["title"],
            track_no=plan["track_no"],
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
        try:
            cover_bytes: bytes | None = None
            cover_mime = "image/jpeg"
            if plan["cover_url"]:
                if plan["cover_url"] not in cover_cache:
                    cover_cache[plan["cover_url"]] = _download_cover(client, plan["cover_url"])
                cover_bytes, cover_mime = cover_cache[plan["cover_url"]]
            size_bytes = (
                _download_hls_to_temp(url, tmp_path, cfg.ffmpeg_bin)
                if is_hls
                else _download_mp3_to_temp(client, url, tmp_path)
            )
            write_id3_tags(
                tmp_path,
                title=plan["title"],
                artist=plan["artist"],
                album_artist=plan["album_artist"],
                album=plan["album"],
                release_date=plan["release_date"],
                genres=plan["genres"],
                label=plan["label"],
                track_no=plan["track_no"],
                track_total=plan["track_total"],
                cover_bytes=cover_bytes,
                cover_mime=cover_mime,
            )
            os.replace(tmp_path, dest)
            if plan["write_folder_cover"] and cover_bytes and dest.parent not in cover_written_dirs:
                ext = ".png" if cover_mime == "image/png" else ".jpg"
                cover_file = dest.parent / f"cover{ext}"
                if not cover_file.exists():
                    cover_file.write_bytes(cover_bytes)
                cover_written_dirs.add(dest.parent)
            store.mark_synced(vk_track_id, plan["dedup_key"], str(dest))
            synced_count += 1
            if plan["notify_plex"]:
                touched_dirs.add(dest.parent)
                if release_meta_out is not None:
                    _record_release_meta(release_meta_out, dest, plan, group_size)
            logger.info(
                "Synced %s - %s | src=%s | album=%s | date=%s | label=%s | genres=%s | bytes=%s",
                plan["artist"], plan["title"], plan["meta_src"], plan["album"],
                plan["release_date"] or "-", plan["label"] or "-",
                ";".join(plan["genres"]) or "-", size_bytes,
            )
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            logger.warning("Failed syncing %s - %s: %s", plan["artist"], plan["title"], exc, exc_info=True)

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
    release_meta: dict[Path, ReleaseInfo] = {}
    verify_cache: dict[tuple[str, str, int], VerifiedTrackMeta | None] = {}
    album_cache: dict[int, dict[str, Any]] = {}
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
                    album_cache=album_cache,
                    release_meta_out=release_meta,
                )
                total_synced += added
                touched_dirs.update(dirs)

    _refresh_rclone_and_plex(cfg, touched_dirs, release_meta=release_meta)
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
