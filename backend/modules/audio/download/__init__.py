"""Media security, stream resolvers, yt-dlp strategies, and ffmpeg pipeline."""

from __future__ import annotations

from .bbc import (
    BBC_MEDIASETS,
    _bbc_fetch_json,
    bbc_fetch_json,
    download_bbc_stream_fallback,
    normalize_bbc_url,
    resolve_bbc_audio_stream,
)
from .downloader import PreparedAudioResult, download_and_prepare_audio
from .ffmpeg_tools import (
    _run_cmd,
    load_artwork_bytes,
    prepare_artwork_files,
    probe_duration_seconds,
    run_cmd,
    select_bitrate_kbps,
)
from .hearthis import (
    _extract_hearthis_attrs,
    _fetch_hearthis_api,
    _fetch_hearthis_embed,
    download_direct_audio_stream,
    extract_hearthis_attrs,
    fetch_hearthis_api,
    fetch_hearthis_embed,
    resolve_hearthis_audio_candidates,
)
from .security import (
    ALLOWED_MEDIA_HOSTS,
    BROWSER_USER_AGENT,
    _is_private_ip_or_loopback,
    _is_safe_http_url,
    is_private_ip_or_loopback,
    is_safe_http_url,
    resolve_safe_download_path,
    sanitize_job_file_id,
    validate_external_media_url,
)
from .strategies import (
    YOUTUBE_AUTH_COOKIE_NAMES,
    build_download_strategies,
    find_yt_dlp_cmd,
    inspect_youtube_cookies_file,
)

__all__ = [
    "ALLOWED_MEDIA_HOSTS",
    "BBC_MEDIASETS",
    "BROWSER_USER_AGENT",
    "YOUTUBE_AUTH_COOKIE_NAMES",
    "PreparedAudioResult",
    "_bbc_fetch_json",
    "_extract_hearthis_attrs",
    "_fetch_hearthis_api",
    "_fetch_hearthis_embed",
    "_is_private_ip_or_loopback",
    "_is_safe_http_url",
    "_run_cmd",
    "bbc_fetch_json",
    "build_download_strategies",
    "download_and_prepare_audio",
    "download_bbc_stream_fallback",
    "download_direct_audio_stream",
    "extract_hearthis_attrs",
    "fetch_hearthis_api",
    "fetch_hearthis_embed",
    "find_yt_dlp_cmd",
    "inspect_youtube_cookies_file",
    "is_private_ip_or_loopback",
    "is_safe_http_url",
    "load_artwork_bytes",
    "normalize_bbc_url",
    "prepare_artwork_files",
    "probe_duration_seconds",
    "resolve_bbc_audio_stream",
    "resolve_hearthis_audio_candidates",
    "resolve_safe_download_path",
    "run_cmd",
    "sanitize_job_file_id",
    "select_bitrate_kbps",
    "validate_external_media_url",
]
