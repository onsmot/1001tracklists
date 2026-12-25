"""SetCast self-hosted VPS backend package.

Provides HTTP API + static SPA serving, Telegram webhook & bot commands,
persistent SQLite (WAL) storage, sequential direct-order job processing,
1001Tracklists scraping with persistent caching, and polymorphic multi-platform
audio search.

Generate a browseable HTML documentation website directly from docstrings::

    pip install pdoc
    pdoc backend -o docs/api-html

See ``backend/README.md`` for the architecture overview.
"""

from __future__ import annotations

__all__ = [
    "api",
    "core",
    "main",
    "modules",
    "observability",
    "storage",
]
