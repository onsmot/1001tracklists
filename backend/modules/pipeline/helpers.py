"""Pure helper functions shared across the SetCast job pipeline."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from backend.core import MediaSource, TrackItem, TracklistSummary
from backend.modules.audio import validate_external_media_url


def build_custom_media_source(raw_url: str) -> MediaSource:
    """Classify and validate a user-supplied external audio URL into a :class:`MediaSource`."""
    safe_url = validate_external_media_url(raw_url)
    host = (urllib.parse.urlsplit(safe_url).hostname or "").lower()
    platform, label = "direct", "Direct Audio"
    if "soundcloud.com" in host:
        platform, label = "soundcloud", "SoundCloud"
    elif "podcasts.apple.com" in host:
        platform, label = "apple", "Apple Podcasts"
    elif "youtube.com" in host or "youtu.be" in host:
        platform, label = "youtube", "YouTube"
    elif "hearthis.at" in host:
        platform, label = "hearthis", "HearThis.at"
    elif "mixcloud.com" in host:
        platform, label = "mixcloud", "Mixcloud"
    elif "bbc.co.uk" in host or "bbc.com" in host:
        platform, label = "bbc", "BBC Sounds"
        m = re.search(
            r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})",
            safe_url,
            re.I,
        )
        if m:
            safe_url = f"https://www.bbc.co.uk/programmes/{m.group(1).lower()}"
    return MediaSource(platform=platform, url=safe_url, label=label, downloadable=True)


def compute_cue_status(tracks: list[TrackItem]) -> str:
    """Return ``'none'``, ``'partial'``, or ``'complete'`` based on non-zero cue points."""
    if not tracks:
        return "none"
    with_cues = sum(
        1
        for t in tracks
        if (t.cue_seconds is not None and t.cue_seconds > 0)
        or (t.cue_formatted and t.cue_formatted not in ("00:00", "0:00"))
    )
    if with_cues == 0:
        return "none"
    if with_cues >= max(1, len(tracks) - 1):
        return "complete"
    return "partial"


def build_last_added_chronological_batch(
    ordered_from_site: list[TracklistSummary],
    is_seen_fn: Any,
    cursor_ids: list[str] | set[str] | None = None,
    max_enqueue: int = 8,
) -> list[TracklistSummary]:
    """Select unseen sets from the top window of 1001Tracklists ``Last Added`` and reverse them.

    1001Tracklists lists newest added sets first (``[10, 9, 8, 7, 6, 5, 4]``).
    Telegram channels append new posts at the bottom, so returning ``[4, 5, 6, 7, 8, 9, 10]``
    lets monotonic ``queue_order ASC`` publish chronologically with the newest set at the bottom.
    Scanning stops at the first ID present in *cursor_ids* (or already handled) so older sets
    (``-5, -4``) never slip in later.
    """
    cap = max(0, int(max_enqueue))
    if cap == 0 or not ordered_from_site:
        return []
    cursor_set = {str(x).strip() for x in (cursor_ids or ()) if str(x).strip()}
    window: list[TracklistSummary] = []
    has_cursor = bool(cursor_set)
    for item in ordered_from_site:
        tid = (item.id or "").strip()
        if not tid:
            continue
        if has_cursor and tid in cursor_set:
            break
        if is_seen_fn(item):
            if has_cursor:
                break
            continue
        window.append(item)
        if len(window) >= cap:
            break
    window.reverse()
    return window
