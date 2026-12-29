"""Persistent SQLite (WAL) store composed from domain-focused repositories."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from collections.abc import Iterator

from .base import BaseRepository, DatabaseContext
from .cache_repo import CacheRepository
from .history_repo import HistoryRepository
from .jobs_repo import JobsRepository
from .schema import cleanup_ghost_history, init_schema
from .settings_repo import SettingsRepository

_REPO_DELEGATES: dict[str, tuple[str, ...]] = {
    "settings_repo": (
        "fetch_one",
        "get_admin_password_hash",
        "set_admin_password_hash",
        "get_settings",
        "save_settings",
        "get_auto_poll_state",
        "save_auto_poll_state",
        "get_enrich_cooldown_state",
        "set_enrich_cooldown",
        "clear_enrich_cooldown",
        "get_enrich_cooldown_remaining_seconds",
        "save_feed_cache",
        "get_feed_cache",
        "get_feed_cursor",
        "save_feed_cursor",
        "get_youtube_cookies",
        "save_youtube_cookies",
        "get_mixcloud_cookies",
        "save_mixcloud_cookies",
        "get_youtube_cookies_path",
        "get_mixcloud_cookies_path",
        "get_telegram_credentials",
        "set_telegram_channel_id",
        "get_mtproto_credentials",
        "update_mtproto_session",
    ),
    "jobs_repo": (
        "next_queue_order",
        "get_head_unfinished_job",
        "get_next_runnable_job",
        "has_local_preferred_discovered_job",
        "has_eligible_discovered_job",
        "find_active_job_by_tracklist",
        "lease_jobs_for_enrich",
        "release_enrich_lease",
        "mark_job_ready",
        "queue_stats",
        "load_jobs",
        "get_job",
        "save_job",
        "delete_job",
        "clear_finished_jobs",
        "requeue_interrupted_jobs",
    ),
    "history_repo": (
        "load_history",
        "list_history_ids",
        "history_metrics_snapshot",
        "get_history_record",
        "has_history_record",
        "save_history_record",
        "update_history_record",
        "delete_history_record",
        "clear_history",
        "is_tracklist_seen_or_handled",
        "mark_tracklist_seen",
        "get_tracked_releases",
        "save_tracked_release",
        "remove_tracked_release",
    ),
    "cache_repo": (
        "save_telegram_forward",
        "get_telegram_forward",
        "resolve_telegram_forward",
        "get_cue_points",
        "save_cue_points",
        "save_tracklist_details",
        "get_cached_tracklist_details",
    ),
}


def _make_delegate(repo_attr: str, method_name: str) -> Any:
    def _forward(self: LocalStore, *args: Any, **kwargs: Any) -> Any:
        return getattr(getattr(self, repo_attr), method_name)(*args, **kwargs)

    _forward.__name__ = method_name
    _forward.__qualname__ = f"LocalStore.{method_name}"
    return _forward


class LocalStore:
    """Facade composing domain repositories over a single SQLite WAL connection.

    Preserves the full historical ``LocalStore`` method interface while delegating
    SQL logic to :class:`SettingsRepository`, :class:`JobsRepository`,
    :class:`HistoryRepository`, and :class:`CacheRepository`.
    """

    def __init__(
        self, data_dir: str | Path | None = None, db_path: str | Path | None = None
    ) -> None:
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

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Execute multiple store operations in one atomic SQLite transaction."""
        with self.ctx.transaction():
            yield

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self.ctx.lock:
            self.ctx.conn.close()


for _repo_attr, _methods in _REPO_DELEGATES.items():
    for _method_name in _methods:
        setattr(LocalStore, _method_name, _make_delegate(_repo_attr, _method_name))


__all__ = [
    "BaseRepository",
    "CacheRepository",
    "DatabaseContext",
    "HistoryRepository",
    "JobsRepository",
    "LocalStore",
    "SettingsRepository",
]
