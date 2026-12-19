"""Backwards-compatible facade for :mod:`worker.http_api`."""

from __future__ import annotations

from .auth import (  # noqa: F401
    SESSION_TTL_SECONDS,
    hash_password,
    parse_cookies_payload,
    verify_password,
    verify_telegram_init_data,
)
from .http_api import (  # noqa: F401
    MAX_JSON_BODY_BYTES,
    BaseApiHandler,
    SetCastHandler,
    SetCastServerState,
    _parse_tracks_from_payload,
    create_http_server,
)
from .utils import normalize_chat_key  # noqa: F401

_parse_cookies_payload = parse_cookies_payload
_normalize_chat_id_str = normalize_chat_key
