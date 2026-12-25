"""1001Tracklists listing HTML, RSS feed parsing, genre filtering, and summary merging."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import Any

try:
    from bs4 import BeautifulSoup  # type: ignore
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore

from backend.core import GENRE_OPTIONS, TracklistSummary

from .url_utils import clean_text, normalize_artwork_url

logger = logging.getLogger("catalog.parser")


def detect_platforms_from_classes(html_fragment: str) -> list[str]:
    """Infer linked audio platforms from 1001Tracklists HTML icon classes and URLs."""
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


def make_soup(markup: str) -> Any:
    """Create a BeautifulSoup document using ``lxml`` when available."""
    if BeautifulSoup is None:
        raise RuntimeError("beautifulsoup4 is required for HTML parsing")
    try:
        return BeautifulSoup(markup, "lxml")
    except Exception:
        return BeautifulSoup(markup, "html.parser")


def parse_listing_html(html: str) -> list[TracklistSummary]:
    """Parse tracklist summary cards from a 1001Tracklists HTML listing page."""
    soup = make_soup(html)
    results: list[TracklistSummary] = []
    seen_ids: set[str] = set()

    for item in soup.select("div.bItm"):
        item_id = item.get("data-id") or item.get("id") or ""
        link_el = item.select_one(".bTitle a")
        if not link_el:
            continue
        href = str(link_el.get("href") or "")
        title = clean_text(link_el.get_text(" ", strip=True))
        if not href or not title or "/tracklist/" not in href:
            continue

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", href, re.I)
        parts = href.split("/")
        safe_id = (
            m_id.group(1) if m_id else (parts[2] if len(parts) > 2 else str(item_id))
        )
        if not safe_id or safe_id in seen_ids:
            continue
        seen_ids.add(safe_id)

        kicker_el = item.select_one(".bTitle .redTxt")
        kicker = clean_text(kicker_el.get_text(" ", strip=True)) if kicker_el else ""
        date_el = item.select_one('[title="tracklist date"]')
        dur_el = item.select_one('[title="play time"]')
        ided_el = item.select_one('[title="IDed tracks / total tracks"]')
        genres_el = item.select_one('[title="musicstyle(s)"]')

        date = clean_text(date_el.get_text(" ", strip=True)) if date_el else ""
        duration = clean_text(dur_el.get_text(" ", strip=True)) if dur_el else ""
        ided_ratio = clean_text(ided_el.get_text(" ", strip=True)) if ided_el else ""
        genres = clean_text(genres_el.get_text(" ", strip=True)) if genres_el else ""

        img_el = item.select_one("img.artM")
        artwork_url = normalize_artwork_url(
            str(img_el.get("data-src") or img_el.get("src") or "") if img_el else ""
        )

        platforms = detect_platforms_from_classes(str(item))
        has_downloadable = any(
            p in platforms
            for p in ("soundcloud", "apple", "youtube", "hearthis", "bbc")
        )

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
    """Parse track count, ID ratio, duration, and genres from an RSS description."""
    rest = clean_text(desc)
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
    """Parse 1001Tracklists RSS XML into :class:`~backend.core.models.TracklistSummary` items."""
    results: list[TracklistSummary] = []
    seen_ids: set[str] = set()
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        logger.warning("Failed to parse RSS tracklists XML: %s", exc)
        return results

    for item in root.findall(".//item"):
        raw_title = clean_text(item.findtext("title") or "")
        link = clean_text(item.findtext("link") or "")
        desc = clean_text(item.findtext("description") or "")
        if not raw_title or not link or "/tracklist/" not in link:
            continue

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", link, re.I)
        safe_id = m_id.group(1) if m_id else ""
        if not safe_id or safe_id in seen_ids:
            continue
        seen_ids.add(safe_id)

        m_date = re.search(r"\s+(\d{4}-\d{2}-\d{2})$", raw_title)
        date = m_date.group(1) if m_date else ""
        title = (
            raw_title[: len(raw_title) - len(m_date.group(0))].strip()
            if m_date
            else raw_title
        )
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


def matches_genre_filter(item: TracklistSummary, genre_slug: str) -> bool:
    """Return ``True`` if *item* matches the configured *genre_slug* filter."""
    if not genre_slug:
        return True
    label = next(
        (g["label"] for g in GENRE_OPTIONS if g["slug"] == genre_slug), genre_slug
    )
    tokens = [
        t.strip() for t in re.split(r"[/,&]+|\s+", label.lower()) if len(t.strip()) >= 3
    ]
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


def infer_audio_status(item: TracklistSummary) -> str:
    """Infer ``available``, ``none``, or ``unknown`` audio status for a summary."""
    if item.audio_status in ("available", "none", "unknown"):
        if item.audio_status == "unknown" and (
            item.has_downloadable_source or item.platforms
        ):
            return "available" if item.has_downloadable_source else "none"
        return item.audio_status
    return "available" if item.has_downloadable_source else "none"


def merge_one_summary(
    existing: TracklistSummary, incoming: TracklistSummary
) -> TracklistSummary:
    """Merge two summary snapshots while keeping known platform/audio metadata."""
    ex_st = infer_audio_status(existing)
    in_st = infer_audio_status(incoming)
    use_ex = ex_st != "unknown" and in_st == "unknown"
    platforms = (
        list(existing.platforms)
        if use_ex
        else (
            list(incoming.platforms) if incoming.platforms else list(existing.platforms)
        )
    )
    has_dl = (
        existing.has_downloadable_source
        if use_ex
        else (
            incoming.has_downloadable_source
            if in_st != "unknown"
            else existing.has_downloadable_source
        )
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
        published=existing.published
        if existing.published is not None
        else incoming.published,
    )


def merge_summary_lists(*lists: list[TracklistSummary]) -> list[TracklistSummary]:
    """Deduplicate and merge multiple summary lists while preserving first-seen order."""
    by_id: dict[str, TracklistSummary] = {}
    for lst in lists:
        for item in lst:
            if not item.id:
                continue
            prev = by_id.get(item.id)
            by_id[item.id] = (
                merge_one_summary(prev, item)
                if prev
                else TracklistSummary(**item.__dict__)
            )
    return list(by_id.values())


# Backwards-compatible private aliases
_make_soup = make_soup
_infer_audio_status = infer_audio_status
_merge_one_summary = merge_one_summary
