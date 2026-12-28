"""Polymorphic multi-platform audio search coordinator and ranking engine."""

from __future__ import annotations

from typing import Any
from collections.abc import Sequence

from backend.core import MediaSource

from .base import (
    AudioSearchProvider,
    SearchContext,
    build_search_query,
    parse_duration_text_to_seconds,
    score_audio_candidate,
)
from .providers import (
    ApplePodcastsProvider,
    HearThisProvider,
    MixcloudProvider,
    YtDlpSearchProvider,
)

DEFAULT_PROVIDERS: tuple[AudioSearchProvider, ...] = (
    HearThisProvider(),
    MixcloudProvider(),
    ApplePodcastsProvider(),
    YtDlpSearchProvider(
        platform="soundcloud",
        label="SoundCloud",
        search_prefix="scsearch5",
        platform_bonus=4.0,
    ),
    YtDlpSearchProvider(
        platform="youtube",
        label="YouTube",
        search_prefix="ytsearch5",
        platform_bonus=0.0,
        use_proxy=True,
    ),
)

_PLATFORM_BONUS = {
    "soundcloud": 4.0,
    "hearthis": 3.0,
    "direct": 2.5,
    "apple": 2.0,
    "mixcloud": 1.0,
    "youtube": 0.0,
}


def search_audio_candidates(
    *,
    title: str,
    performer: str = "",
    date: str = "",
    duration: str = "",
    proxy_url: str = "",
    min_score: float = 35.0,
    max_results: int = 8,
    include_ytdlp_search: bool = True,
    providers: Sequence[AudioSearchProvider] | None = None,
) -> list[dict[str, Any]]:
    """Run all configured audio search providers, validate URLs, score, and rank hits.

    Args:
        title: Release or episode title.
        performer: Optional artist or show name.
        date: Optional release date (``YYYY-MM-DD``).
        duration: Optional target duration string or seconds.
        proxy_url: Optional server-side HTTP(S) proxy URL.
        min_score: Minimum relevance score threshold to keep a candidate.
        max_results: Maximum number of ranked results to return.
        include_ytdlp_search: Whether to invoke ``yt-dlp``-backed providers.
        providers: Optional custom provider sequence (enables dependency injection in tests).

    Returns:
        Ranked list of validated candidate dictionaries.

    Example:
        ```python
        hits = search_audio_candidates(
            title="Essential Mix",
            performer="Artist Name",
            duration="02:00:00",
            max_results=5,
        )
        ```
    """
    from ..download import validate_external_media_url

    query = build_search_query(performer, title, date)
    if not query:
        return []
    ctx = SearchContext(
        query=query,
        title=title,
        performer=performer,
        date=date,
        duration=duration,
        proxy_url=proxy_url,
        include_ytdlp=include_ytdlp_search,
    )
    target_dur = parse_duration_text_to_seconds(duration)
    active_providers = providers if providers is not None else DEFAULT_PROVIDERS

    raw_candidates: list[dict[str, Any]] = []
    for provider in active_providers:
        if provider.uses_ytdlp and not include_ytdlp_search:
            continue
        raw_candidates.extend(provider.search(ctx))

    seen_urls: set[str] = set()
    scored: list[dict[str, Any]] = []
    for cand in raw_candidates:
        raw_url = str(cand.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            safe_url = validate_external_media_url(raw_url)
        except ValueError:
            continue
        if safe_url in seen_urls:
            continue
        seen_urls.add(safe_url)
        effective_performer = (performer or "").strip()
        if (
            not effective_performer
            or effective_performer.lower() in {"various artists", "various", "va"}
        ) and "@" in (title or ""):
            effective_performer = title.split("@", 1)[0].strip()
        sc = score_audio_candidate(
            query,
            str(cand.get("title") or ""),
            performer=effective_performer,
            uploader=str(cand.get("uploader") or ""),
            candidate_duration_s=cand.get("durationSeconds"),
            target_duration_s=target_dur,
            target_date=date,
        )
        if sc < min_score:
            continue
        scored.append(
            {
                "platform": cand["platform"],
                "label": f"{cand['label']} (поиск)",
                "url": safe_url,
                "title": cand.get("title") or "",
                "uploader": cand.get("uploader") or "",
                "durationSeconds": cand.get("durationSeconds"),
                "score": sc,
            }
        )

    scored.sort(
        key=lambda c: (
            c["score"] + _PLATFORM_BONUS.get(c["platform"], 0.0),
            c["score"],
        ),
        reverse=True,
    )
    return scored[:max_results]


def search_external_media_sources(
    *,
    title: str,
    performer: str = "",
    date: str = "",
    duration: str = "",
    proxy_url: str = "",
    existing_urls: set[str] | None = None,
    min_score: float = 55.0,
    max_results: int = 5,
    providers: Sequence[AudioSearchProvider] | None = None,
) -> list[MediaSource]:
    """Search external platforms and return deduplicated :class:`MediaSource` items."""
    existing = existing_urls or set()
    candidates = search_audio_candidates(
        title=title,
        performer=performer,
        date=date,
        duration=duration,
        proxy_url=proxy_url,
        min_score=min_score,
        max_results=max_results * 2,
        providers=providers,
    )
    out: list[MediaSource] = []
    for c in candidates:
        if c["url"] in existing:
            continue
        out.append(
            MediaSource(
                platform=str(c["platform"]),
                url=str(c["url"]),
                label=str(c["label"]),
                downloadable=True,
            )
        )
        if len(out) >= max_results:
            break
    return out
