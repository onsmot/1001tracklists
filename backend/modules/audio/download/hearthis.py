"""HearThis.at stream resolver and generic direct HTTP audio stream downloader."""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from collections.abc import Callable

from .security import BROWSER_USER_AGENT, is_safe_http_url

logger = logging.getLogger("hearthis")


def extract_hearthis_attrs(html: str) -> tuple[str | None, str | None, str | None]:
    """Extract stream URL, detail slug path, and track ID from HearThis embed HTML.

    Args:
        html: Raw HTML markup returned by a HearThis page or embed widget.

    Returns:
        Tuple ``(stream_url, detail_path, track_id)`` where missing items are ``None``.
    """
    src_m = re.search(r'data-src="([^"]+)"', html, re.I)
    det_m = re.search(r'data-detail="([^"]+)"', html, re.I)
    id_m = re.search(r'data-(?:trackid|id)="(\d+)"', html, re.I)
    stream_url = None
    if src_m:
        decoded = html_lib.unescape(src_m.group(1)).strip()
        if "preview.hearthis.at" not in decoded:
            stream_url = is_safe_http_url(decoded)
    detail_path = html_lib.unescape(det_m.group(1)).strip() if det_m else None
    track_id = id_m.group(1) if id_m else None
    return stream_url, detail_path, track_id


def fetch_hearthis_embed(embed_url: str) -> tuple[str | None, str | None]:
    """Fetch a HearThis embed page and return ``(stream_url, detail_path)``."""
    safe_url = is_safe_http_url(embed_url)
    if not safe_url:
        return None, None
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": "https://hearthis.at/",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status < 200 or resp.status >= 300:
                return None, None
            html = resp.read().decode("utf-8", errors="replace")
        stream_url, detail_path, _ = extract_hearthis_attrs(html)
        return stream_url, detail_path
    except Exception:
        return None, None


def fetch_hearthis_api(
    artist_slug_path: str,
) -> tuple[list[str], str | None, str | None]:
    """Query ``api-v2.hearthis.at`` for direct stream/download URLs.

    Args:
        artist_slug_path: Path like ``/artist-slug/set-slug/``.

    Returns:
        Tuple ``(stream_urls, permalink_url, track_id)``.
    """
    clean = artist_slug_path.strip("/")
    if not clean or len(clean.split("/")) < 2:
        return [], None, None
    api_url = f"https://api-v2.hearthis.at/{clean}/"
    req = urllib.request.Request(
        api_url,
        headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status < 200 or resp.status >= 300:
                return [], None, None
            text = resp.read().decode("utf-8", errors="replace")
        if not text or text.lstrip().startswith("<"):
            return [], None, None
        data = json.loads(text)
    except Exception:
        return [], None, None

    stream_urls: list[str] = []

    def push(val: object) -> None:
        if not isinstance(val, str) or not val.strip():
            return
        safe = is_safe_http_url(val.strip())
        if safe and "preview.hearthis.at" not in safe and safe not in stream_urls:
            stream_urls.append(safe)

    if data.get("downloadable") in ("1", 1, True):
        push(data.get("download_url"))
    push(data.get("stream_url"))
    push(data.get("download_url"))
    permalink = (
        is_safe_http_url(data["permalink_url"])
        if isinstance(data.get("permalink_url"), str)
        else None
    )
    track_id = str(data["id"]) if data.get("id") is not None else None
    return stream_urls, permalink, track_id


def resolve_hearthis_audio_candidates(raw_url: str) -> tuple[list[str], str | None]:
    """Resolve direct MP3/stream URLs and canonical permalink for a HearThis URL.

    Combines embed scraping and the public JSON API, skipping 30s preview streams.

    Args:
        raw_url: HearThis track or embed URL.

    Returns:
        Tuple ``(stream_urls, canonical_page_url)``.
    """
    stream_urls: list[str] = []
    canonical_page_url: str | None = None
    detail_path: str | None = None

    def push_unique(u: str | None) -> None:
        if not u:
            return
        safe = is_safe_http_url(u)
        if safe and "preview.hearthis.at" not in safe and safe not in stream_urls:
            stream_urls.append(safe)

    embed_m = re.search(r"hearthis\.at/embed/(\d+)", raw_url, re.I)
    if embed_m:
        embed_id = embed_m.group(1)
        s_url, d_path = fetch_hearthis_embed(
            f"https://app.hearthis.at/embed/{embed_id}/transparent_black/"
        )
        push_unique(s_url)
        if d_path:
            detail_path = d_path
        if not s_url and "app.hearthis.at/embed/" not in raw_url:
            alt_s, alt_d = fetch_hearthis_embed(raw_url)
            push_unique(alt_s)
            if not detail_path and alt_d:
                detail_path = alt_d
    else:
        parsed = urllib.parse.urlsplit(raw_url)
        segs = [s for s in parsed.path.split("/") if s]
        reserved = {"embed", "categories", "feed", "search", "set", "sets", "_"}
        if len(segs) >= 2 and segs[0].lower() not in reserved:
            detail_path = f"/{segs[0]}/{segs[1]}/"

    if detail_path:
        norm = detail_path if detail_path.startswith("/") else f"/{detail_path}"
        canonical_page_url = (
            f"https://hearthis.at{norm if norm.endswith('/') else norm + '/'}"
        )
        api_streams, permalink, track_id = fetch_hearthis_api(norm)
        for u in api_streams:
            push_unique(u)
        if permalink:
            canonical_page_url = permalink
        if not stream_urls and track_id:
            s_url, _ = fetch_hearthis_embed(
                f"https://app.hearthis.at/embed/{track_id}/transparent_black/"
            )
            push_unique(s_url)

    if not stream_urls and not embed_m:
        try:
            req = urllib.request.Request(
                raw_url, headers={"User-Agent": BROWSER_USER_AGENT}
            )
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                if 200 <= resp.status < 300:
                    html = resp.read().decode("utf-8", errors="replace")
                    s_url, _d, t_id = extract_hearthis_attrs(html)
                    push_unique(s_url)
                    if not stream_urls and t_id:
                        fb_s, _ = fetch_hearthis_embed(
                            f"https://app.hearthis.at/embed/{t_id}/transparent_black/"
                        )
                        push_unique(fb_s)
        except Exception as exc:
            logger.debug("HearThis fallback embed lookup failed: %s", exc)

    return stream_urls, canonical_page_url


def download_direct_audio_stream(
    stream_url: str,
    dest_path: Path,
    label: str,
    timeout_s: int,
    on_stage: Callable[[str, str], None] | None = None,
    referer: str = "https://hearthis.at/",
    proxy_url: str = "",
) -> None:
    """Download a direct HTTP(S) audio stream to *dest_path* with progress updates.

    Rejects HTML/JSON error responses and files smaller than 64 KB.

    Args:
        stream_url: Direct audio stream URL.
        dest_path: Destination file path.
        label: Human-readable platform label for progress messages.
        timeout_s: Socket read timeout in seconds.
        on_stage: Optional callback ``(stage, message)`` for UI progress updates.
        referer: HTTP ``Referer`` header value.
        proxy_url: Optional HTTP(S) proxy URL.

    Raises:
        ValueError: If *stream_url* is unsafe or invalid.
        RuntimeError: If the server returns HTML/JSON, non-2xx HTTP, or a tiny file.
    """
    safe_url = is_safe_http_url(stream_url)
    if not safe_url:
        raise ValueError("Недопустимый URL аудиопотока")

    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": referer,
            "Accept": "audio/*,*/*;q=0.8",
        },
    )
    opener = (
        urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
        if proxy_url
        else urllib.request.build_opener()
    )
    with opener.open(req, timeout=timeout_s) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status} при скачивании аудиопотока")
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/html" in ctype or "application/json" in ctype:
            raise RuntimeError(f"Сервер вернул {ctype} вместо аудиофайла")
        total_raw = resp.headers.get("content-length") or ""
        total_bytes = int(total_raw) if total_raw.isdigit() else 0

        received = 0
        checked_head = False
        last_report = 0.0
        with dest_path.open("wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if not checked_head:
                    checked_head = True
                    head_txt = (
                        chunk[:64].decode("utf-8", errors="ignore").lstrip().lower()
                    )
                    if head_txt.startswith("<!doctype") or head_txt.startswith("<html"):
                        raise RuntimeError("Вместо аудиопотока получена HTML-страница")
                fh.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                if on_stage and now - last_report > 0.7:
                    last_report = now
                    mb = received / (1024 * 1024)
                    if total_bytes > 0:
                        pct = min(99, round((received / total_bytes) * 100))
                        total_mb = total_bytes / (1024 * 1024)
                        on_stage(
                            "downloading",
                            f"Загрузка с {label}: {pct}% ({mb:.1f} / {total_mb:.1f} МБ)",
                        )
                    else:
                        on_stage("downloading", f"Загрузка с {label}: {mb:.1f} МБ")

    if not dest_path.exists() or dest_path.stat().st_size < 64 * 1024:
        raise RuntimeError("Скачанный аудиофайл слишком мал или повреждён")


# Backwards-compatible private aliases
_extract_hearthis_attrs = extract_hearthis_attrs
_fetch_hearthis_embed = fetch_hearthis_embed
_fetch_hearthis_api = fetch_hearthis_api
