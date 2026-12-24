"""Self-hosted HTTP REST API, Telegram webhook, and SPA static server package."""

from __future__ import annotations

from .post_handlers import (
    handle_delete_post,
    handle_save_cue_points,
    handle_save_settings,
    handle_update_post,
)
from .responses import MAX_JSON_BODY_BYTES, SAFE_TRACKLIST_ID_RE, BaseApiHandler
from .routes import SetCastHandler
from .server import create_http_server
from .state import (
    SetCastServerState,
    _parse_tracks_from_payload,
    parse_tracks_from_payload,
)

__all__ = [
    "MAX_JSON_BODY_BYTES",
    "SAFE_TRACKLIST_ID_RE",
    "BaseApiHandler",
    "SetCastHandler",
    "SetCastServerState",
    "create_http_server",
    "handle_delete_post",
    "handle_save_cue_points",
    "handle_save_settings",
    "handle_update_post",
    "parse_tracks_from_payload",
    "_parse_tracks_from_payload",
]
