"""Shared pure utility helpers used across the SetCast Python backend.

Keeps timestamp formatting/parsing, Telegram chat-id normalization, and secret
masking in one place (DRY) with zero external dependencies.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format with trailing ``Z``."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_after_seconds(seconds: int) -> str:
    """Return a UTC ISO-8601 timestamp ``seconds`` in the future."""
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=max(0, seconds)))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_iso_timestamp(raw: str | None) -> float:
    """Parse an ISO-8601 string into POSIX seconds, returning ``0.0`` if invalid."""
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def normalize_chat_key(chat_id: str | int) -> str:
    """Normalize a Telegram chat identifier (channel/group/@username) for matching.

    Strips leading ``-100``, ``-``, and ``@`` prefixes and lowercases the result.
    """
    s = str(chat_id or "").strip()
    if s.startswith("-100"):
        return s[4:]
    if s.startswith("-"):
        return s[1:]
    if s.startswith("@"):
        return s[1:].lower()
    return s.lower()


def mask_secret(secret: str) -> str:
    """Return a redacted display string for API responses and logs."""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••"
    return f"{s[:3]}••••••{s[-3:]}"
