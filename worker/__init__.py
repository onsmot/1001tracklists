"""SetCast self-hosted VPS backend package.

Provides HTTP API + static SPA serving, Telegram webhook & bot commands,
persistent SQLite (WAL) storage, sequential direct-order job processing,
1001Tracklists scraping with persistent caching, and multi-platform audio search.

See ``worker/README.md`` for the architecture overview.
"""

from __future__ import annotations

__all__ = [
    "api_server",
    "audio_pipeline",
    "audio_search",
    "auth",
    "job_runner",
    "local_store",
    "main",
    "models",
    "mtproto_client",
    "scraper",
    "telegram_client",
    "telegram_webhook",
    "tracklist_parser",
    "utils",
]
