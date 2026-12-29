"""Pure 1001Tracklists HTML, RSS, cue-sheet, proxy, and Mixcloud parsers."""

from __future__ import annotations

from .cues import format_cue_seconds, parse_cue_text_to_seconds, sanitize_tracklist_cues
from .details_parser import (
    extract_media_sources,
    parse_tracklist_details_html,
)
from .listing_parser import (
    BeautifulSoup,
    detect_platforms_from_classes,
    infer_audio_status,
    make_soup,
    matches_genre_filter,
    merge_one_summary,
    merge_summary_lists,
    parse_listing_html,
    parse_rss_description,
    parse_rss_tracklists_xml,
)
from .mixcloud import (
    MIXCLOUD_RESERVED_SEGMENTS,
    normalize_mixcloud_url,
)
from .url_utils import (
    _DISCOVER_GENRE_SLUGS,
    ALLOWED_TRACKLIST_HOSTS,
    MIN_REQUEST_GAP_S,
    USER_AGENT,
    RateLimitError,
    assert_safe_tracklist_url,
    classify_challenge_type,
    clean_text,
    describe_anti_bot_reason,
    extract_tracklist_id,
    is_anti_bot_response,
    is_tailscale_cgnat_host,
    mask_proxy_url,
    normalize_artwork_url,
    split_performer_and_title,
    validate_proxy_url,
)

__all__ = [
    "ALLOWED_TRACKLIST_HOSTS",
    "MIN_REQUEST_GAP_S",
    "MIXCLOUD_RESERVED_SEGMENTS",
    "USER_AGENT",
    "_DISCOVER_GENRE_SLUGS",
    "BeautifulSoup",
    "RateLimitError",
    "assert_safe_tracklist_url",
    "classify_challenge_type",
    "clean_text",
    "describe_anti_bot_reason",
    "detect_platforms_from_classes",
    "extract_media_sources",
    "extract_tracklist_id",
    "format_cue_seconds",
    "infer_audio_status",
    "is_anti_bot_response",
    "is_tailscale_cgnat_host",
    "make_soup",
    "mask_proxy_url",
    "matches_genre_filter",
    "merge_one_summary",
    "merge_summary_lists",
    "normalize_artwork_url",
    "normalize_mixcloud_url",
    "parse_cue_text_to_seconds",
    "parse_listing_html",
    "parse_rss_description",
    "parse_rss_tracklists_xml",
    "parse_tracklist_details_html",
    "sanitize_tracklist_cues",
    "split_performer_and_title",
    "validate_proxy_url",
]
