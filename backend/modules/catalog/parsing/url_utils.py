"""URL validation, proxy checks, text cleanup, and anti-bot response helpers."""

from __future__ import annotations

import ipaddress
import re
import urllib.parse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
ALLOWED_TRACKLIST_HOSTS = {"www.1001tracklists.com", "1001tracklists.com", "1001.tl"}
MIN_REQUEST_GAP_S = 4.5

_DISCOVER_GENRE_SLUGS = [
    "melodic-house-techno",
    "techno",
    "trance",
    "progressive-house",
    "tech-house",
    "house",
]


class RateLimitError(RuntimeError):
    """Raised when 1001Tracklists returns an anti-bot challenge or 429/403."""


def clean_text(text: str) -> str:
    """Collapse consecutive whitespace and trim leading/trailing spaces."""
    return re.sub(r"\s+", " ", text or "").strip()


def normalize_artwork_url(raw: str | None) -> str:
    """Normalize a 1001Tracklists artwork URL, ignoring empty placeholder images.

    Args:
        raw: Relative, protocol-relative, or absolute image URL.

    Returns:
        Absolute HTTPS URL, or an empty string if missing/placeholder.
    """
    if not raw or "/images/static/empty.png" in raw or "empty.png" in raw:
        return ""
    raw = raw.strip()
    if raw.startswith("//"):
        return f"https:{raw}"
    if raw.startswith("/"):
        return f"https://www.1001tracklists.com{raw}"
    return raw


def assert_safe_tracklist_url(raw_url: str) -> str:
    """Validate that *raw_url* points to an allowed 1001Tracklists host.

    Args:
        raw_url: Candidate tracklist page URL.

    Returns:
        Normalized HTTP(S) URL string.

    Raises:
        ValueError: If malformed, non-HTTP(S), or outside ``1001tracklists.com`` / ``1001.tl``.
    """
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
    except Exception as exc:
        raise ValueError(
            "Invalid URL. Specify a link like https://www.1001tracklists.com/tracklist/..."
        ) from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only HTTP/HTTPS links are allowed.")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_TRACKLIST_HOSTS:
        raise ValueError(
            "Only links from 1001tracklists.com or 1001.tl are allowed."
        )
    return urllib.parse.urlunsplit(parsed)


_TRACKLIST_ID_RE = re.compile(r"/tracklist/([a-z0-9]+)/", re.I)
_SHORT_TRACKLIST_ID_RE = re.compile(r"^https?://1001\.tl/([a-z0-9]+)", re.I)


def extract_tracklist_id(raw_url: str) -> str:
    """Extract the canonical tracklist ID from a 1001Tracklists or 1001.tl URL."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    match = _TRACKLIST_ID_RE.search(url) or _SHORT_TRACKLIST_ID_RE.match(url)
    return match.group(1) if match else ""


def split_performer_and_title(full_title: str) -> tuple[str, str]:
    """Split a release title like ``"Artist - Show Name 2026-01-01"``.

    Args:
        full_title: Full tracklist title from 1001Tracklists.

    Returns:
        Tuple ``(performer, set_title)`` with any trailing ISO date stripped.
    """
    without_date = re.sub(r"\s+\d{4}-\d{2}-\d{2}$", "", full_title or "").strip()
    sep_idx = without_date.find(" - ")
    if sep_idx > 0:
        return without_date[:sep_idx].strip(), without_date[sep_idx + 3 :].strip()
    at_idx = without_date.find(" @ ")
    if at_idx > 0:
        raw_left = without_date[:at_idx].strip()
        right = without_date[at_idx + 3 :].strip()
        perf = re.sub(r"\s+live$", "", raw_left, flags=re.I).strip()
        if right and perf and perf.lower() not in {"live", "various artists", "various", "va"}:
            return perf, right
    return "Various Artists", without_date


def is_tailscale_cgnat_host(raw_url: str) -> bool:
    """Return ``True`` if *raw_url* targets an IPv4 address in ``100.64.0.0/10``."""
    try:
        host = (urllib.parse.urlsplit(raw_url.strip()).hostname or "").lower()
        ip = ipaddress.ip_address(host)
        if ip.version != 4:
            return False
        net = ipaddress.ip_network("100.64.0.0/10")
        return ip in net
    except Exception:
        return False


def validate_proxy_url(raw_url: str) -> str:
    """Validate an optional HTTP(S) proxy URL (Tailscale CGNAT addresses allowed).

    Args:
        raw_url: Raw proxy URL or empty string.

    Returns:
        Normalized proxy URL, or ``""`` when empty.

    Raises:
        ValueError: If malformed, non-HTTP(S), or pointing to a local/LAN IP.
    """
    trimmed = (raw_url or "").strip()
    if not trimmed:
        return ""
    try:
        parsed = urllib.parse.urlsplit(trimmed)
    except Exception as exc:
        raise ValueError(
            "Invalid proxy format. Example: http://user:pass@ip:port"
        ) from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http:// and https:// proxies are supported.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Invalid proxy address.")
    is_local = (
        host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
        or host.startswith("10.")
        or host.startswith("192.168.")
        or host.startswith("169.254.")
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host))
    )
    if is_local and not is_tailscale_cgnat_host(trimmed):
        raise ValueError("Local and internal proxy IP addresses are not allowed.")
    return urllib.parse.urlunsplit(parsed)


def mask_proxy_url(raw_url: str) -> str:
    """Hide proxy credentials while keeping scheme, host, and port visible."""
    if not raw_url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        auth = "***@" if parsed.username else ""
        return f"{parsed.scheme}://{auth}{host}{port}"
    except Exception:
        return "configured"


def classify_challenge_type(status: int, html: str) -> str | None:
    """Classify an anti-bot response into a structured diagnostic type.

    Returns one of ``"overuse"``, ``"managed_challenge"``, ``"turnstile_widget"``,
    ``"js_forward"``, ``"rate_limit"``, ``"forbidden"``, ``"partial_206"``, or ``None``.
    """
    body_low = (html or "").lower()
    if "limited due to overuse" in body_low:
        return "overuse"
    if (
        "__cf_chl_opt" in body_low
        or "challenge-platform" in body_low
        or "cf-browser-verification" in body_low
        or "<title>just a moment" in body_low
        or ("just a moment..." in body_low and "cloudflare" in body_low)
        or ("checking your browser" in body_low and "cloudflare" in body_low)
    ):
        return "managed_challenge"
    if (
        "turnstile-container" in body_low
        or "cf-turnstile" in body_low
        or "challenges.cloudflare.com/turnstile" in body_low
    ):
        return "turnstile_widget"
    if "please wait, you will be forwarded" in body_low:
        return "js_forward"
    if status == 429:
        return "rate_limit"
    if status == 403:
        return "forbidden"
    if status == 206:
        return "partial_206"
    return None


def describe_anti_bot_reason(status: int, html: str) -> str | None:
    """Classify a 1001Tracklists anti-bot/overuse response into a diagnostic label.

    Returns ``None`` when the response does not look like an anti-bot challenge.
    """
    challenge_type = classify_challenge_type(status, html)
    if challenge_type == "turnstile_widget":
        return f"HTTP {status}, Cloudflare Turnstile"
    if challenge_type == "managed_challenge":
        return f"HTTP {status}, Cloudflare Managed Challenge"
    if challenge_type == "overuse":
        return f"HTTP {status}, limited due to overuse"
    if challenge_type == "js_forward":
        return f"HTTP {status}, JS forward check"
    if challenge_type == "rate_limit":
        return "HTTP 429 (Too Many Requests)"
    if challenge_type == "forbidden":
        return "HTTP 403 (Forbidden)"
    if challenge_type == "partial_206":
        return "HTTP 206 (Partial/anti-bot response)"
    return None


def is_anti_bot_response(status: int, html: str) -> bool:
    """Detect whether an HTTP response is a 1001Tracklists anti-bot/overuse page.

    Args:
        status: HTTP status code.
        html: Response body text.

    Returns:
        ``True`` if rate-limiting or a Turnstile challenge is detected.
    """
    return describe_anti_bot_reason(status, html) is not None


# Backwards-compatible private alias
_clean_text = clean_text
