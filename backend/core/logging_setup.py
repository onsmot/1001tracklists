"""Structured standard-library logging configuration for SetCast worker processes."""

from __future__ import annotations

import logging
import re
import sys

from .config import env_str

_CONFIGURED = False

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_URL_CREDS_RE = re.compile(r"://[^/@\s]+:[^/@\s]+@")


def redact_secrets(text: str) -> str:
    """Redact Telegram bot tokens and ``user:pass@`` URL credentials from logs/errors."""
    if not text:
        return text
    cleaned = _BOT_TOKEN_RE.sub("bot<token>", text)
    return _URL_CREDS_RE.sub("://<redacted>@", cleaned)


class _SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = None
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_secrets(record.msg)
        return True


def configure_logging(level: str | None = None) -> None:
    """Configure root logging to stdout once with concise timestamped formatting."""
    global _CONFIGURED
    raw_level = (level or env_str("LOG_LEVEL", "INFO")).upper()
    resolved_level = getattr(logging, raw_level, logging.INFO)
    # httpx logs full request URLs at INFO (bot tokens); telethon emits verbose transport logs.
    for name in (
        "httpx",
        "httpcore",
        "telethon",
        "telethon.client.uploads",
        "telethon.client.users",
    ):
        logging.getLogger(name).setLevel(max(resolved_level, logging.WARNING))
    if _CONFIGURED:
        logging.getLogger().setLevel(resolved_level)
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_SecretRedactingFilter())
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
