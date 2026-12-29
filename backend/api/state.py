"""Shared server state, auth verification, and bootstrap payload builder."""

from __future__ import annotations

import hmac
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.core import (
    SessionManager,
    TrackItem,
    env_str,
    mask_secret,
    normalize_chat_key,
    verify_password,
)
from backend.modules.catalog import ScraperClient, mask_proxy_url
from backend.modules.delivery import telegram_request
from backend.modules.pipeline import JobRunner, get_gha_dispatch_config
from backend.storage import LocalStore

logger = logging.getLogger("api")


def parse_tracks_from_payload(raw_tracks: Any) -> list[TrackItem]:
    """Convert a JSON list of track dicts into validated :class:`~backend.core.models.TrackItem` objects.

    Args:
        raw_tracks: Untrusted JSON field from an API request body.

    Returns:
        List of non-empty :class:`~backend.core.models.TrackItem` instances with default positions.
    """
    if not isinstance(raw_tracks, list):
        return []
    out: list[TrackItem] = []
    for idx, item in enumerate(raw_tracks):
        if isinstance(item, dict):
            ti = TrackItem.from_dict(item)
            if not ti.position:
                ti.position = f"{idx + 1:02d}"
            if ti.title:
                out.append(ti)
    return out


@dataclass
class SetCastServerState:
    """Thread-safe container for dependencies and runtime state shared across HTTP requests."""

    store: LocalStore
    scraper: ScraperClient
    runner: JobRunner
    dist_dir: Path
    wake_event: threading.Event
    admin_secret: str = ""
    ingest_secret: str = ""
    enrich_mode: str = "local"
    env_proxy_url: str = ""
    webhook_secret: str = ""
    allowed_origin: str = ""
    public_base_url: str = ""
    admin_chat_id: str = ""
    max_per_run: int = 8
    worker_running: bool = False
    sessions: SessionManager = field(default_factory=SessionManager)
    telegram_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    telegram_meta_cache: dict[str, Any] = field(default_factory=dict)
    telegram_meta_checked_at: float = 0.0
    telegram_refresh_in_flight: bool = False
    setup_lock: threading.Lock = field(default_factory=threading.Lock)

    def effective_enrich_mode(self) -> str:
        """Return active enrich mode: SQLite UI override if set, otherwise ``ENRICH_MODE`` env."""
        return self.store.get_settings().effective_enrich_mode(self.enrich_mode)

    def build_pipeline_runtime(self) -> dict[str, Any]:
        """Return non-secret runtime info showing which source of truth is active."""
        settings = self.store.get_settings()
        env_clean = (self.enrich_mode or "local").strip().lower()
        env_mode = (
            env_clean if env_clean in ("hybrid", "external", "local") else "local"
        )
        eff_mode = settings.effective_enrich_mode(env_mode)
        eff_proxy = self.scraper.proxy_url or ""
        return {
            "effectiveEnrichMode": eff_mode,
            "envEnrichMode": env_mode,
            "envProxyConfigured": bool(self.env_proxy_url),
            "effectiveProxyMasked": mask_proxy_url(eff_proxy),
            "ghaDispatchConfigured": get_gha_dispatch_config() is not None,
            "activeSource": "ui"
            if settings.enrich_mode in ("hybrid", "external", "local")
            else "env",
        }

    def is_auth_configured(self) -> bool:
        """Return ``True`` when an env secret or stored admin password hash exists."""
        if self.admin_secret:
            return True
        return bool(self.store.get_admin_password_hash())

    def auth_mode(self) -> str:
        """Return ``"env"``, ``"password"``, or ``"setup"`` describing active auth."""
        if self.admin_secret:
            return "env"
        if self.store.get_admin_password_hash():
            return "password"
        return "setup"

    def verify_admin_password(self, candidate: str) -> bool:
        """Verify *candidate* against ``ADMIN_SECRET`` or the stored ``scrypt`` hash."""
        if not candidate:
            return False
        if self.admin_secret:
            return hmac.compare_digest(candidate, self.admin_secret)
        return verify_password(candidate, self.store.get_admin_password_hash())

    def verify_bearer(self, auth_header: str) -> tuple[bool, str]:
        """Validate an ``Authorization: Bearer <token>`` header."""
        if not auth_header.startswith("Bearer "):
            return False, ""
        token = auth_header[7:].strip()
        if not token:
            return False, ""
        if self.admin_secret and hmac.compare_digest(token, self.admin_secret):
            return True, token
        if self.sessions.is_valid(token):
            return True, token
        return False, ""

    def verify_ingest_bearer(self, auth_header: str) -> tuple[int, str]:
        """Validate ``Authorization: Bearer <INGEST_SECRET>`` for stateless GHA workers.

        Returns ``(http_status, error_message)`` where ``200`` indicates success.
        """
        if not self.ingest_secret:
            return 503, "INGEST_SECRET is not configured on the server."
        if not auth_header.startswith("Bearer "):
            return 401, "Authorization: Bearer header is required."
        token = auth_header[7:].strip()
        if not token or not hmac.compare_digest(token, self.ingest_secret):
            return 401, "Invalid INGEST_SECRET."
        return 200, ""

    def get_telegram_status(self, force: bool = False) -> dict[str, Any]:
        """Fetch and cache (5 min TTL) bot/channel/webhook metadata from Telegram."""
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id:
            return {
                "configured": False,
                "fromEnv": bool(env_str("TELEGRAM_BOT_TOKEN")),
                "maskedToken": mask_secret(token),
                "channelId": channel_id,
            }
        now = time.time()
        should_bg_refresh = False
        stale_copy: dict[str, Any] | None = None
        with self.telegram_cache_lock:
            if not force and self.telegram_meta_cache:
                if (now - self.telegram_meta_checked_at) < 300:
                    return dict(self.telegram_meta_cache)
                stale_copy = dict(self.telegram_meta_cache)
                if not self.telegram_refresh_in_flight:
                    self.telegram_refresh_in_flight = True
                    should_bg_refresh = True
        if stale_copy is not None:
            if should_bg_refresh:
                def _refresh_bg() -> None:
                    try:
                        self._fetch_telegram_status(token, channel_id, time.time())
                    finally:
                        with self.telegram_cache_lock:
                            self.telegram_refresh_in_flight = False

                threading.Thread(target=_refresh_bg, daemon=True).start()
            return stale_copy
        return self._fetch_telegram_status(token, channel_id, now)

    def _fetch_telegram_status(
        self, token: str, channel_id: str, now: float
    ) -> dict[str, Any]:
        status: dict[str, Any] = {
            "configured": True,
            "fromEnv": bool(env_str("TELEGRAM_BOT_TOKEN")),
            "maskedToken": mask_secret(token),
            "channelId": channel_id,
        }
        try:
            me = telegram_request(token, "getMe", {}, timeout_s=15.0)
            chat = telegram_request(
                token, "getChat", {"chat_id": channel_id}, timeout_s=15.0
            )
            status["botUsername"] = me.get("username") or ""
            status["channelTitle"] = chat.get("title") or channel_id
            if chat.get("linked_chat_id"):
                status["linkedChatId"] = str(chat["linked_chat_id"])
            status["numericChannelId"] = str(chat.get("id") or "")
            try:
                wh = telegram_request(token, "getWebhookInfo", {}, timeout_s=10.0)
                if isinstance(wh, dict):
                    status["webhookUrl"] = str(wh.get("url") or "")
                    pending_cnt = int(wh.get("pending_update_count") or 0)
                    status["webhookPendingCount"] = pending_cnt
                    if wh.get("last_error_message"):
                        status["webhookLastError"] = str(wh["last_error_message"])
                    from backend.core import set_telegram_webhook_health

                    expected_base = self.public_base_url.rstrip("/")
                    if expected_base.startswith("https://"):
                        set_telegram_webhook_health(
                            status["webhookUrl"].strip()
                            == f"{expected_base}/webhook/telegram",
                            pending_cnt,
                        )
            except Exception as wh_exc:
                logger.warning("Failed to read Telegram webhook info: %s", wh_exc)
        except Exception as exc:
            status["connectionError"] = str(exc)
            logger.warning("Telegram status check failed channel=%s: %s", channel_id, exc)
            with self.telegram_cache_lock:
                prev = self.telegram_meta_cache if isinstance(self.telegram_meta_cache, dict) else {}
                for k in ("botUsername", "channelTitle", "linkedChatId", "numericChannelId"):
                    if prev.get(k) and k not in status:
                        status[k] = prev[k]
                self.telegram_meta_cache = dict(status)
                # Retry failed Telegram status checks after 30s instead of holding errors for 5 min.
                self.telegram_meta_checked_at = now - 270.0
            return status
        with self.telegram_cache_lock:
            self.telegram_meta_cache = dict(status)
            self.telegram_meta_checked_at = now
        return status

    def is_authorized_tg_chat(
        self, chat_id: str | int, user_id: str | int | None = None
    ) -> bool:
        """Return ``True`` if a Telegram chat/user is allowed to issue webhook actions."""
        if self.admin_chat_id:
            allowed_keys = {
                normalize_chat_key(x)
                for x in self.admin_chat_id.split(",")
                if x.strip()
            }
            if normalize_chat_key(chat_id) in allowed_keys:
                return True
            if user_id is not None and normalize_chat_key(user_id) in allowed_keys:
                return True
        status = self.get_telegram_status(force=False)
        linked = status.get("linkedChatId")
        if linked and normalize_chat_key(chat_id) == normalize_chat_key(linked):
            return True
        return False

    def build_bootstrap(self) -> dict[str, Any]:
        """Build the initial dashboard snapshot returned by ``GET /api/bootstrap``."""
        settings = self.store.get_settings()
        auto_poll = self.store.get_auto_poll_state()
        yt_cookies = self.store.get_youtube_cookies()
        mc_cookies = self.store.get_mixcloud_cookies()
        return {
            "settings": settings.to_dict(),
            "pipelineRuntime": self.build_pipeline_runtime(),
            "autoPollState": auto_poll.to_dict(),
            "youtubeCookies": (
                {"lineCount": yt_cookies.line_count, "updatedAt": yt_cookies.updated_at}
                if yt_cookies
                else None
            ),
            "mixcloudCookies": (
                {"lineCount": mc_cookies.line_count, "updatedAt": mc_cookies.updated_at}
                if mc_cookies
                else None
            ),
            "telegramMeta": self.get_telegram_status(force=False),
            "feedCache": self.store.get_feed_cache(),
            "history": [r.to_dict() for r in self.store.load_history()],
            "jobs": [j.to_dict() for j in self.store.load_jobs(120)],
            "queueStats": self.store.queue_stats(),
            "trackedCount": len(self.store.get_tracked_releases()),
        }
