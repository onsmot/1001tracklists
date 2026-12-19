"""Backwards-compatible facade for :mod:`worker.telegram`."""

from __future__ import annotations

from .telegram import (  # noqa: F401
    BOT_API_SAFE_LIMIT_BYTES,
    _safe_edit_caption,
    _safe_edit_text,
    _send_single_audio,
    attach_audio_to_published_post,
    build_telegram_post_texts,
    compact_tracks_text,
    delete_telegram_messages,
    escape_html,
    format_network_error,
    format_track_prefix,
    genre_hashtags,
    has_tracklist_timecodes,
    notify_telegram_chat,
    publish_to_telegram,
    split_telegram_chunks,
    telegram_multipart_upload,
    telegram_request,
    update_published_telegram_post,
)
