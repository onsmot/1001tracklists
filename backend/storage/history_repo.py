"""Repository for published channel history, tracked releases, and seen tracklists."""

from __future__ import annotations

import json
import logging
from typing import Any

from backend.core import PublishedRecord, TrackedRelease, utc_now_iso

from .base import BaseRepository

logger = logging.getLogger("storage.history")


class HistoryRepository(BaseRepository):
    """Persists published posts, follow-up tracking entries, and seen deduplication."""

    def load_history(self) -> list[PublishedRecord]:
        """Return all published records ordered newest first."""
        rows = self.fetch_all(
            "SELECT tracklist_id, data FROM history ORDER BY published_at DESC"
        )
        out: list[PublishedRecord] = []
        for row in rows:
            try:
                out.append(PublishedRecord.from_dict(json.loads(row["data"])))
            except Exception as exc:
                logger.warning(
                    "Skipping corrupt history row %s: %s", row["tracklist_id"], exc
                )
                continue
        return out

    def get_history_record(self, tracklist_id: str) -> PublishedRecord | None:
        """Look up a published record by ``tracklist_id`` (with legacy ID fallback)."""
        if not tracklist_id:
            return None
        direct = self.get_json_model(
            "history", "tracklist_id", tracklist_id, PublishedRecord.from_dict
        )
        if direct:
            return direct
        for row in self.fetch_all("SELECT tracklist_id, data FROM history"):
            try:
                parsed = json.loads(row["data"])
                if (
                    parsed.get("id") == tracklist_id
                    or parsed.get("tracklistId") == tracklist_id
                ):
                    return PublishedRecord.from_dict(parsed)
            except Exception as exc:
                logger.warning(
                    "Skipping corrupt history row %s during lookup for %s: %s",
                    row["tracklist_id"],
                    tracklist_id,
                    exc,
                )
                continue
        return None

    def has_history_record(self, tracklist_id: str) -> bool:
        """Return ``True`` if ``tracklist_id`` exists in ``history``."""
        if not tracklist_id:
            return False
        return (
            self.fetch_one(
                "SELECT 1 FROM history WHERE tracklist_id = ? LIMIT 1", (tracklist_id,)
            )
            is not None
        )

    def save_history_record(self, record: PublishedRecord) -> None:
        """Insert or update a published channel record."""
        pub_at = record.published_at or utc_now_iso()
        self.execute_commit(
            "INSERT OR REPLACE INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
            (
                record.tracklist_id,
                json.dumps(record.to_dict(), ensure_ascii=False),
                pub_at,
            ),
        )

    def update_history_record(
        self, tracklist_id: str, **patch: Any
    ) -> PublishedRecord | None:
        """Apply partial field updates to an existing published record."""
        record = self.get_history_record(tracklist_id)
        if not record:
            return None
        data = record.to_dict()
        data.update(patch)
        data["updatedAt"] = utc_now_iso()
        updated = PublishedRecord.from_dict(data)
        self.save_history_record(updated)
        return updated

    def delete_history_record(self, tracklist_id: str) -> None:
        """Delete a record along with its tracked and seen entries."""
        with self.ctx.lock:
            self.ctx.conn.execute(
                "DELETE FROM history WHERE tracklist_id = ?", (tracklist_id,)
            )
            self.ctx.conn.execute(
                "DELETE FROM tracked_releases WHERE tracklist_id = ?", (tracklist_id,)
            )
            self.ctx.conn.execute(
                "DELETE FROM seen_tracklists WHERE tracklist_id = ?", (tracklist_id,)
            )
            self.ctx.commit_if_outer()

    def clear_history(self) -> None:
        """Delete all history, tracked releases, and seen records."""
        with self.ctx.lock:
            self.ctx.conn.execute("DELETE FROM history")
            self.ctx.conn.execute("DELETE FROM tracked_releases")
            self.ctx.conn.execute("DELETE FROM seen_tracklists")
            self.ctx.commit_if_outer()

    def is_tracklist_seen_or_handled(self, tracklist_id: str) -> bool:
        """Return ``True`` if a tracklist is already published or has a non-failed job."""
        if not tracklist_id:
            return False
        if self.has_history_record(tracklist_id):
            return True
        if self.fetch_one(
            "SELECT 1 FROM seen_tracklists WHERE tracklist_id = ? AND status = 'published' LIMIT 1",
            (tracklist_id,),
        ):
            return True
        return (
            self.fetch_one(
                "SELECT 1 FROM jobs WHERE tracklist_id = ? AND status != 'failed' LIMIT 1",
                (tracklist_id,),
            )
            is not None
        )

    def mark_tracklist_seen(
        self,
        tracklist_id: str,
        url: str,
        title: str,
        status: str,
        is_exclusive: bool = False,
        last_error: str | None = None,
    ) -> None:
        """Insert or update deduplication metadata for a tracklist."""
        if not tracklist_id:
            return
        now = utc_now_iso()
        with self.ctx.lock:
            existing = self.ctx.conn.execute(
                "SELECT attempts, first_seen_at, is_exclusive FROM seen_tracklists WHERE tracklist_id = ?",
                (tracklist_id,),
            ).fetchone()
            attempts = (
                (int(existing["attempts"]) + (1 if status == "queued" else 0))
                if existing
                else 1
            )
            first_seen_at = existing["first_seen_at"] if existing else now
            excl_val = (
                1 if ((existing and existing["is_exclusive"]) or is_exclusive) else 0
            )
            self.ctx.conn.execute(
                """
                INSERT OR REPLACE INTO seen_tracklists
                (tracklist_id, url, title, is_exclusive, status, attempts, last_error, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tracklist_id,
                    url,
                    title,
                    excl_val,
                    status,
                    attempts,
                    last_error,
                    first_seen_at,
                    now,
                ),
            )
            self.ctx.commit_if_outer()

    def get_tracked_releases(self) -> list[TrackedRelease]:
        """Return releases awaiting missing audio or timecodes, oldest checked first."""
        rows = self.fetch_all(
            "SELECT tracklist_id, data FROM tracked_releases ORDER BY updated_at ASC"
        )
        res: list[TrackedRelease] = []
        for row in rows:
            try:
                res.append(TrackedRelease.from_dict(json.loads(row["data"])))
            except Exception as exc:
                logger.warning(
                    "Skipping corrupt tracked_releases row %s: %s",
                    row["tracklist_id"],
                    exc,
                )
                continue
        return res

    def save_tracked_release(self, release: TrackedRelease) -> None:
        """Insert or update a tracked release entry."""
        now = utc_now_iso()
        if not release.created_at:
            release.created_at = now
        release.updated_at = now
        self.execute_commit(
            "INSERT OR REPLACE INTO tracked_releases (tracklist_id, data, updated_at) VALUES (?, ?, ?)",
            (
                release.tracklist_id,
                json.dumps(release.to_dict(), ensure_ascii=False),
                now,
            ),
        )

    def remove_tracked_release(self, tracklist_id: str) -> None:
        """Remove a tracklist from follow-up monitoring."""
        self.delete_by_key("tracked_releases", "tracklist_id", tracklist_id)
