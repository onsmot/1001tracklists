"""Core configuration, domain models, authentication, logging, and pure utilities."""

from __future__ import annotations

from .auth import (
    SessionManager,
    hash_password,
    mask_secret,
    parse_cookies_payload,
    verify_password,
    verify_telegram_init_data,
)
from .config import env_bool, env_int, env_str, parse_bool
from .logging_setup import configure_logging
from .models import (
    GENRE_OPTIONS,
    AppSettings,
    AutoPollState,
    CookiesPayload,
    MediaSource,
    PublishedRecord,
    PublishJob,
    TelegramTracklistTarget,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
    TracklistSummary,
)
from .utils import (
    iso_after_seconds,
    normalize_chat_key,
    parse_iso_timestamp,
    utc_now_iso,
)

__all__ = [
    "GENRE_OPTIONS",
    "AppSettings",
    "AutoPollState",
    "CookiesPayload",
    "MediaSource",
    "PublishJob",
    "PublishedRecord",
    "SessionManager",
    "TelegramTracklistTarget",
    "TrackItem",
    "TrackedRelease",
    "TracklistDetails",
    "TracklistSummary",
    "configure_logging",
    "env_bool",
    "env_int",
    "env_str",
    "hash_password",
    "iso_after_seconds",
    "mask_secret",
    "normalize_chat_key",
    "parse_bool",
    "parse_cookies_payload",
    "parse_iso_timestamp",
    "utc_now_iso",
    "verify_password",
    "verify_telegram_init_data",
]
