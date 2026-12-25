"""Worker 1 (Collector): scrape 1001Tracklists Last Added feed and ingest into VPS."""

from __future__ import annotations

import logging

from ..parsing import RateLimitError
from ..scraping import ScraperClient
from .client import api_request

collector_log = logging.getLogger("ghaCollector")


def run_collector(
    scraper: ScraperClient, base_url: str, token: str, max_enqueue: int
) -> None:
    try:
        items = scraper.fetch_latest_tracklists(
            genre_slug="",
            include_rss=False,
            include_ajax_enrichment=(max_enqueue > 25),
            max_ajax_items=max_enqueue,
        )
        res = api_request(
            base_url,
            token,
            "POST",
            "/api/internal/feed/ingest",
            {
                "source": "gha",
                "maxEnqueue": max_enqueue,
                "updateCursor": True,
                "items": [it.to_dict() for it in items],
            },
        )
        collector_log.info(
            "Feed ingest OK: fetched=%s, scanned=%s, enqueued=%s, cursor=%s",
            len(items),
            res.get("scanned"),
            res.get("enqueued"),
            res.get("cursorCount"),
        )
    except RateLimitError as exc:
        collector_log.warning("Homepage rate-limited (order untouched): %s", exc)
    except Exception as exc:
        collector_log.warning("Feed ingest warning: %s", exc)
