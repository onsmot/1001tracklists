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
from .plexamp import (
    PlexampConfig,
    build_lrc_content,
    build_set_album_dir,
    build_tracklist_txt_content,
    extract_primary_artist,
    is_plexamp_configured,
    load_plexamp_config,
    publish_to_plexamp,
    refresh_plex_library,
    sanitize_fs_component,
    write_set_lrc_to_plexamp,
)
from .post_manager import (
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
    "PlexampConfig",
    "_send_single_audio",
    "attach_audio_to_published_post",
    "build_lrc_content",
    "build_set_album_dir",
    "build_tracklist_txt_content",
    "build_telegram_message_url",
    "build_telegram_post_texts",
    "compact_tracks_text",
    "delete_telegram_messages",
    "escape_html",
    "extract_primary_artist",
    "fetch_channel_chat_info",
    "format_network_error",
    "format_track_prefix",
    "genre_hashtags",
    "handle_telegram_update",
    "has_tracklist_timecodes",
    "is_plexamp_configured",
    "load_plexamp_config",
    "notify_telegram_chat",
    "publish_to_plexamp",
    "publish_to_telegram",
    "refresh_plex_library",
    "safe_edit_caption",
    "safe_edit_text",
    "sanitize_fs_component",
    "split_telegram_chunks",
    "telegram_multipart_upload",
    "telegram_request",
    "truncate_telegram_html",
    "update_published_telegram_post",
    "write_set_lrc_to_plexamp",
]
