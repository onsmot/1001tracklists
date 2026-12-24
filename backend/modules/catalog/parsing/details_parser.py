"""1001Tracklists detail page HTML parser and embedded media-source extractor."""

from __future__ import annotations

import base64
import html as html_lib
import re
import urllib.parse
from typing import Any

from backend.core import MediaSource, TrackItem, TracklistDetails

from .cues import format_cue_seconds, parse_cue_text_to_seconds, sanitize_tracklist_cues
from .listing_parser import make_soup
from .mixcloud import normalize_mixcloud_url
from .url_utils import (
    assert_safe_tracklist_url,
    clean_text,
    is_anti_bot_response,
    normalize_artwork_url,
    split_performer_and_title,
)

_PLATFORM_PRIORITY = {
    "soundcloud": 1,
    "apple": 2,
    "hearthis": 3,
    "direct": 4,
    "bbc": 5,
    "youtube": 6,
    "mixcloud": 7,
    "spotify": 8,
}


def extract_media_sources(soup: Any, raw_html: str) -> list[MediaSource]:
    """Extract and prioritize downloadable media links from a tracklist page.

    Inspects ``<iframe>`` embeds, lazy ``data-*`` attributes, raw HTML/JSON-escaped
    URLs, ``#mediaTab1001`` anchors, and fallback Mixcloud links.

    Args:
        soup: Parsed BeautifulSoup document for the tracklist page.
        raw_html: Original raw HTML string.

    Returns:
        Deduplicated list of :class:`~backend.core.models.MediaSource` ordered by priority.
    """
    sources: list[MediaSource] = []
    seen_urls: set[str] = set()

    def add_source(platform: str, url: str, label: str, downloadable: bool) -> None:
        cleaned = url.strip()
        if platform == "mixcloud":
            norm_mc = normalize_mixcloud_url(cleaned)
            if not norm_mc:
                return
            cleaned = norm_mc
        if not cleaned or cleaned in seen_urls:
            return
        seen_urls.add(cleaned)
        sources.append(
            MediaSource(
                platform=platform, url=cleaned, label=label, downloadable=downloadable
            )
        )

    # 1. iframes
    for el in soup.select("iframe"):
        src = str(
            el.get("src") or el.get("data-src") or el.get("data-original") or ""
        ).strip()
        if not src:
            continue
        if "w.soundcloud.com/player/" in src:
            try:
                parsed = urllib.parse.urlsplit(
                    f"https:{src}" if src.startswith("//") else src
                )
                sc_url = (urllib.parse.parse_qs(parsed.query).get("url") or [""])[0]
                if sc_url:
                    add_source("soundcloud", sc_url, "SoundCloud", True)
            except ValueError:
                continue
        elif "youtube.com/embed/" in src or "youtube-nocookie.com/embed/" in src:
            m = re.search(r"embed/([A-Za-z0-9_-]{11})", src)
            if m:
                add_source(
                    "youtube",
                    f"https://www.youtube.com/watch?v={m.group(1)}",
                    "YouTube",
                    True,
                )
        elif "mixcloud.com" in src.lower():
            add_source("mixcloud", src, "Mixcloud", True)
        elif "hearthis.at" in src:
            add_source(
                "hearthis",
                f"https:{src}" if src.startswith("//") else src,
                "HearThis.at",
                True,
            )
        elif "podcasts.apple.com" in src:
            norm = re.sub(r"^//", "https://", src).replace(
                "embed.podcasts.apple.com", "podcasts.apple.com"
            )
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

    # 1b. Lazy-loaded widget attributes
    for attr in ("data-feed", "data-href", "data-url", "data-src"):
        for el in soup.select(f"[{attr}]"):
            val = str(el.get(attr) or "").strip()
            if val and "mixcloud" in val.lower():
                add_source("mixcloud", val, "Mixcloud", True)

    # 2. Raw HTML matches (including JSON-escaped slashes and HTML entities)
    unescaped_html = html_lib.unescape(raw_html).replace("\\/", "/")

    for m in re.finditer(r"https?://api\.soundcloud\.com/tracks/\d+", raw_html, re.I):
        add_source("soundcloud", m.group(0), "SoundCloud", True)
    for m in re.finditer(
        r"https?://(?:www\.)?youtube(?:-nocookie)?\.com/embed/([A-Za-z0-9_-]{11})",
        raw_html,
        re.I,
    ):
        add_source(
            "youtube", f"https://www.youtube.com/watch?v={m.group(1)}", "YouTube", True
        )
    for m in re.finditer(r'id="ytWidget_([A-Za-z0-9_-]{11})"', raw_html, re.I):
        add_source(
            "youtube", f"https://www.youtube.com/watch?v={m.group(1)}", "YouTube", True
        )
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
    for m in re.finditer(
        r"https?://(?:embed\.)?podcasts\.apple\.com/[^\"'\s<]+", raw_html, re.I
    ):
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

    sources.sort(key=lambda s: _PLATFORM_PRIORITY.get(s.platform, 99))
    return sources


def parse_tracklist_details_html(html: str, source_url: str) -> TracklistDetails:
    """Parse full tracklist metadata, cue points, tracks, and media links from HTML.

    Args:
        html: Full HTML body of a 1001Tracklists detail page.
        source_url: Requested URL used as fallback if canonical URL is absent.

    Returns:
        Populated :class:`~backend.core.models.TracklistDetails` instance.

    Raises:
        ValueError: If the HTML is empty, malformed, or an anti-bot challenge page.
    """
    soup = make_soup(html)
    canon_el = soup.select_one('link[rel="canonical"]')
    og_url_el = soup.select_one('meta[property="og:url"]')
    canonical_url = str(
        (canon_el and canon_el.get("href"))
        or (og_url_el and og_url_el.get("content"))
        or ""
    )
    resolved_url = (
        assert_safe_tracklist_url(canonical_url)
        if "/tracklist/" in canonical_url
        else assert_safe_tracklist_url(source_url)
    )

    og_title_el = soup.select_one('meta[property="og:title"]')
    h1_el = soup.select_one("h1#pageTitle")
    title_el = soup.select_one("title")
    title = (
        (clean_text(str(og_title_el.get("content") or "")) if og_title_el else "")
        or (clean_text(h1_el.get_text(" ", strip=True)) if h1_el else "")
        or (clean_text(title_el.get_text(" ", strip=True)) if title_el else "")
    )

    if not title or is_anti_bot_response(200, html):
        raise ValueError(
            "Вставленный HTML не содержит страницу треклиста (или содержит страницу проверки)."
        )

    m_id = re.search(r"/tracklist/([a-z0-9]+)/", resolved_url, re.I)
    tl_id = (
        m_id.group(1)
        if m_id
        else base64.urlsafe_b64encode(resolved_url.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")[:12]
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
        date = clean_text(d_el.get_text(" ", strip=True)) if d_el else ""

    g_el = soup.select_one("#tl_music_styles") or soup.select_one(
        '[title="musicstyle(s)"]'
    )
    genres = clean_text(g_el.get_text(" ", strip=True)) if g_el else ""
    dur_el = soup.select_one('[title="play time"]')
    duration = clean_text(dur_el.get_text(" ", strip=True)) if dur_el else ""

    rows = soup.select("div.tlpItem, tr.tlpItem") or soup.select("div.tlpTog")
    raw_tracks: list[TrackItem] = []

    for idx, row in enumerate(rows):
        row_id = str(row.get("id") or "")
        pos_id = str(row.get("data-id") or "")
        pos_node = row.select_one('[id$="_tracknumber_value"]')
        pos_text = (
            clean_text(pos_node.get_text(" ", strip=True))
            if pos_node and clean_text(pos_node.get_text(" ", strip=True))
            else f"{idx + 1:02d}"
        )

        input_candidates = [
            row.select_one(
                'input[id$="_cue_seconds"], input[id*="cue_seconds"], input[name*="cue_seconds"]'
            ),
            soup.select_one(f"#{row_id}_cue_seconds") if row_id else None,
            soup.select_one(f"#tlp{pos_id}_cue_seconds") if pos_id else None,
            soup.select_one(f"#tlp{idx}_cue_seconds"),
        ]
        cue_from_input: int | None = None
        for inp in input_candidates:
            if not inp:
                continue
            val = (
                inp.get("value")
                if inp.get("value") is not None
                else inp.get("data-value")
            )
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

        cue_from_text = parse_cue_text_to_seconds(str(row.get("data-cue") or ""))
        if cue_from_text is None:
            for cue_node in row.select(
                '.cueValueField, [id$="_cue"], [id$="_cue_value"], .cue, .bCue, [data-cue]'
            ):
                candidate = (
                    cue_node.get("data-cue")
                    or cue_node.get("value")
                    or clean_text(cue_node.get_text(" ", strip=True))
                )
                parsed_cue = parse_cue_text_to_seconds(str(candidate or ""))
                if parsed_cue is not None:
                    cue_from_text = parsed_cue
                    break

        if cue_from_text is not None and cue_from_text > 0:
            raw_cue_num: int | None = cue_from_text
        elif cue_from_input is not None and cue_from_input > 0:
            raw_cue_num = cue_from_input
        elif cue_from_text is not None:
            raw_cue_num = cue_from_text
        else:
            raw_cue_num = cue_from_input

        name_meta = row.select_one('meta[itemprop="name"]')
        track_name = (
            clean_text(str(name_meta.get("content") or "")) if name_meta else ""
        )
        if not track_name:
            fmt_el = row.select_one(".trackFormat, .trackValue")
            track_name = clean_text(fmt_el.get_text(" ", strip=True)) if fmt_el else ""
        if not track_name:
            continue

        pub_meta = row.select_one('meta[itemprop="publisher"]')
        raw_pub = str(pub_meta.get("content") or "") if pub_meta else ""
        label = (
            clean_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", raw_pub)))
            if raw_pub
            else None
        )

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
    media_sources = extract_media_sources(soup, html)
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


# Backwards-compatible private alias
_extract_media_sources = extract_media_sources
