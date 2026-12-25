"""Lightweight thread-safe in-process telemetry counters and gauges (zero dependencies)."""

from __future__ import annotations

import threading
import time
from typing import Any

_LOCK = threading.Lock()
_TELEGRAM_REQUESTS: dict[tuple[str, str], int] = {}
_TELEGRAM_FORWARD_SAVED = 0
_TELEGRAM_FORWARD_TIMEOUTS = 0
_TELEGRAM_COMMENT_DROPPED: dict[str, int] = {}
_TELEGRAM_WEBHOOK_OK: int | None = None
_TELEGRAM_WEBHOOK_PENDING = 0
_AUDIO_DOWNLOADS: dict[tuple[str, str], int] = {}
_AUDIO_NO_AUDIO_FALLBACKS = 0
_TRACKED_CHECKS: dict[str, int] = {}
_HTTP_REQUESTS: dict[tuple[str, str], int] = {}
_ALERTS_DELIVERY_FAILED = 0
_LAST_PUBLISH_TS = 0.0


def inc_telegram_request(method: str, outcome: str) -> None:
    """Increment the Telegram Bot API request counter."""
    key = ((method or "unknown").strip() or "unknown", (outcome or "error").strip())
    with _LOCK:
        _TELEGRAM_REQUESTS[key] = _TELEGRAM_REQUESTS.get(key, 0) + 1


def inc_telegram_forward_saved() -> None:
    """Increment saved automatic channel-to-discussion forwards."""
    global _TELEGRAM_FORWARD_SAVED
    with _LOCK:
        _TELEGRAM_FORWARD_SAVED += 1


def inc_telegram_forward_timeout() -> None:
    """Increment timeouts waiting for Telegram automatic forwards."""
    global _TELEGRAM_FORWARD_TIMEOUTS
    with _LOCK:
        _TELEGRAM_FORWARD_TIMEOUTS += 1


def inc_telegram_comment_dropped(reason: str) -> None:
    """Increment skipped/failed tracklist comment sends grouped by reason."""
    key = (reason or "unknown").strip() or "unknown"
    with _LOCK:
        _TELEGRAM_COMMENT_DROPPED[key] = _TELEGRAM_COMMENT_DROPPED.get(key, 0) + 1


def set_telegram_webhook_health(ok: bool, pending_updates: int = 0) -> None:
    """Update the Telegram webhook health and pending updates gauges."""
    global _TELEGRAM_WEBHOOK_OK, _TELEGRAM_WEBHOOK_PENDING
    with _LOCK:
        _TELEGRAM_WEBHOOK_OK = 1 if ok else 0
        _TELEGRAM_WEBHOOK_PENDING = max(0, int(pending_updates or 0))


def inc_audio_download(platform: str, outcome: str) -> None:
    """Increment audio download attempts by platform and outcome."""
    plat = (platform or "unknown").strip().lower() or "unknown"
    out = (outcome or "error").strip().lower() or "error"
    with _LOCK:
        _AUDIO_DOWNLOADS[(plat, out)] = _AUDIO_DOWNLOADS.get((plat, out), 0) + 1


def inc_audio_fallback_no_audio() -> None:
    """Increment posts published without audio after download failure."""
    global _AUDIO_NO_AUDIO_FALLBACKS
    with _LOCK:
        _AUDIO_NO_AUDIO_FALLBACKS += 1


def inc_tracked_check(outcome: str) -> None:
    """Increment tracked release refresh outcomes."""
    key = (outcome or "unknown").strip().lower() or "unknown"
    with _LOCK:
        _TRACKED_CHECKS[key] = _TRACKED_CHECKS.get(key, 0) + 1


def inc_http_request(route_group: str, status: int) -> None:
    """Increment HTTP request counter by low-cardinality route group and status code."""
    grp = (route_group or "other").strip() or "other"
    st = str(int(status)) if status else "0"
    with _LOCK:
        _HTTP_REQUESTS[(grp, st)] = _HTTP_REQUESTS.get((grp, st), 0) + 1


def inc_alerts_delivery_failed(count: int = 1) -> None:
    """Increment failed Grafana alert deliveries to Telegram admin chats."""
    global _ALERTS_DELIVERY_FAILED
    with _LOCK:
        _ALERTS_DELIVERY_FAILED += max(1, int(count))


def record_publish_success(timestamp: float | None = None) -> None:
    """Record Unix timestamp of the most recent completed publication."""
    global _LAST_PUBLISH_TS
    ts = float(timestamp if timestamp is not None else time.time())
    with _LOCK:
        if ts > _LAST_PUBLISH_TS:
            _LAST_PUBLISH_TS = ts


def telemetry_snapshot() -> dict[str, Any]:
    """Return a consistent snapshot copy of all in-process counters and gauges."""
    with _LOCK:
        return {
            "telegram_requests": dict(_TELEGRAM_REQUESTS),
            "telegram_forward_saved": _TELEGRAM_FORWARD_SAVED,
            "telegram_forward_timeouts": _TELEGRAM_FORWARD_TIMEOUTS,
            "telegram_comment_dropped": dict(_TELEGRAM_COMMENT_DROPPED),
            "telegram_webhook_ok": _TELEGRAM_WEBHOOK_OK,
            "telegram_webhook_pending": _TELEGRAM_WEBHOOK_PENDING,
            "audio_downloads": dict(_AUDIO_DOWNLOADS),
            "audio_no_audio_fallbacks": _AUDIO_NO_AUDIO_FALLBACKS,
            "tracked_checks": dict(_TRACKED_CHECKS),
            "http_requests": dict(_HTTP_REQUESTS),
            "alerts_delivery_failed": _ALERTS_DELIVERY_FAILED,
            "last_publish_ts": _LAST_PUBLISH_TS,
        }
