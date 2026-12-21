"""Persistent SQLite (WAL) store composed from domain-focused repositories."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..models import (
    AppSettings,
    AutoPollState,
    CookiesPayload,
    PublishedRecord,
    PublishJob,
    TrackItem,
    TrackedRelease,
    TracklistDetails,
    TracklistSummary,
)
from .base import BaseRepository, DatabaseContext
from .cache_repo import CacheRepository
from .history_repo import HistoryRepository
from .jobs_repo import JobsRepository
from .schema import cleanup_ghost_history, init_schema
from .settings_repo import SettingsRepository


class LocalStore:
    """Facade composing domain repositories over a single SQLite WAL connection.

    Preserves the full historical ``LocalStore`` method interface while delegating
    SQL logic to :class:`SettingsRepository`, :class:`JobsRepository`,
    :class:`HistoryRepository`, and :class:`CacheRepository`.
    """

    def __init__(self, data_dir: str | Path | None = None, db_path: str | Path | None = None) -> None:
        root_data = Path(data_dir) if data_dir is not None else Path.cwd() / "data"
        root_data.mkdir(parents=True, exist_ok=True)
        resolved_db = Path(db_path) if db_path is not None else root_data / "setcast.db"
        conn = sqlite3.connect(str(resolved_db), check_same_thread=False, timeout=10.0)
        conn.row_factory = sqlite3.Row
        lock = threading.RLock()

        self.ctx = DatabaseContext(
            conn=conn,
            lock=lock,
            data_dir=root_data,
            db_path=resolved_db,
            youtube_cookies_path=root_data / "youtube-cookies.txt",
            mixcloud_cookies_path=root_data / "mixcloud-cookies.txt",
        )
        self.data_dir = root_data
        self.db_path = resolved_db
        self.youtube_cookies_path = self.ctx.youtube_cookies_path
        self.mixcloud_cookies_path = self.ctx.mixcloud_cookies_path
        self._lock = lock
        self._conn = conn

        init_schema(self.ctx)
        cleanup_ghost_history(self.ctx)

        self.settings_repo = SettingsRepository(self.ctx)
        self.jobs_repo = JobsRepository(self.ctx)
        self.history_repo = HistoryRepository(self.ctx)
        self.cache_repo = CacheRepository(self.ctx)

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self.ctx.lock:
            self.ctx.conn.close()

    # Settings & credentials
    def get_admin_password_hash(self) -> str | None:
        return self.settings_repo.get_admin_password_hash()

    def set_admin_password_hash(self, hashed: str) -> None:
        self.settings_repo.set_admin_password_hash(hashed)

    def get_settings(self) -> AppSettings:
        return self.settings_repo.get_settings()

    def save_settings(self, settings: AppSettings) -> None:
        self.settings_repo.save_settings(settings)

    def get_auto_poll_state(self) -> AutoPollState:
        return self.settings_repo.get_auto_poll_state()

    def save_auto_poll_state(self, state: AutoPollState) -> None:
        self.settings_repo.save_auto_poll_state(state)

    def get_enrich_cooldown_state(self) -> dict[str, Any]:
        return self.settings_repo.get_enrich_cooldown_state()

    def set_enrich_cooldown(self, cooldown_seconds: int, reason: str = "", source: str = "gha") -> dict[str, Any]:
        return self.settings_repo.set_enrich_cooldown(cooldown_seconds, reason=reason, source=source)

    def clear_enrich_cooldown(self, source: str | None = None) -> None:
        self.settings_repo.clear_enrich_cooldown(source=source)

    def get_enrich_cooldown_remaining_seconds(self, source: str | None = None) -> int:
        return self.settings_repo.get_enrich_cooldown_remaining_seconds(source=source)

    def save_feed_cache(self, items: list[TracklistSummary], source: str = "vps") -> dict[str, Any]:
        return self.settings_repo.save_feed_cache(items, source=source)

    def get_feed_cache(self) -> dict[str, Any] | None:
        return self.settings_repo.get_feed_cache()

    def get_feed_cursor(self) -> list[str]:
        return self.settings_repo.get_feed_cursor()

    def save_feed_cursor(self, tracklist_ids: list[str], source: str = "vps") -> None:
        self.settings_repo.save_feed_cursor(tracklist_ids, source=source)

    def get_youtube_cookies(self) -> CookiesPayload | None:
        return self.settings_repo.get_youtube_cookies()

    def save_youtube_cookies(self, payload: CookiesPayload | None) -> None:
        self.settings_repo.save_youtube_cookies(payload)

    def get_mixcloud_cookies(self) -> CookiesPayload | None:
        return self.settings_repo.get_mixcloud_cookies()

    def save_mixcloud_cookies(self, payload: CookiesPayload | None) -> None:
        self.settings_repo.save_mixcloud_cookies(payload)

    def get_youtube_cookies_path(self) -> str | None:
        return self.settings_repo.get_youtube_cookies_path()

    def get_mixcloud_cookies_path(self) -> str | None:
        return self.settings_repo.get_mixcloud_cookies_path()

    def get_telegram_credentials(self) -> tuple[str, str]:
        return self.settings_repo.get_telegram_credentials()

    def set_telegram_channel_id(self, channel_id: str) -> None:
        self.settings_repo.set_telegram_channel_id(channel_id)

    def get_mtproto_credentials(self) -> dict[str, Any] | None:
        return self.settings_repo.get_mtproto_credentials()

    def update_mtproto_session(self, session_string: str) -> None:
        self.settings_repo.update_mtproto_session(session_string)

    # Queue
    def next_queue_order(self) -> int:
        return self.jobs_repo.next_queue_order()

    def get_head_unfinished_job(self) -> PublishJob | None:
        return self.jobs_repo.get_head_unfinished_job()

    def get_next_runnable_job(self, strict_head_of_line: bool = True) -> PublishJob | None:
        return self.jobs_repo.get_next_runnable_job(strict_head_of_line=strict_head_of_line)

    def has_local_preferred_discovered_job(self) -> bool:
        return self.jobs_repo.has_local_preferred_discovered_job()

    def has_eligible_discovered_job(
        self,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
    ) -> bool:
        return self.jobs_repo.has_eligible_discovered_job(
            include_local_preferred=include_local_preferred,
            prefer_local_only=prefer_local_only,
            max_ahead=max_ahead,
        )

    def lease_jobs_for_enrich(
        self,
        limit: int = 8,
        lease_seconds: int = 900,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
    ) -> list[PublishJob]:
        return self.jobs_repo.lease_jobs_for_enrich(
            limit=limit,
            lease_seconds=lease_seconds,
            include_local_preferred=include_local_preferred,
            prefer_local_only=prefer_local_only,
            max_ahead=max_ahead,
        )

    def release_enrich_lease(
        self,
        job_id: str,
        progress_text: str,
        error: str | None = None,
        retry_after_seconds: int = 0,
        increment_retry: bool = False,
    ) -> PublishJob | None:
        return self.jobs_repo.release_enrich_lease(
            job_id=job_id,
            progress_text=progress_text,
            error=error,
            retry_after_seconds=retry_after_seconds,
            increment_retry=increment_retry,
        )

    def mark_job_ready(
        self,
        job_id: str,
        *,
        title: str = "",
        performer: str = "",
        artwork_url: str = "",
        track_count: int = 0,
        progress_text: str = "Готов к загрузке (детали и ссылки собраны)",
    ) -> PublishJob | None:
        return self.jobs_repo.mark_job_ready(
            job_id=job_id,
            title=title,
            performer=performer,
            artwork_url=artwork_url,
            track_count=track_count,
            progress_text=progress_text,
        )

    def queue_stats(self) -> dict[str, int]:
        return self.jobs_repo.queue_stats()

    def load_jobs(self, limit: int = 100) -> list[PublishJob]:
        return self.jobs_repo.load_jobs(limit=limit)

    def get_job(self, job_id: str) -> PublishJob | None:
        return self.jobs_repo.get_job(job_id)

    def save_job(self, job: PublishJob) -> None:
        self.jobs_repo.save_job(job)

    def delete_job(self, job_id: str) -> None:
        self.jobs_repo.delete_job(job_id)

    def clear_finished_jobs(self) -> None:
        self.jobs_repo.clear_finished_jobs()

    def requeue_interrupted_jobs(self) -> int:
        return self.jobs_repo.requeue_interrupted_jobs()

    # History, seen, tracked
    def load_history(self) -> list[PublishedRecord]:
        return self.history_repo.load_history()

    def get_history_record(self, tracklist_id: str) -> PublishedRecord | None:
        return self.history_repo.get_history_record(tracklist_id)

    def has_history_record(self, tracklist_id: str) -> bool:
        return self.history_repo.has_history_record(tracklist_id)

    def save_history_record(self, record: PublishedRecord) -> None:
        self.history_repo.save_history_record(record)

    def update_history_record(self, tracklist_id: str, **patch: Any) -> PublishedRecord | None:
        return self.history_repo.update_history_record(tracklist_id, **patch)

    def delete_history_record(self, tracklist_id: str) -> None:
        self.history_repo.delete_history_record(tracklist_id)

    def clear_history(self) -> None:
        self.history_repo.clear_history()

    def is_tracklist_seen_or_handled(self, tracklist_id: str) -> bool:
        return self.history_repo.is_tracklist_seen_or_handled(tracklist_id)

    def mark_tracklist_seen(
        self,
        tracklist_id: str,
        url: str,
        title: str,
        status: str,
        is_exclusive: bool = False,
        last_error: str | None = None,
    ) -> None:
        self.history_repo.mark_tracklist_seen(
            tracklist_id=tracklist_id,
            url=url,
            title=title,
            status=status,
            is_exclusive=is_exclusive,
            last_error=last_error,
        )

    def get_tracked_releases(self) -> list[TrackedRelease]:
        return self.history_repo.get_tracked_releases()

    def save_tracked_release(self, release: TrackedRelease) -> None:
        self.history_repo.save_tracked_release(release)

    def remove_tracked_release(self, tracklist_id: str) -> None:
        self.history_repo.remove_tracked_release(tracklist_id)

    # Caches, forwards, cue points
    def save_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        discussion_chat_id: int,
        discussion_message_id: int,
    ) -> None:
        self.cache_repo.save_telegram_forward(
            channel_id=channel_id,
            channel_message_id=channel_message_id,
            discussion_chat_id=discussion_chat_id,
            discussion_message_id=discussion_message_id,
        )

    def get_telegram_forward(
        self, channel_id: str | int, channel_message_id: int
    ) -> tuple[int, int] | None:
        return self.cache_repo.get_telegram_forward(channel_id, channel_message_id)

    def resolve_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        timeout_s: float = 20.0,
    ) -> tuple[int, int] | None:
        return self.cache_repo.resolve_telegram_forward(channel_id, channel_message_id, timeout_s=timeout_s)

    def get_cue_points(self, tracklist_id: str) -> dict[str, Any] | None:
        return self.cache_repo.get_cue_points(tracklist_id)

    def save_cue_points(
        self,
        tracklist_id: str,
        tracks: list[TrackItem],
        cue_status: str = "manual",
        source: str = "telegram_webapp",
        audio_url: str | None = None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        return self.cache_repo.save_cue_points(
            tracklist_id=tracklist_id,
            tracks=tracks,
            cue_status=cue_status,
            source=source,
            audio_url=audio_url,
            updated_by=updated_by,
        )

    def save_tracklist_details(self, details: TracklistDetails) -> None:
        self.cache_repo.save_tracklist_details(details)

    def get_cached_tracklist_details(self, tracklist_id: str) -> TracklistDetails | None:
        return self.cache_repo.get_cached_tracklist_details(tracklist_id)


__all__ = [
    "BaseRepository",
    "CacheRepository",
    "DatabaseContext",
    "HistoryRepository",
    "JobsRepository",
    "LocalStore",
    "SettingsRepository",
]
