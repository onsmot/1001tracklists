"""Mixcloud cloudcast URL normalization and widget-iframe unwrapping."""

from __future__ import annotations

import html as html_lib
import re
import urllib.parse

MIXCLOUD_RESERVED_SEGMENTS = {
    "widget",
    "discover",
    "categories",
    "upload",
    "uploads",
    "pro",
    "search",
    "tag",
    "tags",
    "user",
    "users",
    "about",
    "terms",
    "privacy",
    "developers",
    "cdn-cgi",
    "select",
    "live",
    "settings",
    "stream",
    "dashboard",
    "help",
    "support",
    "jobs",
    "press",
    "legal",
    "copyright",
    "cookies",
    "api",
    "oembed",
}

_MIXCLOUD_PROFILE_TABS = {
    "uploads",
    "favorites",
    "followers",
    "following",
    "playlists",
    "listen-later",
    "reposts",
}


def normalize_mixcloud_url(raw: str) -> str | None:
    """Normalize a Mixcloud cloudcast or widget iframe URL.

    Unwraps ``?feed=...`` from ``player-widget.mixcloud.com`` iframes, decodes
    HTML entities and JSON-escaped slashes, and rejects profile tabs or reserved
    site routes.

    Args:
        raw: Raw Mixcloud URL, path, or widget iframe ``src``.

    Returns:
        Canonical ``https://www.mixcloud.com/<user>/<show>/`` URL or ``None``.
    """
    if not raw:
        return None
    s = html_lib.unescape(raw).replace("\\/", "/").strip()
    if not s:
        return None
    if s.startswith("//"):
        s = f"https:{s}"
    elif s.startswith("/"):
        s = f"https://www.mixcloud.com{s}"
    if "mixcloud.com" not in s.lower():
        return None
    try:
        parsed = urllib.parse.urlsplit(s)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not (host == "mixcloud.com" or host.endswith(".mixcloud.com")):
        return None

    if "/widget/" in parsed.path.lower() or host == "player-widget.mixcloud.com":
        qs = urllib.parse.parse_qs(parsed.query)
        feed = (qs.get("feed") or [""])[0]
        if not feed:
            return None
        feed_decoded = urllib.parse.unquote(feed).strip()
        if feed_decoded.startswith("http"):
            return normalize_mixcloud_url(feed_decoded)
        if not feed_decoded.startswith("/"):
            feed_decoded = f"/{feed_decoded}"
        return normalize_mixcloud_url(f"https://www.mixcloud.com{feed_decoded}")

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    first = parts[0].lower()
    if first in MIXCLOUD_RESERVED_SEGMENTS:
        return None
    user_seg, show_seg = parts[0], parts[1]
    if not re.match(r"^[A-Za-z0-9_.\-%]+$", user_seg) or not re.match(
        r"^[A-Za-z0-9_.\-%]+$", show_seg
    ):
        return None
    if show_seg.lower() in _MIXCLOUD_PROFILE_TABS:
        return None
    return f"https://www.mixcloud.com/{user_seg}/{show_seg}/"


# Backwards-compatible private aliases
_MIXCLOUD_RESERVED_SEGMENTS = MIXCLOUD_RESERVED_SEGMENTS
_normalize_mixcloud_url = normalize_mixcloud_url
