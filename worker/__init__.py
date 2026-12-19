"""SetCast self-hosted VPS backend package.

Provides HTTP API + static SPA serving, Telegram webhook & bot commands,
persistent SQLite (WAL) storage, sequential direct-order job processing,
1001Tracklists scraping with persistent caching, and polymorphic multi-platform
audio search.

Generate a browseable HTML documentation website directly from docstrings::

    pip install pdoc
    pdoc worker -o docs/api

See ``worker/README.md`` for the architecture overview.
"""

from __future__ import annotations

__all__ = [
    "api_server",
    "audio_pipeline",
    "audio_search",
    "auth",
    "http_api",
    "job_runner",
    "local_store",
    "main",
    "media",
    "models",
    "mtproto_client",
    "parsing",
    "scraper",
    "search",
    "store",
    "telegram",
    "telegram_client",
    "telegram_webhook",
    "tracklist_parser",
    "utils",
]
