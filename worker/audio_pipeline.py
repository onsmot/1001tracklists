"""Backwards-compatible facade for :mod:`worker.media`."""

from __future__ import annotations

from .media import (  # noqa: F401
    ALLOWED_MEDIA_HOSTS,
    BBC_MEDIASETS,
    BROWSER_USER_AGENT,
    YOUTUBE_AUTH_COOKIE_NAMES,
    PreparedAudioResult,
    _bbc_fetch_json,
    _extract_hearthis_attrs,
    _fetch_hearthis_api,
    _fetch_hearthis_embed,
    _is_private_ip_or_loopback,
    _is_safe_http_url,
    _run_cmd,
    build_download_strategies,
    download_and_prepare_audio,
    download_bbc_stream_fallback,
    download_direct_audio_stream,
    find_yt_dlp_cmd,
    inspect_youtube_cookies_file,
    load_artwork_bytes,
    normalize_bbc_url,
    prepare_artwork_files,
    probe_duration_seconds,
    resolve_bbc_audio_stream,
    resolve_hearthis_audio_candidates,
    resolve_safe_download_path,
    sanitize_job_file_id,
    select_bitrate_kbps,
    validate_external_media_url,
)
