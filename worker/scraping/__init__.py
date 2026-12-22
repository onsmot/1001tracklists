"""1001Tracklists HTTP scraping and optional Camoufox browser fallback."""

from __future__ import annotations

from .scraper import (
    RateLimitError,
    ScraperClient,
    assert_safe_tracklist_url,
    split_performer_and_title,
)

__all__ = [
    "RateLimitError",
    "ScraperClient",
    "assert_safe_tracklist_url",
    "split_performer_and_title",
]
