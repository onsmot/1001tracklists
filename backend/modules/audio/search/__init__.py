"""Polymorphic multi-platform audio search package."""

from .base import (
    AudioSearchProvider,
    SearchContext,
    build_mixcloud_query_variants,
    build_search_query,
    fetch_json,
    parse_duration_text_to_seconds,
    score_audio_candidate,
)
from .engine import (
    DEFAULT_PROVIDERS,
    search_audio_candidates,
    search_external_media_sources,
)
from .providers import (
    ApplePodcastsProvider,
    HearThisProvider,
    MixcloudProvider,
    YtDlpSearchProvider,
)

__all__ = [
    "DEFAULT_PROVIDERS",
    "ApplePodcastsProvider",
    "AudioSearchProvider",
    "HearThisProvider",
    "MixcloudProvider",
    "SearchContext",
    "YtDlpSearchProvider",
    "build_mixcloud_query_variants",
    "build_search_query",
    "fetch_json",
    "parse_duration_text_to_seconds",
    "score_audio_candidate",
    "search_audio_candidates",
    "search_external_media_sources",
]
