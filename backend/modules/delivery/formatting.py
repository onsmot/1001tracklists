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


_HTML_TOKEN_RE = re.compile(r"(<[^>]+>|&[a-zA-Z0-9#]+;|.)" , re.DOTALL)
_HTML_TAG_NAME_RE = re.compile(r"^<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>$")
_VOID_HTML_TAGS = frozenset({"br", "hr", "img"})
_SOURCE_LINK_LINE_RE = re.compile(r'^<a\s+href="[^"]+">1001Tracklists</a>$', re.I)
_TRACKLIST_HEADER_RE = re.compile(r"^(?:<b>)?Треклист:(?:</b>)?$", re.I)


def truncate_telegram_html(text: str, max_len: int = 1024) -> str:
    """Truncate Telegram HTML without splitting tags/entities or leaving unclosed tags."""
    if not text or max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text

    out: list[str] = []
    open_tags: list[str] = []
    used = 0

    def _closing_len(stack: list[str]) -> int:
        return sum(len(f"</{tag}>") for tag in stack)

    for match in _HTML_TOKEN_RE.finditer(text):
        token = match.group(0)
        if token.startswith("<") and token.endswith(">"):
            tag_m = _HTML_TAG_NAME_RE.match(token)
            if not tag_m:
                if used + len(token) + _closing_len(open_tags) > max_len:
                    break
                out.append(token)
                used += len(token)
                continue
            is_close = bool(tag_m.group(1))
            tag_name = tag_m.group(2).lower()
            is_self = tag_m.group(3).rstrip().endswith("/") or tag_name in _VOID_HTML_TAGS
            if is_close:
                if tag_name in open_tags:
                    # Only emit closing tag if we have room; it reduces future closing cost
                    idx = len(open_tags) - 1 - open_tags[::-1].index(tag_name)
                    new_stack = open_tags[:idx]
                    if used + len(token) + _closing_len(new_stack) <= max_len:
                        out.append(token)
                        used += len(token)
                        open_tags.pop(idx)
                continue
            if is_self:
                if used + len(token) + _closing_len(open_tags) > max_len:
                    break
                out.append(token)
                used += len(token)
                continue
            next_stack = [*open_tags, tag_name]
            if used + len(token) + _closing_len(next_stack) > max_len:
                break
            out.append(token)
            used += len(token)
            open_tags = next_stack
        else:
            if used + len(token) + _closing_len(open_tags) > max_len:
                break
            out.append(token)
            used += len(token)

    for tag in reversed(open_tags):
        out.append(f"</{tag}>")
    return "".join(out)


def _plural_tracks(count: int) -> str:
    n = abs(count) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return "треков"
    if n1 == 1:
        return "трек"
    if 2 <= n1 <= 4:
        return "трека"
    return "треков"


def _strip_verbose_track_tags(line: str) -> str:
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
    return f"{prefix} {title}" if prefix else title


def compact_tracks_text(text: str, max_html_len: int = 1010) -> tuple[str, int]:
    """Shorten a formatted tracklist to fit within Telegram's 1024-char caption limit.

    Separates optional header lines (including ``<b>Треклист:</b>``) and trailing
    ``1001Tracklists`` source link so only real track rows are stripped or counted
    as omitted. Always guarantees output length ``<= max_html_len``.

    Returns:
        Tuple ``(compacted_text, omitted_count)``.
    """
    raw_lines = [l.strip() for l in re.split(r"\r?\n", text or "") if l.strip()]
    if not raw_lines:
        return text, 0

    header_lines: list[str] = []
    source_link_line = ""
    track_lines: list[str] = []

    # Preserve leading header block (title/meta + "Треклист:") when present
    hdr_idx = next(
        (i for i, l in enumerate(raw_lines) if _TRACKLIST_HEADER_RE.match(l)),
        None,
    )
    body_start = 0
    if hdr_idx is not None:
        header_lines = raw_lines[: hdr_idx + 1]
        body_start = hdr_idx + 1

    body = raw_lines[body_start:]
    if body and _SOURCE_LINK_LINE_RE.match(body[-1]):
        source_link_line = body[-1]
        body = body[:-1]

    track_lines = [_strip_verbose_track_tags(l) for l in body]

    # When called on plain track lines (without header), reserve space for "<b>Треклист:</b>\n"
    reserved_hdr_len = 0 if header_lines else len("<b>Треклист:</b>\n")

    def _compose(
        kept: list[str],
        suffix: str | None = None,
        *,
        include_footer: bool = True,
    ) -> str:
        blocks: list[str] = []
        main_lines: list[str] = [*header_lines, *kept]
        if suffix:
            main_lines.append(suffix)
        if main_lines:
            blocks.append("\n".join(main_lines))
        if include_footer and source_link_line:
            blocks.append(source_link_line)
        return "\n\n".join(blocks)

    def _fits(candidate: str) -> bool:
        return len(candidate) + reserved_hdr_len <= max_html_len

    full_candidate = _compose(track_lines, include_footer=True)
    if _fits(full_candidate):
        return full_candidate, 0

    # Try keeping as many tracks as possible while preserving the source link first.
    if track_lines:
        for include_footer in ((True, False) if source_link_line else (False,)):
            for k in range(len(track_lines) - 1, 0, -1):
                omitted = len(track_lines) - k
                suffix = f"...и ещё {omitted} {_plural_tracks(omitted)}"
                cand = _compose(
                    track_lines[:k], suffix, include_footer=include_footer
                )
                if _fits(cand):
                    return cand, omitted

        # Even 1 full track + suffix overflows: truncate the first track cleanly.
        omitted = len(track_lines) - 1
        suffix = (
            f"...и ещё {omitted} {_plural_tracks(omitted)}" if omitted > 0 else ""
        )
        for include_footer in ((True, False) if source_link_line else (False,)):
            overhead = len(
                _compose([], suffix or None, include_footer=include_footer)
            ) + reserved_hdr_len
            avail = max_html_len - overhead - 2  # newline + ellipsis buffer
            if avail >= 10:
                short_first = (
                    truncate_telegram_html(track_lines[0], avail - 1).rstrip() + "…"
                )
                cand = _compose(
                    [short_first], suffix or None, include_footer=include_footer
                )
                if _fits(cand):
                    return cand, omitted

    fallback = _compose([], None, include_footer=bool(source_link_line))
    return truncate_telegram_html(fallback, max(0, max_html_len - reserved_hdr_len)), len(
        track_lines
    )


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


def _split_long_html_line(line: str, max_len: int) -> list[str]:
    if len(line) <= max_len:
        return [line]
    tokens = [m.group(0) for m in _HTML_TOKEN_RE.finditer(line)]
    parts: list[str] = []
    cur: list[str] = []
    cur_len = 0
    open_tags: list[tuple[str, str]] = []  # (tag_name, raw_opening_tag)

    def _closing_suffix(tags: list[tuple[str, str]]) -> str:
        return "".join(f"</{name}>" for name, _ in reversed(tags))

    def _opening_prefix(tags: list[tuple[str, str]]) -> str:
        return "".join(raw for _, raw in tags)

    def _track_tags(tok_slice: list[str]) -> list[tuple[str, str]]:
        stack: list[tuple[str, str]] = []
        for t in tok_slice:
            if t.startswith("<") and t.endswith(">"):
                m = _HTML_TAG_NAME_RE.match(t)
                if m:
                    name = m.group(2).lower()
                    if m.group(1):
                        if stack and stack[-1][0] == name:
                            stack.pop()
                    elif name not in {"br"} and not t.endswith("/>"):
                        stack.append((name, t))
        return stack

    def _flush_slice(head: list[str], tail: list[str]) -> None:
        nonlocal cur, cur_len, open_tags
        head_str = "".join(head).rstrip()
        mid_tags = _track_tags(head)
        if head_str:
            parts.append(head_str + _closing_suffix(mid_tags))
        open_tags = mid_tags
        prefix_tokens = [raw for _, raw in open_tags]
        cur = prefix_tokens + tail
        cur_len = sum(len(t) for t in cur)

    for tok in tokens:
        tag_name = ""
        is_open = False
        is_close = False
        if tok.startswith("<") and tok.endswith(">"):
            m = _HTML_TAG_NAME_RE.match(tok)
            if m:
                tag_name = m.group(2).lower()
                is_close = bool(m.group(1))
                is_open = not is_close and tag_name not in {"br"} and not tok.endswith("/>")

        tentative_tags = _track_tags(cur + [tok])
        reserved_close = len(_closing_suffix(tentative_tags))
        if cur and cur_len + len(tok) + reserved_close > max_len:
            ws_idx = next(
                (i for i in range(len(cur) - 1, -1, -1) if cur[i].isspace()),
                None,
            )
            if ws_idx is not None and ws_idx > 0:
                _flush_slice(cur[:ws_idx], cur[ws_idx + 1 :])
            else:
                _flush_slice(cur, [])
        if len(tok) + len(_closing_suffix(open_tags)) > max_len and not (is_open or is_close):
            if cur:
                _flush_slice(cur, [])
            parts.append(tok)
            continue
        cur.append(tok)
        cur_len += len(tok)
    if cur:
        final_str = "".join(cur)
        end_tags = _track_tags(cur)
        if final_str.strip():
            parts.append(final_str + _closing_suffix(end_tags))
    return [p for p in parts if p]


def split_telegram_chunks(text: str, max_len: int = 4000) -> list[str]:
    """Split a long Telegram message within *max_len* chars without breaking HTML tokens."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        sub_lines = _split_long_html_line(line, max_len) if len(line) > max_len else [line]
        for part in sub_lines:
            candidate = f"{current}\n{part}" if current else part
            if len(candidate) > max_len:
                if current:
                    chunks.append(current)
                current = part
            else:
                current = candidate
    if current:
        chunks.append(current)
    return chunks
