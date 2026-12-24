"""Pure Telegram HTML caption, tracklist, chunk-splitting, and error formatters.

Zero network I/O is performed in this module so every formatter is easy to test.
"""

from __future__ import annotations

import re

from backend.core import AppSettings, TrackItem
from backend.modules.catalog import sanitize_tracklist_cues


def format_network_error(
    err: BaseException | str | None, target_url: str | None = None
) -> str:
    """Format an exception or error string with optional target URL and cause chain.

    Args:
        err: Exception instance, message string, or ``None``.
        target_url: Optional sanitized endpoint URL (never include bot tokens).

    Returns:
        Concise single-line diagnostic string.
    """
    if err is None:
        return f"[{target_url}] unknown error" if target_url else "unknown error"
    parts: list[str] = []
    if target_url:
        parts.append(f"target: {target_url}")
    if isinstance(err, BaseException):
        parts.append(f"error: {type(err).__name__}: {err}")
        cause = getattr(err, "__cause__", None) or getattr(err, "__context__", None)
        if cause:
            parts.append(f"cause: {type(cause).__name__}: {cause}")
    else:
        parts.append(f"error: {err}")
    return " | ".join(parts)


def escape_html(text: str) -> str:
    """Escape ``&``, ``<``, and ``>`` for Telegram HTML parse mode."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def genre_hashtags(genres: str) -> str:
    """Convert up to 4 comma/slash-separated genre labels into Telegram hashtags."""
    if not genres:
        return ""
    tags: list[str] = []
    for part in re.split(r"[,/]", genres):
        cleaned = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", "", part.strip())
        if cleaned:
            tags.append(f"#{cleaned}")
        if len(tags) >= 4:
            break
    return " ".join(tags)


def format_track_prefix(tr: TrackItem, index: int) -> str:
    """Return the clickable cue timestamp or fallback track number for a row."""
    if tr.cue_formatted:
        return tr.cue_formatted
    cleaned = tr.position.strip().rstrip(".")
    if not cleaned:
        return f"{index + 1:02d}."
    if re.fullmatch(r"\d+", cleaned):
        return f"{cleaned}."
    return cleaned


def has_tracklist_timecodes(tracks: list[TrackItem]) -> bool:
    """Return ``True`` if at least one track contains a positive cue timestamp."""
    sanitized = sanitize_tracklist_cues(tracks)
    return any(
        (t.cue_seconds is not None and t.cue_seconds > 0)
        or (bool(t.cue_formatted) and t.cue_formatted not in ("00:00", "0:00"))
        for t in sanitized
    )


def compact_tracks_text(text: str, max_html_len: int = 1010) -> tuple[str, int]:
    """Shorten a formatted tracklist to fit within Telegram's 1024-char caption limit.

    Strips verbose mix tags (e.g. ``(Original Mix)``) first, then truncates tail
    tracks with a localized ``...и ещё N треков`` suffix.

    Args:
        text: Tracklist text lines separated by newlines.
        max_html_len: Maximum permitted HTML length before truncation.

    Returns:
        Tuple ``(compacted_text, omitted_count)``.
    """
    lines = [l.strip() for l in re.split(r"\r?\n", text or "") if l.strip()]
    if not lines:
        return text, 0

    cleaned_lines: list[str] = []
    for line in lines:
        cue_m = re.match(r"^([\[(]?\d{1,3}:\d{2}(?::\d{2})?[\])]?)\s+(.+)$", line)
        num_m = re.match(r"^(\d{1,3}[.)])\s+(.+)$", line)
        prefix = cue_m.group(1) if cue_m else (num_m.group(1) if num_m else "")
        title = (
            cue_m.group(2).strip()
            if cue_m
            else (num_m.group(2).strip() if num_m else line)
        )
        title = re.sub(
            r'\s*\((?:Original|Extended|Club|Vocal|Dub|Radio|Album|Remastered|12")\s+Mix\)',
            "",
            title,
            flags=re.I,
        )
        title = re.sub(
            r"\s*-\s*(?:Original|Extended|Club|Vocal|Dub|Radio|Album)\s+Mix$",
            "",
            title,
            flags=re.I,
        )
        title = re.sub(
            r"\s*\[(?:1001Tracklists|Exclusive|World Premiere|Free Download)\]",
            "",
            title,
            flags=re.I,
        )
        title = re.sub(
            r"\s*\((?:feat\.|ft\.)\s*([^)]+)\)", r" ft. \1", title, flags=re.I
        )
        title = re.sub(r"\s{2,}", " ", title).strip()
        cleaned_lines.append(f"{prefix} {title}" if prefix else title)

    def _html_len(track_lines: list[str]) -> int:
        has_hdr = any("Треклист:" in l for l in track_lines)
        return (
            len("\n".join(track_lines))
            if has_hdr
            else len("\n".join(["<b>Треклист:</b>", *track_lines]))
        )

    if _html_len(cleaned_lines) <= max_html_len:
        return "\n".join(cleaned_lines), 0

    best_k = len(cleaned_lines)
    for k in range(len(cleaned_lines) - 1, 0, -1):
        omitted = len(cleaned_lines) - k
        word = "трек" if omitted == 1 else ("трека" if omitted < 5 else "треков")
        suffix = f"...и ещё {omitted} {word}"
        if _html_len([*cleaned_lines[:k], suffix]) <= max_html_len:
            best_k = k
            break

    omitted = len(cleaned_lines) - best_k
    word = "трек" if omitted == 1 else ("трека" if omitted < 5 else "треков")
    suffix = f"...и ещё {omitted} {word}"
    return "\n".join([*cleaned_lines[:best_k], suffix]), omitted


def build_telegram_message_url(channel_id: str, message_id: int) -> str | None:
    """Build a direct ``t.me`` link for a public ``@username`` or private ``-100...`` channel post."""
    ch = str(channel_id or "").strip()
    if not ch or not message_id:
        return None
    if ch.startswith("@"):
        return f"https://t.me/{ch[1:]}/{int(message_id)}"
    cleaned = re.sub(r"^-100", "", ch)
    if re.fullmatch(r"\d+", cleaned):
        return f"https://t.me/c/{cleaned}/{int(message_id)}"
    return None


def _strip_trailing_date(title: str, date: str) -> str:
    """Remove a duplicated trailing release date from the cover caption title."""
    cleaned = (title or "").strip()
    d = (date or "").strip()
    if cleaned and d:
        cleaned = re.sub(rf"\s*{re.escape(d)}\s*$", "", cleaned).strip()
        cleaned = cleaned.rstrip("-·•|, ").strip()
    return cleaned or (title or "").strip()


def build_telegram_post_texts(
    *,
    url: str,
    date: str,
    genres: str,
    tracks: list[TrackItem],
    settings: AppSettings,
    title: str = "",
    audio_missing: bool = False,
    audio_message_url: str | None = None,
) -> tuple[str, str, str]:
    """Build Telegram HTML cover caption, comment tracklist, and combined caption strings.

    The ``1001Tracklists`` source link is placed inside ``tracklist_html`` (comments)
    so the cover caption stays minimal. Timecodes are emitted strictly as plain text
    (never wrapped in ``<code>``) so Telegram clients treat them cleanly.

    Args:
        url: Source 1001Tracklists URL.
        date: Release date string.
        genres: Comma-separated genre labels.
        tracks: Track items belonging to the set.
        settings: Active :class:`~backend.core.models.AppSettings` controlling footer/links.
        title: Optional release title shown on the cover caption.
        audio_missing: When ``True`` (and no *audio_message_url*), appends a short
            placeholder line explaining audio is not available yet.
        audio_message_url: When provided, appends a clickable ``Аудио добавлено ↓`` link
            pointing to the late-attached audio post.

    Returns:
        Tuple ``(header_html, tracklist_html, full_caption_html)``.
    """
    lines: list[str] = []
    display_title = _strip_trailing_date(title, date)
    if display_title:
        lines.append(f"<b>{escape_html(display_title)}</b>")

    meta_parts: list[str] = []
    if settings.include_genres_hashtags and genres:
        tags = genre_hashtags(genres)
        if tags:
            meta_parts.append(tags)
    if date:
        meta_parts.append(escape_html(date))
    if meta_parts:
        lines.append(" · ".join(meta_parts))

    if settings.custom_footer.strip():
        lines.append(escape_html(settings.custom_footer.strip()))

    if audio_message_url:
        lines.append("")
        lines.append(
            f'<a href="{escape_html(audio_message_url)}">Аудио добавлено ↓</a>'
        )
    elif audio_missing:
        lines.append("")
        lines.append("Аудио пока нет — добавим, как появится.")

    header_html = "\n".join(lines)

    # CRITICAL: Timecodes MUST be plain text (never inside <code>...</code>).
    sanitized_tracks = sanitize_tracklist_cues(tracks)
    track_lines: list[str] = []
    if sanitized_tracks:
        track_lines.append("<b>Треклист:</b>")
        for idx, tr in enumerate(sanitized_tracks):
            prefix = format_track_prefix(tr, idx)
            track_lines.append(f"{escape_html(prefix)} {escape_html(tr.title)}")

    comment_blocks: list[str] = []
    if track_lines:
        comment_blocks.append("\n".join(track_lines))
    if settings.include_source_link and url:
        comment_blocks.append(f'<a href="{escape_html(url)}">1001Tracklists</a>')

    tracklist_html = "\n\n".join(comment_blocks)
    full_caption_html = "\n\n".join(p for p in (header_html, tracklist_html) if p)
    return header_html, tracklist_html, full_caption_html


def split_telegram_chunks(text: str, max_len: int = 4000) -> list[str]:
    """Split a long Telegram message on newline boundaries within *max_len* chars."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_len:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks
