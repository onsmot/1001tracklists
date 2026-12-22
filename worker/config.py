"""Centralized environment variable and boolean/integer parsing helpers."""

from __future__ import annotations

import os

_TRUE_VALUES = frozenset(("1", "true", "yes", "on"))
_FALSE_VALUES = frozenset(("0", "false", "no", "off"))


def parse_bool(raw: object, default: bool = False) -> bool:
    """Parse a flexible string/boolean flag (``1/true/yes/on`` vs ``0/false/no/off``)."""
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
    """Return a stripped environment variable or ``default`` when empty/unset."""
    val = (os.environ.get(name) or "").strip()
    return val if val else default


def env_bool(name: str, default: bool = False) -> bool:
    """Return a parsed boolean environment variable."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return parse_bool(raw, default=default)


def env_int(name: str, default: int, *, lo: int | None = None, hi: int | None = None) -> int:
    """Return a parsed integer environment variable with optional inclusive clamping."""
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
