"""Telegram Bot API client, HTML formatting, publishing, and post management."""

from __future__ import annotations

from .bot_api import (
    BOT_API_SAFE_LIMIT_BYTES,
    delete_telegram_messages,
    fetch_channel_chat_info,
    notify_telegram_chat,
    telegram_multipart_upload,
    telegram_request,
)
from .formatting import (
    build_telegram_message_url,
    build_telegram_post_texts,
    compact_tracks_text,
    escape_html,
    format_network_error,
    format_track_prefix,
    genre_hashtags,
    has_tracklist_timecodes,
    split_telegram_chunks,
    truncate_telegram_html,
)
from .post_manager import (
    _safe_edit_caption,
    _safe_edit_text,
    safe_edit_caption,
    safe_edit_text,
    update_published_telegram_post,
)
from .publisher import (
    _send_single_audio,
    attach_audio_to_published_post,
    publish_to_telegram,
)
from .webhook import handle_telegram_update

__all__ = [
    "BOT_API_SAFE_LIMIT_BYTES",
    "_safe_edit_caption",
    "_safe_edit_text",
    "_send_single_audio",
    "attach_audio_to_published_post",
    "build_telegram_message_url",
    "build_telegram_post_texts",
    "compact_tracks_text",
    "delete_telegram_messages",
    "escape_html",
    "fetch_channel_chat_info",
    "format_network_error",
    "format_track_prefix",
    "genre_hashtags",
    "handle_telegram_update",
    "has_tracklist_timecodes",
    "notify_telegram_chat",
    "publish_to_telegram",
    "safe_edit_caption",
    "safe_edit_text",
    "split_telegram_chunks",
    "telegram_multipart_upload",
    "telegram_request",
    "truncate_telegram_html",
    "update_published_telegram_post",
]
