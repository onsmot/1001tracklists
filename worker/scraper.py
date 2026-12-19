"""1001Tracklists HTML & RSS scraper for Python worker."""

from __future__ import annotations

import base64
import html as html_lib
import ipaddress
import json
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

try:
    from bs4 import BeautifulSoup  # type: ignore
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore

try:
    from curl_cffi import requests as cffi_requests  # type: ignore
except ImportError:  # pragma: no cover
    cffi_requests = None  # type: ignore

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

from .models import GENRE_OPTIONS, MediaSource, TrackItem, TracklistDetails, TracklistSummary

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


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def normalize_artwork_url(raw: str | None) -> str:
    if not raw or "/images/static/empty.png" in raw or "empty.png" in raw:
        return ""
    raw = raw.strip()
    if raw.startswith("//"):
        return f"https:{raw}"
    if raw.startswith("/"):
        return f"https://www.1001tracklists.com{raw}"
    return raw


def assert_safe_tracklist_url(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
    except Exception as exc:
        raise ValueError(
            "Некорректный URL. Укажите ссылку вида https://www.1001tracklists.com/tracklist/..."
        ) from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Разрешены только HTTP/HTTPS ссылки.")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_TRACKLIST_HOSTS:
        raise ValueError("Разрешены только ссылки с домена 1001tracklists.com или 1001.tl.")
    return urllib.parse.urlunsplit(parsed)


def format_cue_seconds(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    hrs = total // 3600
    mins = (total % 3600) // 60
    secs = total % 60
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def parse_cue_text_to_seconds(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = re.sub(r"[\[\]()]", "", str(raw)).strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d+", cleaned):
        val = int(cleaned)
        return val if val >= 0 else None
    m = re.fullmatch(r"(\d{1,3}):(\d{2})(?::(\d{2}))?", cleaned)
    if not m:
        return None
    if m.group(3) is not None:
        hrs = int(m.group(1))
        mins = int(m.group(2))
        secs = int(m.group(3))
        if mins >= 60 or secs >= 60:
            return None
        return hrs * 3600 + mins * 60 + secs
    mins = int(m.group(1))
    secs = int(m.group(2))
    if secs >= 60:
        return None
    return mins * 60 + secs


def sanitize_tracklist_cues(tracks: list[TrackItem]) -> list[TrackItem]:
    normalized: list[TrackItem] = []
    for t in tracks:
        cue_sec = t.cue_seconds if t.cue_seconds is not None else parse_cue_text_to_seconds(t.cue_formatted)
        normalized.append(
            TrackItem(
                position=t.position,
                cue_seconds=cue_sec,
                cue_formatted=t.cue_formatted,
                title=t.title,
                label=t.label,
            )
        )
    has_positive = any(t.cue_seconds is not None and t.cue_seconds > 0 for t in normalized)
    result: list[TrackItem] = []
    for idx, t in enumerate(normalized):
        is_placeholder_zero = t.cue_seconds == 0 and (not has_positive or idx > 0)
        cue_sec = None if is_placeholder_zero else t.cue_seconds
        result.append(
            TrackItem(
                position=t.position,
                cue_seconds=cue_sec,
                cue_formatted=format_cue_seconds(cue_sec),
                title=t.title,
                label=t.label,
            )
        )
    return result


def split_performer_and_title(full_title: str) -> tuple[str, str]:
    without_date = re.sub(r"\s+\d{4}-\d{2}-\d{2}$", "", full_title or "").strip()
    sep_idx = without_date.find(" - ")
    if sep_idx > 0:
        return without_date[:sep_idx].strip(), without_date[sep_idx + 3 :].strip()
    return "Various Artists", without_date


def is_tailscale_cgnat_host(raw_url: str) -> bool:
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
    trimmed = (raw_url or "").strip()
    if not trimmed:
        return ""
    try:
        parsed = urllib.parse.urlsplit(trimmed)
    except Exception as exc:
        raise ValueError("Некорректный формат прокси. Пример: http://user:pass@ip:port") from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Поддерживаются только http:// и https:// прокси.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Некорректный адрес прокси.")
    is_local = (
        host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")
        or host.startswith("10.")
        or host.startswith("192.168.")
        or host.startswith("169.254.")
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host))
    )
    if is_local and not is_tailscale_cgnat_host(trimmed):
        raise ValueError("Локальные и внутренние IP-адреса прокси запрещены.")
    return urllib.parse.urlunsplit(parsed)


def mask_proxy_url(raw_url: str) -> str:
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


def detect_platforms_from_classes(html_fragment: str) -> list[str]:
    platforms: list[str] = []
    if "fa-soundcloud" in html_fragment:
        platforms.append("soundcloud")
    if "fa-apple" in html_fragment or "with apple" in html_fragment:
        platforms.append("apple")
    if "fa-youtube" in html_fragment or "with youtube video" in html_fragment:
        platforms.append("youtube")
    if "fa-hearthis" in html_fragment:
        platforms.append("hearthis")
    if "fa-mixcloud" in html_fragment:
        platforms.append("mixcloud")
    if "fa-spotify" in html_fragment:
        platforms.append("spotify")
    lower = html_fragment.lower()
    if (
        "bbc.co.uk/programmes" in lower
        or "bbc.co.uk/sounds" in lower
        or "bbc.com/sounds" in lower
        or "fa-bbc" in lower
    ):
        platforms.append("bbc")
    return platforms


def is_anti_bot_response(status: int, html: str) -> bool:
    if status in (403, 206, 429):
        return True
    if (
        "turnstile-container" in html
        or "limited due to overuse" in html
        or "Please wait, you will be forwarded" in html
    ):
        return True
    return False


def _make_soup(markup: str) -> Any:
    if BeautifulSoup is None:
        raise RuntimeError("beautifulsoup4 is required for HTML parsing")
    try:
        return BeautifulSoup(markup, "lxml")
    except Exception:
        return BeautifulSoup(markup, "html.parser")


def parse_listing_html(html: str) -> list[TracklistSummary]:
    soup = _make_soup(html)
    results: list[TracklistSummary] = []
    seen_ids: set[str] = set()

    for item in soup.select("div.bItm"):
        item_id = item.get("data-id") or item.get("id") or ""
        link_el = item.select_one(".bTitle a")
        if not link_el:
            continue
        href = str(link_el.get("href") or "")
        title = _clean_text(link_el.get_text(" ", strip=True))
        if not href or not title or "/tracklist/" not in href:
            continue

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", href, re.I)
        parts = href.split("/")
        safe_id = m_id.group(1) if m_id else (parts[2] if len(parts) > 2 else str(item_id))
        if not safe_id or safe_id in seen_ids:
            continue
        seen_ids.add(safe_id)

        kicker_el = item.select_one(".bTitle .redTxt")
        kicker = _clean_text(kicker_el.get_text(" ", strip=True)) if kicker_el else ""
        date_el = item.select_one('[title="tracklist date"]')
        dur_el = item.select_one('[title="play time"]')
        ided_el = item.select_one('[title="IDed tracks / total tracks"]')
        genres_el = item.select_one('[title="musicstyle(s)"]')

        date = _clean_text(date_el.get_text(" ", strip=True)) if date_el else ""
        duration = _clean_text(dur_el.get_text(" ", strip=True)) if dur_el else ""
        ided_ratio = _clean_text(ided_el.get_text(" ", strip=True)) if ided_el else ""
        genres = _clean_text(genres_el.get_text(" ", strip=True)) if genres_el else ""

        img_el = item.select_one("img.artM")
        artwork_url = normalize_artwork_url(
            str(img_el.get("data-src") or img_el.get("src") or "") if img_el else ""
        )

        item_html = str(item)
        platforms = detect_platforms_from_classes(item_html)
        has_downloadable = any(p in platforms for p in ("soundcloud", "apple", "youtube", "hearthis", "bbc"))

        full_url = (
            href
            if href.startswith("http")
            else f"https://www.1001tracklists.com{'' if href.startswith('/') else '/'}{href}"
        )

        results.append(
            TracklistSummary(
                id=safe_id,
                url=full_url,
                title=title,
                kicker=kicker or None,
                date=date,
                duration=duration,
                ided_ratio=ided_ratio,
                genres=genres,
                artwork_url=artwork_url,
                platforms=platforms,
                has_downloadable_source=has_downloadable,
                audio_status="available" if has_downloadable else "none",
            )
        )

    return results


def parse_rss_description(desc: str) -> dict[str, str]:
    rest = _clean_text(desc)
    total_tracks = ""
    ided_ratio = ""
    duration = ""

    m_tracks = re.match(r"^(\d+)\s+Tracks?,\s*", rest, re.I)
    if m_tracks:
        total_tracks = m_tracks.group(1)
        rest = rest[len(m_tracks.group(0)) :]

    m_full = re.match(r"^full\s+IDed(?:,\s*|$)", rest, re.I)
    if m_full:
        if total_tracks:
            ided_ratio = f"all/{total_tracks}"
        rest = rest[len(m_full.group(0)) :]
    else:
        m_partial = re.match(r"^(\d+)\s+ID'?s(?:,\s*|$)", rest, re.I)
        if m_partial:
            if total_tracks:
                known = max(0, int(total_tracks) - int(m_partial.group(1)))
                ided_ratio = f"{known}/{total_tracks}"
            rest = rest[len(m_partial.group(0)) :]

    m_dur = re.match(r"^(\d{1,2}:\d{2}(?::\d{2})?)(?:,\s*|$)", rest)
    if m_dur:
        duration = m_dur.group(1)
        rest = rest[len(m_dur.group(0)) :]

    return {"idedRatio": ided_ratio, "duration": duration, "genres": rest.strip()}


def parse_rss_tracklists_xml(xml_text: str) -> list[TracklistSummary]:
    results: list[TracklistSummary] = []
    seen_ids: set[str] = set()
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return results

    for item in root.findall(".//item"):
        raw_title = _clean_text(item.findtext("title") or "")
        link = _clean_text(item.findtext("link") or "")
        desc = _clean_text(item.findtext("description") or "")
        if not raw_title or not link or "/tracklist/" not in link:
            continue

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", link, re.I)
        safe_id = m_id.group(1) if m_id else ""
        if not safe_id or safe_id in seen_ids:
            continue
        seen_ids.add(safe_id)

        m_date = re.search(r"\s+(\d{4}-\d{2}-\d{2})$", raw_title)
        date = m_date.group(1) if m_date else ""
        title = raw_title[: len(raw_title) - len(m_date.group(0))].strip() if m_date else raw_title
        parsed_desc = parse_rss_description(desc)

        results.append(
            TracklistSummary(
                id=safe_id,
                url=link,
                title=title,
                date=date,
                duration=parsed_desc["duration"],
                ided_ratio=parsed_desc["idedRatio"],
                genres=parsed_desc["genres"],
                artwork_url="",
                platforms=[],
                has_downloadable_source=False,
                audio_status="unknown",
            )
        )

    return results


_MIXCLOUD_RESERVED_SEGMENTS = {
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


def _normalize_mixcloud_url(raw: str) -> str | None:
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
    # Widget iframe URL -> unwrap ?feed=...
    if "/widget/" in parsed.path.lower() or host == "player-widget.mixcloud.com":
        qs = urllib.parse.parse_qs(parsed.query)
        feed = (qs.get("feed") or [""])[0]
        if not feed:
            return None
        feed_decoded = urllib.parse.unquote(feed).strip()
        if feed_decoded.startswith("http"):
            return _normalize_mixcloud_url(feed_decoded)
        if not feed_decoded.startswith("/"):
            feed_decoded = f"/{feed_decoded}"
        return _normalize_mixcloud_url(f"https://www.mixcloud.com{feed_decoded}")

    # Direct cloudcast URL must have at least /<user>/<show>/
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    first = parts[0].lower()
    if first in _MIXCLOUD_RESERVED_SEGMENTS:
        return None
    user_seg = parts[0]
    show_seg = parts[1]
    if not re.match(r"^[A-Za-z0-9_.\-%]+$", user_seg) or not re.match(r"^[A-Za-z0-9_.\-%]+$", show_seg):
        return None
    if show_seg.lower() in {"uploads", "favorites", "followers", "following", "playlists", "listen-later", "reposts"}:
        return None
    return f"https://www.mixcloud.com/{user_seg}/{show_seg}/"


def _extract_media_sources(soup: Any, raw_html: str) -> list[MediaSource]:
    sources: list[MediaSource] = []
    seen_urls: set[str] = set()

    def add_source(platform: str, url: str, label: str, downloadable: bool) -> None:
        cleaned = url.strip()
        if platform == "mixcloud":
            norm_mc = _normalize_mixcloud_url(cleaned)
            if not norm_mc:
                return
            cleaned = norm_mc
        if not cleaned or cleaned in seen_urls:
            return
        seen_urls.add(cleaned)
        sources.append(MediaSource(platform=platform, url=cleaned, label=label, downloadable=downloadable))

    # 1. iframes
    for el in soup.select("iframe"):
        src = str(el.get("src") or el.get("data-src") or el.get("data-original") or "").strip()
        if not src:
            continue
        if "w.soundcloud.com/player/" in src:
            try:
                parsed = urllib.parse.urlsplit(f"https:{src}" if src.startswith("//") else src)
                qs = urllib.parse.parse_qs(parsed.query)
                sc_url = (qs.get("url") or [""])[0]
                if sc_url:
                    add_source("soundcloud", sc_url, "SoundCloud", True)
            except Exception:
                pass
        elif "youtube.com/embed/" in src or "youtube-nocookie.com/embed/" in src:
            m = re.search(r"embed/([A-Za-z0-9_-]{11})", src)
            if m:
                add_source("youtube", f"https://www.youtube.com/watch?v={m.group(1)}", "YouTube", True)
        elif "mixcloud.com" in src.lower():
            add_source("mixcloud", src, "Mixcloud", True)
        elif "hearthis.at" in src:
            add_source("hearthis", f"https:{src}" if src.startswith("//") else src, "HearThis.at", True)
        elif "podcasts.apple.com" in src:
            norm = re.sub(r"^//", "https://", src).replace("embed.podcasts.apple.com", "podcasts.apple.com")
            add_source("apple", norm, "Apple Podcasts", True)
        elif "bbc.co.uk/" in src or "bbc.com/" in src:
            m = re.search(
                r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})",
                src,
                re.I,
            )
            if m:
                add_source(
                    "bbc",
                    f"https://www.bbc.co.uk/programmes/{m.group(1).lower()}",
                    "BBC Sounds",
                    True,
                )

    # 1b. Lazy-loaded widget attributes (data-feed, data-href, data-url, data-src)
    for attr in ("data-feed", "data-href", "data-url", "data-src"):
        for el in soup.select(f"[{attr}]"):
            val = str(el.get(attr) or "").strip()
            if not val or "mixcloud" not in val.lower():
                continue
            add_source("mixcloud", val, "Mixcloud", True)

    # 2. Raw HTML matches (including JSON-escaped slashes and HTML entities)
    unescaped_html = html_lib.unescape(raw_html).replace("\\/", "/")

    for m in re.finditer(r"https?://api\.soundcloud\.com/tracks/\d+", raw_html, re.I):
        add_source("soundcloud", m.group(0), "SoundCloud", True)

    for m in re.finditer(
        r"https?://(?:www\.)?youtube(?:-nocookie)?\.com/embed/([A-Za-z0-9_-]{11})", raw_html, re.I
    ):
        add_source("youtube", f"https://www.youtube.com/watch?v={m.group(1)}", "YouTube", True)

    for m in re.finditer(r'id="ytWidget_([A-Za-z0-9_-]{11})"', raw_html, re.I):
        add_source("youtube", f"https://www.youtube.com/watch?v={m.group(1)}", "YouTube", True)

    for m in re.finditer(
        r"(?:https?:)?//(?:player-widget|www|app)?\.?mixcloud\.com/widget/iframe/[^\"'\s<>]+",
        unescaped_html,
        re.I,
    ):
        add_source("mixcloud", m.group(0), "Mixcloud", True)

    for m in re.finditer(
        r"https?://(?:www\.)?mixcloud\.com/[A-Za-z0-9_.\-%]+/[A-Za-z0-9_.\-%]+/?",
        unescaped_html,
        re.I,
    ):
        add_source("mixcloud", m.group(0), "Mixcloud", True)

    for m in re.finditer(r"https?://(?:embed\.)?podcasts\.apple\.com/[^\"'\s<]+", raw_html, re.I):
        add_source(
            "apple",
            m.group(0).replace("embed.podcasts.apple.com", "podcasts.apple.com"),
            "Apple Podcasts",
            True,
        )

    for m in re.finditer(
        r"https?://(?:www\.)?bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})",
        raw_html,
        re.I,
    ):
        add_source(
            "bbc",
            f"https://www.bbc.co.uk/programmes/{m.group(1).lower()}",
            "BBC Sounds",
            True,
        )

    # 3. #mediaTab1001 links
    for a in soup.select("#mediaTab1001 a[href]"):
        href = str(a.get("href") or "").strip()
        if not href.startswith("http"):
            continue
        if "soundcloud.com" in href:
            add_source("soundcloud", href, "SoundCloud", True)
        elif "youtube.com/watch" in href or "youtu.be/" in href:
            add_source("youtube", href, "YouTube", True)
        elif "hearthis.at/" in href:
            add_source("hearthis", href, "HearThis.at", True)
        elif "mixcloud.com/" in href:
            add_source("mixcloud", href, "Mixcloud", True)
        elif "podcasts.apple.com/" in href:
            add_source("apple", href, "Apple Podcasts", True)
        elif "bbc.co.uk/" in href or "bbc.com/" in href:
            m = re.search(
                r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})",
                href,
                re.I,
            )
            add_source(
                "bbc",
                f"https://www.bbc.co.uk/programmes/{m.group(1).lower()}" if m else href,
                "BBC Sounds",
                True,
            )
        elif re.search(r"\.(mp3|m4a)(\?|$)", href, re.I):
            add_source("direct", href, "Direct Audio", True)

    # 4. Fallback Mixcloud cloudcast anchors outside #mediaTab1001
    for a in soup.select('a[href*="mixcloud.com/"]'):
        href = str(a.get("href") or "").strip()
        if href:
            add_source("mixcloud", href, "Mixcloud", True)

    priority = {
        "soundcloud": 1,
        "apple": 2,
        "hearthis": 3,
        "direct": 4,
        "bbc": 5,
        "youtube": 6,
        "mixcloud": 7,
        "spotify": 8,
    }
    sources.sort(key=lambda s: priority.get(s.platform, 99))
    return sources


def parse_tracklist_details_html(html: str, source_url: str) -> TracklistDetails:
    soup = _make_soup(html)
    canon_el = soup.select_one('link[rel="canonical"]')
    og_url_el = soup.select_one('meta[property="og:url"]')
    canonical_url = str((canon_el and canon_el.get("href")) or (og_url_el and og_url_el.get("content")) or "")
    resolved_url = (
        assert_safe_tracklist_url(canonical_url)
        if "/tracklist/" in canonical_url
        else assert_safe_tracklist_url(source_url)
    )

    og_title_el = soup.select_one('meta[property="og:title"]')
    h1_el = soup.select_one("h1#pageTitle")
    title_el = soup.select_one("title")
    title = (
        _clean_text(str(og_title_el.get("content") or "")) if og_title_el else ""
    ) or (
        _clean_text(h1_el.get_text(" ", strip=True)) if h1_el else ""
    ) or (
        _clean_text(title_el.get_text(" ", strip=True)) if title_el else ""
    )

    if not title or is_anti_bot_response(200, html):
        raise ValueError("Вставленный HTML не содержит страницу треклиста (или содержит страницу проверки).")

    m_id = re.search(r"/tracklist/([a-z0-9]+)/", resolved_url, re.I)
    tl_id = (
        m_id.group(1)
        if m_id
        else base64.urlsafe_b64encode(resolved_url.encode("utf-8")).decode("ascii").rstrip("=")[:12]
    )

    og_img_el = soup.select_one('meta[property="og:image"]')
    art_left = soup.select_one("#artworkLeft img")
    art_top = soup.select_one("#artworkTop img")
    artwork_url = normalize_artwork_url(
        str(og_img_el.get("content") or "") if og_img_el else ""
    ) or normalize_artwork_url(
        str((art_left and (art_left.get("data-src") or art_left.get("src"))) or "")
        or str((art_top and (art_top.get("data-src") or art_top.get("src"))) or "")
    )

    m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", title)
    if m_date:
        date = m_date.group(1)
    else:
        d_el = soup.select_one('[title="tracklist date"]')
        date = _clean_text(d_el.get_text(" ", strip=True)) if d_el else ""

    g_el = soup.select_one("#tl_music_styles") or soup.select_one('[title="musicstyle(s)"]')
    genres = _clean_text(g_el.get_text(" ", strip=True)) if g_el else ""
    dur_el = soup.select_one('[title="play time"]')
    duration = _clean_text(dur_el.get_text(" ", strip=True)) if dur_el else ""

    rows = soup.select("div.tlpItem, tr.tlpItem")
    if not rows:
        rows = soup.select("div.tlpTog")

    raw_tracks: list[TrackItem] = []
    for idx, row in enumerate(rows):
        row_id = str(row.get("id") or "")
        pos_id = str(row.get("data-id") or "")
        pos_node = row.select_one('[id$="_tracknumber_value"]')
        pos_text = (
            _clean_text(pos_node.get_text(" ", strip=True))
            if pos_node and _clean_text(pos_node.get_text(" ", strip=True))
            else f"{idx + 1:02d}"
        )

        # 1. Hidden cue_seconds inputs
        input_candidates = [
            row.select_one('input[id$="_cue_seconds"], input[id*="cue_seconds"], input[name*="cue_seconds"]'),
            soup.select_one(f"#{row_id}_cue_seconds") if row_id else None,
            soup.select_one(f"#tlp{pos_id}_cue_seconds") if pos_id else None,
            soup.select_one(f"#tlp{idx}_cue_seconds"),
        ]
        cue_from_input: int | None = None
        for inp in input_candidates:
            if not inp:
                continue
            val = inp.get("value") if inp.get("value") is not None else inp.get("data-value")
            if val is not None and str(val).strip() != "":
                try:
                    n = int(float(str(val).strip()))
                    if n >= 0:
                        cue_from_input = n
                        break
                except ValueError:
                    pass
        if cue_from_input is None:
            row_cue_sec = row.get("data-cue-seconds")
            if row_cue_sec and re.fullmatch(r"\d+", str(row_cue_sec).strip()):
                cue_from_input = int(str(row_cue_sec).strip())

        # 2. Visible cue text / attributes
        cue_from_text = parse_cue_text_to_seconds(str(row.get("data-cue") or ""))
        if cue_from_text is None:
            for cue_node in row.select(
                '.cueValueField, [id$="_cue"], [id$="_cue_value"], .cue, .bCue, [data-cue]'
            ):
                candidate = (
                    cue_node.get("data-cue")
                    or cue_node.get("value")
                    or _clean_text(cue_node.get_text(" ", strip=True))
                )
                parsed_cue = parse_cue_text_to_seconds(str(candidate or ""))
                if parsed_cue is not None:
                    cue_from_text = parsed_cue
                    break

        raw_cue_num: int | None = None
        if cue_from_text is not None and cue_from_text > 0:
            raw_cue_num = cue_from_text
        elif cue_from_input is not None and cue_from_input > 0:
            raw_cue_num = cue_from_input
        elif cue_from_text is not None:
            raw_cue_num = cue_from_text
        elif cue_from_input is not None:
            raw_cue_num = cue_from_input

        name_meta = row.select_one('meta[itemprop="name"]')
        track_name = _clean_text(str(name_meta.get("content") or "")) if name_meta else ""
        if not track_name:
            fmt_el = row.select_one(".trackFormat, .trackValue")
            track_name = _clean_text(fmt_el.get_text(" ", strip=True)) if fmt_el else ""
        if not track_name:
            continue

        pub_meta = row.select_one('meta[itemprop="publisher"]')
        raw_pub = str(pub_meta.get("content") or "") if pub_meta else ""
        label = _clean_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", raw_pub))) if raw_pub else None

        raw_tracks.append(
            TrackItem(
                position=pos_text,
                cue_seconds=raw_cue_num,
                cue_formatted=format_cue_seconds(raw_cue_num),
                title=track_name,
                label=label or None,
            )
        )

    tracks = sanitize_tracklist_cues(raw_tracks)
    media_sources = _extract_media_sources(soup, html)
    performer, set_title = split_performer_and_title(title)

    return TracklistDetails(
        id=tl_id,
        url=resolved_url,
        title=title,
        performer=performer,
        set_title=set_title,
        date=date,
        duration=duration,
        genres=genres,
        artwork_url=artwork_url,
        tracks=tracks,
        media_sources=media_sources,
    )


def matches_genre_filter(item: TracklistSummary, genre_slug: str) -> bool:
    if not genre_slug:
        return True
    label = next((g["label"] for g in GENRE_OPTIONS if g["slug"] == genre_slug), genre_slug)
    tokens = [t.strip() for t in re.split(r"[/,&]+|\s+", label.lower()) if len(t.strip()) >= 3]
    if not tokens:
        return True
    hay = f"{item.genres} {item.title}".lower()
    if genre_slug == "melodic-house-techno":
        return "melodic house" in hay or "melodic techno" in hay
    if genre_slug == "house":
        return (
            bool(re.search(r"\bhouse\b", hay, re.I))
            and "tech house" not in hay
            and "deep house" not in hay
            and "afro house" not in hay
            and "bass house" not in hay
            and "progressive house" not in hay
        )
    return all(tok in hay for tok in tokens)


def _infer_audio_status(item: TracklistSummary) -> str:
    if item.audio_status in ("available", "none", "unknown"):
        if item.audio_status == "unknown" and (item.has_downloadable_source or item.platforms):
            return "available" if item.has_downloadable_source else "none"
        return item.audio_status
    return "available" if item.has_downloadable_source else "none"


def _merge_one_summary(existing: TracklistSummary, incoming: TracklistSummary) -> TracklistSummary:
    ex_st = _infer_audio_status(existing)
    in_st = _infer_audio_status(incoming)
    use_ex = ex_st != "unknown" and in_st == "unknown"
    platforms = (
        list(existing.platforms)
        if use_ex
        else (list(incoming.platforms) if incoming.platforms else list(existing.platforms))
    )
    has_dl = (
        existing.has_downloadable_source
        if use_ex
        else (incoming.has_downloadable_source if in_st != "unknown" else existing.has_downloadable_source)
    )
    audio_status = ex_st if use_ex else (in_st if in_st != "unknown" else ex_st)
    return TracklistSummary(
        id=existing.id,
        url=incoming.url or existing.url,
        title=incoming.title or existing.title,
        kicker=incoming.kicker or existing.kicker,
        date=incoming.date or existing.date,
        duration=incoming.duration or existing.duration,
        ided_ratio=incoming.ided_ratio or existing.ided_ratio,
        genres=incoming.genres or existing.genres,
        artwork_url=incoming.artwork_url or existing.artwork_url,
        platforms=platforms,
        has_downloadable_source=has_dl,
        audio_status=audio_status,
        published=existing.published if existing.published is not None else incoming.published,
    )


def merge_summary_lists(*lists: list[TracklistSummary]) -> list[TracklistSummary]:
    by_id: dict[str, TracklistSummary] = {}
    for lst in lists:
        for item in lst:
            if not item.id:
                continue
            prev = by_id.get(item.id)
            by_id[item.id] = _merge_one_summary(prev, item) if prev else TracklistSummary(**item.__dict__)
    return list(by_id.values())


class ScraperClient:
    """Rate-limited 1001Tracklists HTTP client using curl_cffi (primary) + httpx fallback."""

    def __init__(self, proxy_url: str = "") -> None:
        self._proxy_url = ""
        self.set_proxy_url(proxy_url)
        self._lock = threading.Lock()
        self._last_fetch_at = 0.0
        self._guid_cookie = ""
        self._subpage_rate_limited_until = 0.0
        self._subpage_rate_limit_hits = 0
        self._listings_cache: dict[str, tuple[float, list[TracklistSummary]]] = {}
        self._details_cache: dict[str, tuple[float, TracklistDetails]] = {}
        self._rss_cache: tuple[float, list[TracklistSummary]] | None = None

    @property
    def proxy_url(self) -> str:
        return self._proxy_url

    def set_proxy_url(self, raw_url: str) -> None:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            self._proxy_url = ""
            return
        if (os.environ.get("GITHUB_ACTIONS") == "true") and is_tailscale_cgnat_host(cleaned):
            self._proxy_url = ""
            return
        self._proxy_url = validate_proxy_url(cleaned)

    def _pace(self) -> None:
        now = time.monotonic()
        jitter = random.uniform(0.0, 1.5)
        wait_s = max(0.0, self._last_fetch_at + MIN_REQUEST_GAP_S + jitter - now)
        if wait_s > 0:
            time.sleep(wait_s)
        self._last_fetch_at = time.monotonic()

    def _http_request(
        self,
        method: str,
        target_url: str,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        proxies = {"http": self._proxy_url, "https": self._proxy_url} if self._proxy_url else None

        def _do_cffi(use_proxy: bool) -> tuple[int, str, str]:
            assert cffi_requests is not None
            kwargs: dict[str, Any] = {
                "headers": headers,
                "impersonate": "chrome",
                "timeout": 25.0,
                "allow_redirects": True,
            }
            if data is not None:
                kwargs["data"] = data
            if use_proxy and proxies:
                kwargs["proxies"] = proxies
            resp = cffi_requests.request(method, target_url, **kwargs)
            set_cookie = resp.headers.get("set-cookie") or ""
            m_guid = re.search(r"guid=[^;]+", set_cookie)
            if m_guid:
                self._guid_cookie = m_guid.group(0)
            return resp.status_code, str(resp.url or target_url), resp.text

        def _do_httpx(use_proxy: bool) -> tuple[int, str, str]:
            assert httpx is not None
            proxy_arg = self._proxy_url if (use_proxy and self._proxy_url) else None
            with httpx.Client(proxy=proxy_arg, timeout=25.0, follow_redirects=True) as client:
                resp = client.request(method, target_url, headers=headers, data=data)
                set_cookie = resp.headers.get("set-cookie") or ""
                m_guid = re.search(r"guid=[^;]+", set_cookie)
                if m_guid:
                    self._guid_cookie = m_guid.group(0)
                return resp.status_code, str(resp.url or target_url), resp.text

        def _do_urllib() -> tuple[int, str, str]:
            encoded = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
            req = urllib.request.Request(target_url, data=encoded, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    sc = resp.headers.get("Set-Cookie") or ""
                    m_guid = re.search(r"guid=[^;]+", sc)
                    if m_guid:
                        self._guid_cookie = m_guid.group(0)
                    return resp.status, str(resp.geturl() or target_url), resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as http_err:
                return http_err.code, target_url, http_err.read().decode("utf-8", errors="replace")

        runner = _do_cffi if cffi_requests is not None else (_do_httpx if httpx is not None else None)
        if runner is None:
            return _do_urllib()

        try:
            return runner(bool(self._proxy_url))
        except Exception as exc:
            if self._proxy_url:
                print(
                    f"[scraper] Proxy {mask_proxy_url(self._proxy_url)} failed for {target_url} ({exc}), retrying direct..."
                )
                return runner(False)
            raise

    def throttled_fetch(self, target_url: str) -> tuple[int, str, str]:
        with self._lock:
            self._pace()
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.1001tracklists.com/",
                "Upgrade-Insecure-Requests": "1",
            }
            if self._guid_cookie:
                headers["Cookie"] = self._guid_cookie
            return self._http_request("GET", target_url, headers)

    def throttled_post_form(
        self, target_url: str, form_params: dict[str, str], referer_url: str
    ) -> tuple[int, str]:
        with self._lock:
            self._pace()
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "en-US,en;q=0.9",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://www.1001tracklists.com",
                "Referer": referer_url,
            }
            if self._guid_cookie:
                headers["Cookie"] = self._guid_cookie
            status, _final, text = self._http_request("POST", target_url, headers, data=form_params)
            return status, text

    def fetch_rss_tracklists(self, force_refresh: bool = False) -> list[TracklistSummary]:
        if (
            not force_refresh
            and self._rss_cache is not None
            and (time.monotonic() - self._rss_cache[0]) < 15 * 60
        ):
            return self._rss_cache[1]
        try:
            status, _u, xml_body = self.throttled_fetch("https://www.1001tracklists.com/rss/tracklists.xml")
            if 200 <= status < 300 and "<rss" in xml_body:
                parsed = parse_rss_tracklists_xml(xml_body)
                if parsed:
                    self._rss_cache = (time.monotonic(), parsed)
                    return parsed
        except Exception:
            pass
        return self._rss_cache[1] if self._rss_cache else []

    def scrape_listing_page(self, target_url: str) -> tuple[list[TracklistSummary], str]:
        cached = self._listings_cache.get(target_url)
        if cached and (time.monotonic() - cached[0]) < 15 * 60:
            return cached[1], ""
        is_home = target_url == "https://www.1001tracklists.com/"
        if not is_home and time.monotonic() < self._subpage_rate_limited_until:
            if cached:
                return cached[1], ""
            raise RateLimitError(
                "1001Tracklists временно ограничил запросы жанров (антибот-проверка)."
            )
        status, _u, html = self.throttled_fetch(target_url)
        if is_anti_bot_response(status, html):
            if not is_home:
                self._record_subpage_rate_limit()
            if cached:
                return cached[1], html
            raise RateLimitError(
                f"1001Tracklists временно ограничил доступ (HTTP {status}). Повторите чуть позже."
            )
        if 200 <= status < 300 and not is_home:
            self._subpage_rate_limit_hits = 0
        if status < 200 or status >= 300:
            if cached:
                return cached[1], html
            raise RuntimeError(f"1001tracklists.com вернул HTTP {status}")

        parsed = parse_listing_html(html)
        if parsed:
            self._listings_cache[target_url] = (time.monotonic(), parsed)
            return parsed, html
        if cached:
            return cached[1], html
        return [], html

    def _enrich_homepage_ajax(self, html: str, existing: list[TracklistSummary]) -> list[TracklistSummary]:
        if not html or not existing:
            return existing
        try:
            soup = _make_soup(html)
            s_div = soup.select_one("#sDivTracklists")
            o_items = s_div.select(".oItm") if s_div else soup.select(".oItm")
            if not o_items:
                return existing
            pos = len(o_items)
            last_id = str(o_items[-1].get("data-id") or o_items[-1].get("id") or "")
            if not last_id or pos >= 55:
                return existing

            collected = list(existing)
            for _ in range(2):
                if pos >= 55 or not last_id:
                    break
                status, text = self.throttled_post_form(
                    "https://www.1001tracklists.com/ajax/get_data.php",
                    {
                        "type": "frontpage",
                        "subtype": "tracklists",
                        "pos": str(pos),
                        "id": last_id,
                        "count": "20",
                        "width": "1440",
                    },
                    "https://www.1001tracklists.com/",
                )
                if status < 200 or status >= 300 or is_anti_bot_response(status, text):
                    break
                payload = json.loads(text)
                if not payload.get("success") or not payload.get("data") or payload.get("end"):
                    break
                frag_html = str(payload["data"])
                more_items = parse_listing_html(frag_html)
                if more_items:
                    collected = merge_summary_lists(collected, more_items)
                frag_soup = _make_soup(frag_html)
                frag_items = frag_soup.select(".oItm") or frag_soup.select("div.bItm")
                if not frag_items:
                    break
                next_last = str(frag_items[-1].get("data-id") or frag_items[-1].get("id") or "")
                if not next_last or next_last == last_id:
                    break
                pos += len(frag_items)
                last_id = next_last
            return collected
        except Exception:
            return existing

    def fetch_latest_tracklists(
        self, genre_slug: str = "", include_ajax_enrichment: bool = False
    ) -> list[TracklistSummary]:
        clean_genre = re.sub(r"[^a-z0-9-]", "", genre_slug or "", flags=re.I)
        if clean_genre:
            rss_items = self.fetch_rss_tracklists()
            archive_filtered = [it for it in rss_items if matches_genre_filter(it, clean_genre)]
            try:
                genre_url = f"https://www.1001tracklists.com/genre/{clean_genre}/index.html"
                genre_items, _ = self.scrape_listing_page(genre_url)
                return merge_summary_lists(genre_items, archive_filtered)
            except Exception:
                if archive_filtered:
                    return archive_filtered
                raise

        home_items: list[TracklistSummary] = []
        home_html = ""
        home_err: Exception | None = None
        try:
            home_items, home_html = self.scrape_listing_page("https://www.1001tracklists.com/")
        except Exception as exc:
            home_err = exc

        if include_ajax_enrichment and home_items and len(home_items) < 40:
            home_items = self._enrich_homepage_ajax(home_html, home_items)

        rss_items = self.fetch_rss_tracklists()
        if not home_items and not rss_items and home_err is not None:
            raise home_err

        return merge_summary_lists(home_items, rss_items)

    def _record_subpage_rate_limit(self) -> int:
        self._subpage_rate_limit_hits = min(self._subpage_rate_limit_hits + 1, 4)
        # Escalating cooldown so repeated hits let 1001Tracklists' IP overuse window expire cleanly:
        # 15m -> 30m -> 60m -> 60m
        cooldown_s = min(60 * 60, (15 * 60) * (2 ** (self._subpage_rate_limit_hits - 1)))
        self._subpage_rate_limited_until = time.monotonic() + cooldown_s
        return cooldown_s

    def rate_limit_remaining_seconds(self) -> float:
        return max(0.0, self._subpage_rate_limited_until - time.monotonic())

    def fetch_tracklist_details(self, raw_url: str, force_refresh: bool = False) -> TracklistDetails:
        safe_url = assert_safe_tracklist_url(raw_url)
        cached = self._details_cache.get(safe_url)
        if not force_refresh and cached and (time.monotonic() - cached[0]) < 2 * 60 * 60:
            return TracklistDetails(
                **{**cached[1].__dict__, "tracks": sanitize_tracklist_cues(cached[1].tracks)}
            )

        if time.monotonic() < self._subpage_rate_limited_until:
            if cached:
                return cached[1]
            raise RateLimitError(
                "1001Tracklists временно ограничил загрузку страниц треклистов (антибот-проверка)."
            )

        status, final_url, html = self.throttled_fetch(safe_url)
        is_overuse = "limited due to overuse" in html.lower()
        if status == 429 and not is_overuse and "turnstile-container" not in html:
            print(f"[scraper] Soft rate limit (HTTP {status}) for {safe_url}; retrying once after 10s...")
            time.sleep(10.0)
            status, final_url, html = self.throttled_fetch(safe_url)

        if is_anti_bot_response(status, html):
            self._record_subpage_rate_limit()
            if cached:
                return cached[1]
            raise RateLimitError(
                "1001Tracklists временно ограничил загрузку страниц треклистов (лимит запросов / overuse)."
            )

        if status < 200 or status >= 300:
            if cached:
                return cached[1]
            raise RuntimeError(f"Не удалось загрузить страницу треклиста (HTTP {status})")

        self._subpage_rate_limit_hits = 0
        assert_safe_tracklist_url(final_url)
        details = parse_tracklist_details_html(html, final_url)
        self._details_cache[safe_url] = (time.monotonic(), details)
        self._details_cache[final_url] = (time.monotonic(), details)
        return details
