"""Pure 1001Tracklists HTML, RSS, cue-sheet, and Mixcloud link parsers.

Contains zero network I/O or mutable state (Single Responsibility Principle),
making every parser straightforward to read, reuse, and unit test.
"""

from __future__ import annotations

import base64
import html as html_lib
import ipaddress
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

try:
    from bs4 import BeautifulSoup  # type: ignore
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore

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

