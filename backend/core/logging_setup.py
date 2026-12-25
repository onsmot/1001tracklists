"""Structured standard-library logging configuration for SetCast worker processes."""

from __future__ import annotations

import logging
import sys

from .config import env_str

_CONFIGURED = False


def configure_logging(level: str | None = None) -> None:
    """Configure root logging to stdout once with concise timestamped formatting."""
    global _CONFIGURED
    raw_level = (level or env_str("LOG_LEVEL", "INFO")).upper()
    resolved_level = getattr(logging, raw_level, logging.INFO)
    # httpx logs full request URLs at INFO (bot tokens); telethon uploads/users are noisy.
    for name in ("httpx", "httpcore", "telethon.client.uploads", "telethon.client.users"):
        logging.getLogger(name).setLevel(max(resolved_level, logging.WARNING))
    if _CONFIGURED:
        logging.getLogger().setLevel(resolved_level)
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s [%(name)s] %(levelname)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(resolved_level)
    _CONFIGURED = True
