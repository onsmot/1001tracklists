"""Centralized environment variable and boolean/integer parsing helpers."""

from __future__ import annotations

import os

_TRUE_VALUES = frozenset(("1", "true", "yes", "on"))
_FALSE_VALUES = frozenset(("0", "false", "no", "off"))

MTPROTO_SAFE_LIMIT_BYTES = 1950 * 1024 * 1024
BOT_API_SAFE_LIMIT_BYTES = 48 * 1024 * 1024
BOT_API_TRANSCODE_BUDGET_BYTES = 47 * 1024 * 1024


def parse_bool(raw: object, default: bool = False) -> bool:
    """Parse a flexible string/boolean flag (``1/true/yes/on`` vs ``0/false/no/off``).

    Args:
        raw: Raw flag value from env, JSON, or form input.
        default: Fallback returned when ``raw`` is ``None`` or unrecognised.

    Returns:
        Normalized boolean value.

    Example:
        ```python
        parse_bool("yes")      # True
        parse_bool("0", True)  # False
        parse_bool(None, True) # True
        ```
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    cleaned = str(raw).strip().lower()
    if cleaned in _TRUE_VALUES:
        return True
    if cleaned in _FALSE_VALUES:
        return False
    return default


def env_str(name: str, default: str = "") -> str:
    """Return a stripped environment variable or ``default`` when empty/unset.

    Args:
        name: Environment variable name.
        default: Fallback string when unset or whitespace-only.

    Returns:
        Trimmed value or ``default``.

    Example:
        ```python
        mode = env_str("ENRICH_MODE", "local").lower()
        ```
    """
    val = (os.environ.get(name) or "").strip()
    return val if val else default


def env_bool(name: str, default: bool = False) -> bool:
    """Return a parsed boolean environment variable.

    Args:
        name: Environment variable name.
        default: Fallback returned when unset or unrecognised.

    Returns:
        Parsed boolean flag.

    Example:
        ```python
        use_browser = env_bool("ENABLE_BROWSER_FALLBACK", True)
        ```
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return parse_bool(raw, default=default)


def env_int(
    name: str, default: int, *, lo: int | None = None, hi: int | None = None
) -> int:
    """Return a parsed integer environment variable with optional inclusive clamping.

    Args:
        name: Environment variable name.
        default: Fallback integer when unset or invalid.
        lo: Optional inclusive lower bound.
        hi: Optional inclusive upper bound.

    Returns:
        Parsed and clamped integer value.

    Example:
        ```python
        port = env_int("PORT", 8000, lo=1, hi=65535)
        ```
    """
    raw = (os.environ.get(name) or "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        val = default
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val
