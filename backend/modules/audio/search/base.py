"""Abstract base classes, query builders, and candidate scoring for audio search.

Defines the :class:`AudioSearchProvider` interface so every external audio
platform implements one uniform contract (Open/Closed & Liskov Substitution).
"""

from __future__ import annotations

import json
import re
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..download import BROWSER_USER_AGENT

STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "with",
        "feat",
        "ft",
        "presents",
        "present",
        "live",
        "radio",
        "show",
        "episode",
        "ep",
        "mix",
        "set",
        "dj",
        "podcast",
        "official",
        "audio",
        "full",
        "bbc",
        "free",
        "download",
    }
)


@dataclass(frozen=True)
class SearchContext:
    """Normalized query context passed polymorphically to every search provider.

    Attributes:
        query: Cleaned primary search query string.
        title: Original tracklist/set title.
        performer: Artist or radio-show host name.
        date: Release date string (typically ``YYYY-MM-DD``).
        duration: Raw target duration string or seconds.
        proxy_url: Optional server-side HTTP(S) proxy URL.
        include_ytdlp: Whether slower ``yt-dlp`` subprocess providers may run.
    """

    query: str
    title: str
    performer: str = ""
    date: str = ""
    duration: str = ""
    proxy_url: str = ""
    include_ytdlp: bool = True


class AudioSearchProvider(ABC):
    """Abstract base class implemented by every external audio search backend.

    Subclasses must define :attr:`platform`, :attr:`label`, and :meth:`search`.
    New platforms can be plugged into :func:`backend.modules.audio.search.engine.search_audio_candidates`
    without modifying existing ranking or deduplication logic.
    """

    platform: str = "unknown"
    label: str = "Unknown"
    platform_bonus: float = 0.0
    uses_ytdlp: bool = False

    @abstractmethod
    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        """Search this platform for candidate DJ sets matching ``ctx``.

        Args:
            ctx: Normalized query metadata and optional proxy configuration.

        Returns:
            List of raw candidate dicts containing ``platform``, ``label``,
            ``url``, ``title``, ``uploader``, and ``durationSeconds``.
        """


def tokenize(text: str) -> set[str]:
    """Split text into lowercase alphanumeric tokens excluding common stop words."""
    tokens = re.findall(r"[a-z0-9а-яё]{2,}", (text or "").lower())
    return {t for t in tokens if t not in STOP_WORDS}


def parse_duration_text_to_seconds(raw: str | int | float | None) -> int | None:
    """Parse ``HH:MM:SS``, ``MM:SS``, or numeric seconds into a positive integer."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    parts = s.split(":")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 60 + int(parts[1])
    return None


def _dedupe_words(text: str) -> str:
    tokens = text.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        if i + 3 < len(tokens) and [t.lower() for t in tokens[i : i + 2]] == [
            t.lower() for t in tokens[i + 2 : i + 4]
        ]:
            i += 2
            continue
        if out and out[-1].lower() == tokens[i].lower():
            i += 1
            continue
        out.append(tokens[i])
        i += 1
    return " ".join(out)


def build_search_query(performer: str, title: str, date: str = "") -> str:
    """Build a clean, deduplicated search query from performer, title, and date.

    Strips full ISO dates (which break strict search APIs such as Mixcloud),
    punctuation noise, and repeated performer prefixes, while appending the
    4-digit year for short queries lacking a year.
    """
    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    clean_perf = re.sub(r"\s+", " ", (performer or "")).strip()
    if clean_perf and clean_perf.lower() not in clean_title.lower():
        base = f"{clean_perf} {clean_title}"
    else:
        base = clean_title or clean_perf
    base = re.sub(r"\b20\d{2}-\d{2}-\d{2}\b", " ", base)
    if date:
        base = base.replace(date.strip(), " ")
    base = re.sub(r"\s*@\s*", " ", base)
    base = re.sub(r"[()\[\]|,;:–—/]+", " ", base)
    base = re.sub(r"\s+-\s+", " ", base)
    base = _dedupe_words(re.sub(r"\s+", " ", base).strip())
    if date and len(base) < 60:
        year_m = re.search(r"(20\d{2})", date)
        if year_m and year_m.group(1) not in base:
            base = f"{base} {year_m.group(1)}"
    return base[:120].strip()


def build_mixcloud_query_variants(
    performer: str, title: str, date: str = ""
) -> list[str]:
    """Generate ordered Mixcloud search queries from specific to compact fallback.

    Args:
        performer: Artist or podcast host name.
        title: Full release title (may include parenthetical subtitles and dates).
        date: Optional release date string.

    Returns:
        Up to 3 unique query strings ordered from most to least specific.
    """
    variants: list[str] = []

    def add(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", (q or "")).strip()
        if cleaned and cleaned.lower() not in {v.lower() for v in variants}:
            variants.append(cleaned)

    add(build_search_query(performer, title, date))
    no_parens = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    add(build_search_query(performer, no_parens, date))
    ep_match = re.search(r"\b(\d{2,4})\b", re.sub(r"\b20\d{2}\b", "", no_parens))
    if ep_match:
        perf_part = re.sub(r"[()\[\]|,;:–—/\-]+", " ", performer or "").strip()
        if perf_part:
            add(f"{perf_part} {ep_match.group(1)}")
    return variants[:3]


def _extract_episode_numbers(text: str) -> set[str]:
    """Extract non-year numeric identifiers (2-4 digits, e.g. episode numbers like 228 or 040)."""
    cleaned = re.sub(r"\b20\d{2}-\d{2}-\d{2}\b", " ", text or "")
    cleaned = re.sub(r"\b20\d{2}\b", " ", cleaned)
    nums = re.findall(r"(?<![a-z0-9])\d{2,4}(?![a-z0-9])", cleaned.lower())
    return {n.lstrip("0") or "0" for n in nums}


def score_audio_candidate(
    query: str,
    candidate_title: str,
    *,
    performer: str = "",
    uploader: str = "",
    candidate_duration_s: int | None = None,
    target_duration_s: int | None = None,
    target_date: str = "",
) -> float:
    """Score how closely an external search hit matches the target DJ set.

    Combines token overlap, performer match, episode-number check, year/date
    match, and duration similarity (heavily penalizing wrong DJs, wrong episode
    numbers, short single tracks, and half-length/truncated mixes).
    """
    q_tokens = tokenize(query)
    if not q_tokens:
        return 0.0
    cand_text = f"{candidate_title} {uploader}"
    c_tokens = tokenize(cand_text)
    if not c_tokens:
        return 0.0

    score = (len(q_tokens & c_tokens) / len(q_tokens)) * 70.0
    if performer:
        p_tokens = tokenize(performer) - {"various", "artists"}
        if p_tokens:
            overlap = p_tokens & c_tokens
            if overlap:
                score += 12.0 * (len(overlap) / len(p_tokens))
            else:
                # Reject/heavily penalize another DJ's set at the same festival/stage.
                score -= 45.0

    q_episodes = _extract_episode_numbers(query)
    if q_episodes:
        c_episodes = _extract_episode_numbers(cand_text)
        if not (q_episodes & c_episodes):
            # Reject/heavily penalize wrong episode of the same radio show (e.g. #225 vs #228).
            score -= 45.0

    if target_date:
        year_m = re.search(r"(20\d{2})", target_date)
        if year_m and year_m.group(1) in candidate_title:
            score += 8.0
        if target_date in candidate_title:
            score += 10.0
    if candidate_duration_s is not None and candidate_duration_s > 0:
        if target_duration_s and target_duration_s >= 900:
            ratio = min(candidate_duration_s, target_duration_s) / max(
                candidate_duration_s, target_duration_s
            )
            if ratio >= 0.85:
                score += 18.0
            elif ratio >= 0.65:
                score += 10.0
            else:
                # Heavily penalize truncated/wrong-length mixes (e.g. 30m clip for a 60m set).
                score -= 45.0
        else:
            if candidate_duration_s >= 1500:
                score += 12.0
            elif candidate_duration_s < 600:
                score -= 20.0
    return round(score, 2)


def fetch_json(url: str, timeout_s: float = 12.0, proxy_url: str = "") -> Any:
    """Perform a GET request expecting a JSON response, with optional proxy."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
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
            return None
        return json.loads(resp.read().decode("utf-8", errors="replace"))
