"""Repository for application settings, auth hash, feed cache, cookies, and Telegram credentials."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from backend.core import (
    AppSettings,
    AutoPollState,
    CookiesPayload,
    TracklistSummary,
    env_str,
    iso_after_seconds,
    parse_iso_timestamp,
    utc_now_iso,
)

from .base import BaseRepository

logger = logging.getLogger("store")


class SettingsRepository(BaseRepository):
    """Persists key-value configuration in SQLite with safe env-var fallbacks."""

    def get_admin_password_hash(self) -> str | None:
        """Return the stored salted ``scrypt`` admin password hash, if configured."""
        return self.get_setting_raw("admin_auth_hash") or None

    def set_admin_password_hash(self, hashed: str) -> None:
        """Persist the salted ``scrypt`` admin password hash."""
        self.set_setting_raw("admin_auth_hash", hashed)

    def get_settings(self) -> AppSettings:
        """Return persisted :class:`AppSettings`, falling back to defaults."""
        raw = self.get_setting_json("app_settings")
        try:
            return AppSettings.from_dict(raw) if raw is not None else AppSettings()
        except Exception as exc:
            logger.warning("Corrupt app_settings payload, resetting to defaults: %s", exc)
            return AppSettings()

    def save_settings(self, settings: AppSettings) -> None:
        """Persist :class:`AppSettings` as JSON."""
        self.set_setting_json("app_settings", settings.to_dict())

    def get_auto_poll_state(self) -> AutoPollState:
        """Return the last scheduled auto-poll state."""
        raw = self.get_setting_json("autopoll_state")
        try:
            return AutoPollState.from_dict(raw) if raw is not None else AutoPollState()
        except Exception as exc:
            logger.warning("Corrupt autopoll_state payload, resetting to defaults: %s", exc)
            return AutoPollState()

    def save_auto_poll_state(self, state: AutoPollState) -> None:
        """Persist auto-poll timestamp and summary result."""
        self.set_setting_json("autopoll_state", state.to_dict())

    def get_enrich_cooldown_state(self) -> dict[str, Any]:
        """Return the persisted global enricher cooldown payload (empty dict if unset)."""
        data = self.get_setting_json("enrich_cooldown_state")
        return data if isinstance(data, dict) else {}

    def set_enrich_cooldown(
        self, cooldown_seconds: int, reason: str = "", source: str = "gha"
    ) -> dict[str, Any]:
        """Persist a global cooldown window so stateless enricher runs stop hammering 1001Tracklists."""
        wait_s = max(60, int(cooldown_seconds))
        payload: dict[str, Any] = {
            "until": iso_after_seconds(wait_s),
            "reason": str(reason or "anti-bot rate limit")[:300],
            "source": str(source or "gha")[:32],
            "updatedAt": utc_now_iso(),
        }
        self.set_setting_json("enrich_cooldown_state", payload)
        return payload

    def clear_enrich_cooldown(self, source: str | None = None) -> None:
        """Clear global enricher cooldown (optionally only when owned by *source*)."""
        if source is not None:
            current = self.get_enrich_cooldown_state()
            if not current or current.get("source") != source:
                return
        self.delete_setting("enrich_cooldown_state")

    def get_enrich_cooldown_remaining_seconds(self, source: str | None = None) -> int:
        """Return remaining global enricher cooldown seconds (``0`` if inactive)."""
        data = self.get_enrich_cooldown_state()
        if not data:
            return 0
        if source is not None and data.get("source") != source:
            return 0
        until_ts = parse_iso_timestamp(str(data.get("until") or ""))
        if until_ts <= 0:
            return 0
        remaining = int(until_ts - time.time())
        return max(0, remaining)

    def save_feed_cache(
        self, items: list[TracklistSummary], source: str = "vps"
    ) -> dict[str, Any]:
        """Cache up to 80 latest feed summaries in SQLite for fast UI bootstrap."""
        payload = {
            "updatedAt": utc_now_iso(),
            "source": source,
            "items": [it.to_dict() for it in items[:80]],
        }
        self.set_setting_json("feed_cache", payload)
        return payload

    def get_feed_cache(self) -> dict[str, Any] | None:
        """Return the cached feed payload dict, if available."""
        data = self.get_setting_json("feed_cache")
        return data if isinstance(data, dict) else None

    def get_feed_cursor(self) -> list[str]:
        """Return the ordered list of recently seen top-window tracklist IDs."""
        data = self.get_setting_json("feed_cursor")
        if isinstance(data, dict) and isinstance(data.get("ids"), list):
            return [str(x).strip() for x in data["ids"] if str(x).strip()]
        return []

    def save_feed_cursor(self, tracklist_ids: list[str], source: str = "vps") -> None:
        """Persist up to 40 top-window tracklist IDs from Last Added."""
        deduped: list[str] = []
        seen: set[str] = set()
        for tid in tracklist_ids:
            clean = str(tid or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                deduped.append(clean)
            if len(deduped) >= 40:
                break
        if not deduped:
            return
        self.set_setting_json(
            "feed_cursor",
            {"ids": deduped, "source": source, "updatedAt": utc_now_iso()},
        )

    @staticmethod
    def _parse_cookies_env(env_name: str) -> CookiesPayload | None:
        raw = env_str(env_name)
        if not raw:
            return None
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        lines = [
            line.strip()
            for line in normalized.split("\n")
            if line.strip()
            and (
                (
                    line.strip().startswith("#HttpOnly_")
                    and len(line.strip().split("\t")) >= 6
                )
                or (not line.strip().startswith("#") and "\t" in line.strip())
            )
        ]
        final_text = (
            normalized + "\n"
            if normalized.startswith("#")
            else f"# Netscape HTTP Cookie File\n{normalized}\n"
        )
        return CookiesPayload(
            content=final_text, line_count=len(lines) or len(normalized.split("\n"))
        )

    def _get_cookies(self, key: str, env_name: str) -> CookiesPayload | None:
        raw = self.get_setting_json(key)
        if raw is not None:
            try:
                parsed = CookiesPayload.from_dict(raw)
                if parsed:
                    return parsed
            except Exception as exc:
                logger.warning("Failed to parse stored cookies %s: %s", key, exc)
        return self._parse_cookies_env(env_name)

    def _save_cookies(
        self, key: str, payload: CookiesPayload | None, target_path: Path
    ) -> None:
        if payload is None:
            self.delete_setting(key)
            target_path.unlink(missing_ok=True)
            return
        self.set_setting_json(key, payload.to_dict())
        self.sync_cookie_file(payload, target_path)

    def sync_cookie_file(
        self, payload: CookiesPayload | None, target_path: Path
    ) -> str | None:
        """Materialize a Netscape cookie payload to disk with ``0600`` permissions."""
        if not payload or not payload.content:
            return None
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            current = (
                target_path.read_text(encoding="utf-8")
                if target_path.exists()
                else None
            )
            if current != payload.content:
                target_path.write_text(payload.content, encoding="utf-8")
                os.chmod(target_path, 0o600)
            return str(target_path)
        except Exception as exc:
            logger.warning(
                "Failed to materialize cookies file %s: %s", target_path, exc
            )
            return None

    def get_youtube_cookies(self) -> CookiesPayload | None:
        """Return stored YouTube cookies or fall back to ``YOUTUBE_COOKIES`` env var."""
        return self._get_cookies("youtube_cookies", "YOUTUBE_COOKIES")

    def save_youtube_cookies(self, payload: CookiesPayload | None) -> None:
        """Save or delete YouTube cookies and keep the disk file synchronized."""
        self._save_cookies("youtube_cookies", payload, self.ctx.youtube_cookies_path)

    def get_mixcloud_cookies(self) -> CookiesPayload | None:
        """Return stored Mixcloud cookies or fall back to ``MIXCLOUD_COOKIES`` env var."""
        return self._get_cookies("mixcloud_cookies", "MIXCLOUD_COOKIES")

    def save_mixcloud_cookies(self, payload: CookiesPayload | None) -> None:
        """Save or delete Mixcloud cookies and keep the disk file synchronized."""
        self._save_cookies("mixcloud_cookies", payload, self.ctx.mixcloud_cookies_path)

    def get_youtube_cookies_path(self) -> str | None:
        """Ensure YouTube cookies exist on disk and return the path, if configured."""
        return self.sync_cookie_file(
            self.get_youtube_cookies(), self.ctx.youtube_cookies_path
        )

    def get_mixcloud_cookies_path(self) -> str | None:
        """Ensure Mixcloud cookies exist on disk and return the path, if configured."""
        return self.sync_cookie_file(
            self.get_mixcloud_cookies(), self.ctx.mixcloud_cookies_path
        )

    def get_telegram_credentials(self) -> tuple[str, str]:
        """Return ``(bot_token, channel_id)`` from env plus optional DB channel override."""
        token = env_str("TELEGRAM_BOT_TOKEN")
        channel_id = env_str("TELEGRAM_CHANNEL_ID")
        override = self.get_setting_raw("telegram_channel_override")
        if override:
            channel_id = override.strip()
        return token, channel_id

    def set_telegram_channel_id(self, channel_id: str) -> None:
        """Store a runtime override for the target Telegram channel ID."""
        self.set_setting_raw("telegram_channel_override", channel_id.strip())

    def get_mtproto_credentials(self) -> dict[str, Any] | None:
        """Return ``{api_id, api_hash, session_string}`` or ``None`` if unconfigured."""
        raw_api_id = env_str("TELEGRAM_API_ID")
        api_hash = env_str("TELEGRAM_API_HASH")
        session = env_str("TELEGRAM_MTPROTO_SESSION")
        try:
            api_id = int(raw_api_id) if raw_api_id else 0
        except ValueError:
            api_id = 0

        cfg = self.get_setting_json("mtproto_config")
        if isinstance(cfg, dict):
            api_id = int(cfg.get("apiId") or api_id)
            api_hash = str(cfg.get("apiHash") or api_hash)
            session = str(cfg.get("sessionString") or session)

        if api_id <= 0 or not api_hash:
            return None
        return {"api_id": api_id, "api_hash": api_hash, "session_string": session}

    def update_mtproto_session(self, session_string: str) -> None:
        """Persist a refreshed Telethon ``StringSession`` alongside API credentials."""
        if not session_string:
            return
        creds = self.get_mtproto_credentials()
        if not creds:
            return
        self.set_setting_json(
            "mtproto_config",
            {
                "apiId": creds["api_id"],
                "apiHash": creds["api_hash"],
                "sessionString": session_string,
            },
        )
