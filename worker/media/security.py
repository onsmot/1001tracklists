"""URL validation, host allow-listing, and safe download-path helpers.

Prevents local/internal network requests and path-traversal writes inside the
temporary audio download directory.
"""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
from pathlib import Path

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ALLOWED_MEDIA_HOSTS = (
    "soundcloud.com",
    "api.soundcloud.com",
    "w.soundcloud.com",
    "podcasts.apple.com",
    "embed.podcasts.apple.com",
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "hearthis.at",
    "www.hearthis.at",
    "app.hearthis.at",
    "api-v2.hearthis.at",
    "hearthis.app",
    "mixcloud.com",
    "www.mixcloud.com",
    "bbc.co.uk",
    "www.bbc.co.uk",
    "bbc.com",
    "www.bbc.com",
    "open.live.bbc.co.uk",
)


def is_private_ip_or_loopback(hostname: str) -> bool:
    """Return True if *hostname* points to a loopback, private, or link-local address.

    Args:
        hostname: Hostname or literal IP string extracted from a URL.

    Returns:
        ``True`` when the host is local/private and must not be contacted.
    """
    lower = (hostname or "").lower()
    if lower in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    try:
        ip = ipaddress.ip_address(lower)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def validate_external_media_url(raw_url: str) -> str:
    """Validate and normalize an external audio source URL.

    Allows known streaming platforms in :data:`ALLOWED_MEDIA_HOSTS` or direct
    audio file links ending in ``.mp3``, ``.m4a``, ``.aac``, ``.ogg``, or ``.wav``.

    Args:
        raw_url: Raw media URL supplied by a scraper or user.

    Returns:
        Normalized HTTP(S) URL string.

    Raises:
        ValueError: If the scheme is unsupported, the host is local/private, or
            the host is not an allow-listed media domain or direct audio link.
    """
    parsed = urllib.parse.urlsplit(raw_url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Неподдерживаемый протокол медиаисточника")
    host = (parsed.hostname or "").lower()
    if not host or is_private_ip_or_loopback(host):
        raise ValueError("Запрещенный локальный адрес медиаисточника")
    is_known = any(host == h or host.endswith(f".{h}") for h in ALLOWED_MEDIA_HOSTS)
    is_direct = bool(re.search(r"\.(mp3|m4a|aac|ogg|wav)(\?|$)", parsed.path, re.I))
    if not is_known and not is_direct:
        raise ValueError(f"Неизвестный медиахост: {host}")
    return urllib.parse.urlunsplit(parsed)


def sanitize_job_file_id(job_id: str) -> str:
    """Strip unsafe characters from a job ID before building local filenames.

    Args:
        job_id: Raw publish job identifier.

    Returns:
        Filename-safe identifier containing only ``[a-zA-Z0-9_-]``.

    Raises:
        ValueError: If nothing remains after sanitization.
    """
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", job_id or "")
    if not cleaned:
        raise ValueError("Некорректный идентификатор задания")
    return cleaned


def resolve_safe_download_path(download_dir: Path, filename: str) -> Path:
    """Resolve *filename* strictly inside *download_dir*.

    Creates *download_dir* if needed and rejects any path escaping it.

    Args:
        download_dir: Base directory dedicated to temporary downloads.
        filename: Desired filename (any directory prefix is stripped).

    Returns:
        Resolved absolute :class:`~pathlib.Path` inside *download_dir*.

    Raises:
        ValueError: If the resolved path leaves *download_dir*.
    """
    download_dir.mkdir(parents=True, exist_ok=True)
    base_name = Path(filename).name
    resolved = (download_dir / base_name).resolve()
    if download_dir.resolve() not in resolved.parents:
        raise ValueError("Нарушение границ директории загрузок")
    return resolved


def is_safe_http_url(raw: str) -> str | None:
    """Return a normalized HTTP(S) URL if *raw* targets a public host.

    Args:
        raw: Candidate URL string.

    Returns:
        Normalized URL string, or ``None`` if invalid or local/private.
    """
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if not host or is_private_ip_or_loopback(host):
            return None
        return urllib.parse.urlunsplit(parsed)
    except Exception:
        return None


# Backwards-compatible private aliases
_is_private_ip_or_loopback = is_private_ip_or_loopback
_is_safe_http_url = is_safe_http_url
