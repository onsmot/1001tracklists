"""Repository for published channel history, tracked releases, and seen tracklists."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from backend.core import PublishedRecord, TrackedRelease, parse_iso_timestamp, utc_now_iso

from .base import BaseRepository

logger = logging.getLogger("storage.history")


class HistoryRepository(BaseRepository):
    """Persists published posts, follow-up tracking entries, and seen deduplication."""

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._metrics_lock = threading.Lock()
        self._metrics_cache: dict[str, Any] | None = None

    def _invalidate_metrics_cache(self) -> None:
        with self._metrics_lock:
            self._metrics_cache = None

    def list_history_ids(self) -> set[str]:
        """Return all published ``tracklist_id`` values without decoding JSON payloads."""
        rows = self.fetch_all("SELECT tracklist_id FROM history")
        return {str(r["tracklist_id"]) for r in rows}

    def history_metrics_snapshot(self) -> dict[str, Any]:
        """Return cached aggregate metrics for Prometheus without decoding history on every scrape."""
        with self._metrics_lock:
            if self._metrics_cache is not None:
                return dict(self._metrics_cache)

        platform_counts: dict[str, int] = {}
        cue_counts: dict[str, int] = {
            "complete": 0,
            "partial": 0,
            "missing": 0,
            "manual": 0,
        }
        total = 0
        audio_bytes = 0
        missing_audio = 0
        missing_target = 0
        max_pub_ts = 0.0

        rows = self.fetch_all(
            """
            SELECT
                published_at,
                CAST(COALESCE(json_extract(data, '$.fileSizeBytes'), 0) AS INTEGER) AS file_size_bytes,
                json_extract(data, '$.telegramAudioMessageId') AS tg_audio_id,
                json_extract(data, '$.telegramTracklistTarget') AS tg_target,
                COALESCE(json_extract(data, '$.trackCount'), 0) AS track_count,
                CASE WHEN json_type(data, '$.tracks') = 'array' THEN json_array_length(data, '$.tracks') ELSE 0 END AS tracks_len,
                json_extract(data, '$.sourcePlatform') AS source_platform,
                json_extract(data, '$.cueStatus') AS cue_status
            FROM history
            """
        )
        for r in rows:
            total += 1
            fsize = max(0, int(r["file_size_bytes"] or 0))
            has_audio = bool(fsize > 0 or r["tg_audio_id"])
            if not has_audio:
                missing_audio += 1
            if (int(r["track_count"] or 0) or int(r["tracks_len"] or 0)) > 0 and not r["tg_target"]:
                missing_target += 1
            plat = str(r["source_platform"] or "").strip().lower() or "direct"
            platform_counts[plat] = platform_counts.get(plat, 0) + 1
            audio_bytes += fsize
            raw_cue = str(r["cue_status"] or "").strip().lower()
            cue_st = "missing" if (not raw_cue or raw_cue == "none") else raw_cue
            cue_counts[cue_st] = cue_counts.get(cue_st, 0) + 1
            if r["published_at"]:
                ts = parse_iso_timestamp(str(r["published_at"]))
                if ts > max_pub_ts:
                    max_pub_ts = ts

        snap: dict[str, Any] = {
            "total": total,
            "audio_bytes": audio_bytes,
            "missing_audio": missing_audio,
            "missing_target": missing_target,
            "platform_counts": platform_counts,
            "cue_counts": cue_counts,
            "last_publish_ts": max_pub_ts,
        }
        with self._metrics_lock:
            self._metrics_cache = snap
        return dict(snap)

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
        self._invalidate_metrics_cache()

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
        self._invalidate_metrics_cache()

    def clear_history(self) -> None:
        """Delete all history, tracked releases, and seen records."""
        with self.ctx.lock:
            self.ctx.conn.execute("DELETE FROM history")
            self.ctx.conn.execute("DELETE FROM tracked_releases")
            self.ctx.conn.execute("DELETE FROM seen_tracklists")
            self.ctx.commit_if_outer()
        self._invalidate_metrics_cache()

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
