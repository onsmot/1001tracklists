"""Tracklist cue-point formatting, parsing, and placeholder sanitization."""

from __future__ import annotations

import re

from backend.core import TrackItem


def format_cue_seconds(seconds: int | None) -> str:
    """Format an integer timestamp in seconds as ``MM:SS`` or ``H:MM:SS``.

    Args:
        seconds: Non-negative offset in seconds, or ``None``.

    Returns:
        Human-readable timestamp string, or ``""`` for missing/negative values.
    """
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
    """Parse a cue string such as ``"1:05:30"``, ``"[04:20]"``, or ``"260"``.

    Args:
        raw: Raw cue text or numeric seconds string.

    Returns:
        Non-negative seconds integer, or ``None`` if unparseable/out of range.
    """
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
    """Normalize track cue points and strip placeholder ``00:00`` entries.

    A ``00:00`` cue on track 1 is preserved when later tracks have positive cues;
    otherwise zero cues are treated as missing placeholders.

    Args:
        tracks: Ordered list of :class:`~backend.core.models.TrackItem` objects.

    Returns:
        New list of :class:`~backend.core.models.TrackItem` with consistent cue fields.
    """
    normalized: list[TrackItem] = []
    for t in tracks:
        cue_sec = (
            t.cue_seconds
            if t.cue_seconds is not None
            else parse_cue_text_to_seconds(t.cue_formatted)
        )
        normalized.append(
            TrackItem(
                position=t.position,
                cue_seconds=cue_sec,
                cue_formatted=t.cue_formatted,
                title=t.title,
                label=t.label,
            )
        )
    has_positive = any(
        t.cue_seconds is not None and t.cue_seconds > 0 for t in normalized
    )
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
