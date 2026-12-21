"""Repository for the strict Last Added 3-stage SQLite job pipeline."""

from __future__ import annotations

import json

from ..models import PublishJob
from ..utils import iso_after_seconds, utc_now_iso
from .base import BaseRepository

_ACTIVE_STATUSES = ("scraping", "downloading", "transcoding", "uploading")
_WAITING_STATUSES = ("discovered", "queued", "ready")
_UNFINISHED_STATUSES = (*_WAITING_STATUSES, *_ACTIVE_STATUSES)


class JobsRepository(BaseRepository):
    """Manages strictly ordered :class:`PublishJob` records without Redis or Celery.

    Lifecycle:
        ``discovered`` -> ``scraping`` (leased) -> ``ready`` -> ``downloading`` ->
        ``transcoding`` -> ``uploading`` -> ``completed`` (or ``failed``).

    Legacy ``queued`` jobs remain fully supported for backwards compatibility.
    """

    def next_queue_order(self) -> int:
        """Return the next monotonic ``queue_order`` preserving chronological order."""
        row = self.fetch_one("SELECT COALESCE(MAX(queue_order), 0) AS max_ord FROM jobs")
        return int(row["max_ord"] or 0) + 1 if row else 1

    def get_head_unfinished_job(self) -> PublishJob | None:
        """Return the lowest ``queue_order`` job that is not yet completed or failed."""
        placeholders = ",".join("?" for _ in _UNFINISHED_STATUSES)
        row = self.fetch_one(
            f"""
            SELECT data FROM jobs
            WHERE status IN ({placeholders})
            ORDER BY queue_order ASC, created_at ASC
            LIMIT 1
            """,
            _UNFINISHED_STATUSES,
        )
        if not row:
            return None
        try:
            return PublishJob.from_dict(json.loads(row["data"]))
        except Exception:
            return None

    def get_next_runnable_job(self, strict_head_of_line: bool = True) -> PublishJob | None:
        """Return the next job ready for the Publisher (Worker 3).

        When *strict_head_of_line* is ``True`` (default), later jobs never overtake
        an earlier unfinished job that is still ``discovered``, ``scraping``, or
        waiting on a short retry backoff.
        """
        now_iso = utc_now_iso()
        if strict_head_of_line:
            head = self.get_head_unfinished_job()
            if not head:
                return None
            if head.status not in ("ready", "queued"):
                return None
            if head.next_retry_at and head.next_retry_at > now_iso:
                return None
            return head

        row = self.fetch_one(
            """
            SELECT data FROM jobs
            WHERE status IN ('ready', 'queued')
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY queue_order ASC, created_at ASC
            LIMIT 1
            """,
            (now_iso,),
        )
        if not row:
            return None
        try:
            return PublishJob.from_dict(json.loads(row["data"]))
        except Exception:
            return None

    def has_local_preferred_discovered_job(self) -> bool:
        """Return ``True`` when at least one discovered job was handed off to the local VPS enricher."""
        now_iso = utc_now_iso()
        rows = self.fetch_all(
            """
            SELECT j.data FROM jobs j
            LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
            WHERE (
                (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
            )
              AND c.tracklist_id IS NULL
            ORDER BY j.queue_order ASC, j.created_at ASC
            LIMIT 30
            """,
            (now_iso, now_iso),
        )
        for row in rows:
            try:
                job = PublishJob.from_dict(json.loads(row["data"]))
            except Exception:
                continue
            if job.enrich_prefer_local:
                return True
        return False

    def has_eligible_discovered_job(
        self,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
    ) -> bool:
        """Return ``True`` if at least one job would currently be leased by ``lease_jobs_for_enrich``."""
        now_iso = utc_now_iso()
        head_window_ids: set[str] | None = None
        if max_ahead is not None and int(max_ahead) > 0:
            placeholders = ",".join("?" for _ in _UNFINISHED_STATUSES)
            head_rows = self.fetch_all(
                f"""
                SELECT id FROM jobs
                WHERE status IN ({placeholders})
                ORDER BY queue_order ASC, created_at ASC
                LIMIT ?
                """,
                (*_UNFINISHED_STATUSES, int(max_ahead)),
            )
            head_window_ids = {str(r["id"]) for r in head_rows}
            if not head_window_ids:
                return False

        rows = self.fetch_all(
            """
            SELECT j.id, j.data FROM jobs j
            LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
            WHERE (
                (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
            )
              AND c.tracklist_id IS NULL
            ORDER BY j.queue_order ASC, j.created_at ASC
            """,
            (now_iso, now_iso),
        )
        for row in rows:
            if head_window_ids is not None and str(row["id"]) not in head_window_ids:
                continue
            try:
                job = PublishJob.from_dict(json.loads(row["data"]))
            except Exception:
                continue
            if prefer_local_only and not job.enrich_prefer_local:
                continue
            if not include_local_preferred and job.enrich_prefer_local:
                continue
            return True
        return False

    def lease_jobs_for_enrich(
        self,
        limit: int = 8,
        lease_seconds: int = 900,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
    ) -> list[PublishJob]:
        """Atomically lease the earliest ``discovered`` (or expired ``scraping``) jobs.

        Used by Worker 2 (stateless GitHub Actions Enricher or local enricher) so
        parallel runs never scrape the same tracklist twice.

        Args:
            limit: Maximum number of jobs to lease in this call.
            lease_seconds: Lease TTL in seconds.
            include_local_preferred: When ``False``, skip jobs handed off to local VPS
                after repeated anti-bot blocks on GHA.
            prefer_local_only: When ``True``, lease only jobs marked ``enrich_prefer_local``.
            max_ahead: When set, never lease jobs beyond the first *max_ahead* unfinished
                jobs from the head of the queue (head-of-line window).
        """
        cap = max(1, min(30, int(limit)))
        now_iso = utc_now_iso()
        lease_iso = iso_after_seconds(max(60, int(lease_seconds)))
        leased: list[PublishJob] = []
        with self.ctx.lock:
            head_window_ids: set[str] | None = None
            if max_ahead is not None and int(max_ahead) > 0:
                placeholders = ",".join("?" for _ in _UNFINISHED_STATUSES)
                head_rows = self.ctx.conn.execute(
                    f"""
                    SELECT id FROM jobs
                    WHERE status IN ({placeholders})
                    ORDER BY queue_order ASC, created_at ASC
                    LIMIT ?
                    """,
                    (*_UNFINISHED_STATUSES, int(max_ahead)),
                ).fetchall()
                head_window_ids = {str(r["id"]) for r in head_rows}
                if not head_window_ids:
                    return []

            rows = self.ctx.conn.execute(
                """
                SELECT j.id, j.data FROM jobs j
                LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
                WHERE (
                    (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                    OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
                )
                  AND c.tracklist_id IS NULL
                ORDER BY j.queue_order ASC, j.created_at ASC
                """,
                (now_iso, now_iso),
            ).fetchall()
            candidates: list[PublishJob] = []
            for row in rows:
                if head_window_ids is not None and str(row["id"]) not in head_window_ids:
                    continue
                try:
                    job = PublishJob.from_dict(json.loads(row["data"]))
                except Exception:
                    continue
                if prefer_local_only and not job.enrich_prefer_local:
                    continue
                if not include_local_preferred and job.enrich_prefer_local:
                    continue
                candidates.append(job)

            if include_local_preferred and not prefer_local_only:
                candidates.sort(key=lambda j: (0 if j.enrich_prefer_local else 1, int(j.queue_order or 0)))

            for job in candidates[:cap]:
                job.status = "scraping"
                job.lease_until = lease_iso
                job.next_retry_at = None
                job.progress_text = "Парсится страница (треклист, таймкоды, медиассылки)..."
                job.updated_at = now_iso
                payload = json.dumps(job.to_dict(), ensure_ascii=False)
                self.ctx.conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, lease_until = ?, next_retry_at = NULL, data = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (job.status, lease_iso, payload, now_iso, job.id),
                )
                leased.append(job)
            self.ctx.conn.commit()
        return leased

    def release_enrich_lease(
        self,
        job_id: str,
        progress_text: str,
        error: str | None = None,
        retry_after_seconds: int = 0,
        increment_retry: bool = False,
    ) -> PublishJob | None:
        """Return a leased ``scraping`` job back to ``discovered`` without changing order."""
        job = self.get_job(job_id)
        if not job:
            return None
        job.status = "discovered"
        job.lease_until = None
        job.progress_text = progress_text
        if error is not None:
            job.error = error
        if increment_retry:
            job.retry_count = int(job.retry_count or 0) + 1
        job.next_retry_at = iso_after_seconds(retry_after_seconds) if retry_after_seconds > 0 else None
        job.updated_at = utc_now_iso()
        self.save_job(job)
        return job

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
        """Transition a job to ``ready`` after details have been saved in ``tracklist_cache``."""
        job = self.get_job(job_id)
        if not job:
            return None
        job.status = "ready"
        job.lease_until = None
        job.next_retry_at = None
        job.error = None
        if title:
            job.title = title
        if performer:
            job.performer = performer
        if artwork_url:
            job.artwork_url = artwork_url
        job.track_count = int(track_count or 0)
        job.progress_text = progress_text
        job.updated_at = utc_now_iso()
        self.save_job(job)
        return job

    def queue_stats(self) -> dict[str, int]:
        """Return counts of pipeline stages for API and UI summaries."""
        rows = self.fetch_all("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status")
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        discovered = counts.get("discovered", 0)
        ready = counts.get("ready", 0)
        queued = counts.get("queued", 0)
        return {
            "discovered": discovered,
            "ready": ready,
            "pending": discovered + ready + queued,
            "active": sum(counts.get(s, 0) for s in _ACTIVE_STATUSES),
            "completed": counts.get("completed", 0),
            "failed": counts.get("failed", 0),
        }

    def load_jobs(self, limit: int = 100) -> list[PublishJob]:
        """List jobs ordered with active first, waiting in direct order, then finished."""
        rows = self.fetch_all(
            """
            SELECT data FROM jobs
            ORDER BY
              CASE WHEN status IN ('scraping','downloading','transcoding','uploading') THEN 0
                   WHEN status IN ('discovered','ready','queued') THEN 1
                   ELSE 2 END ASC,
              CASE WHEN status IN ('discovered','ready','queued') THEN queue_order ELSE -queue_order END ASC,
              created_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        out: list[PublishJob] = []
        for row in rows:
            try:
                out.append(PublishJob.from_dict(json.loads(row["data"])))
            except Exception:
                continue
        return out

    def get_job(self, job_id: str) -> PublishJob | None:
        """Fetch a single job by ID, or ``None`` if absent."""
        return self.get_json_model("jobs", "id", job_id, PublishJob.from_dict)

    def save_job(self, job: PublishJob) -> None:
        """Upsert a job and prune finished history beyond the latest 120 records."""
        if job.queue_order <= 0:
            job.queue_order = self.next_queue_order()
        payload = json.dumps(job.to_dict(), ensure_ascii=False)
        with self.ctx.lock:
            self.ctx.conn.execute(
                """
                INSERT OR REPLACE INTO jobs
                (id, tracklist_id, status, queue_order, batch_id, retry_count, max_retries, next_retry_at, lease_until, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.id,
                    job.tracklist_id,
                    job.status,
                    int(job.queue_order),
                    job.batch_id,
                    int(job.retry_count),
                    int(job.max_retries),
                    job.next_retry_at,
                    job.lease_until,
                    payload,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self.ctx.conn.execute(
                """
                DELETE FROM jobs
                WHERE id IN (
                  SELECT id FROM jobs
                  WHERE status IN ('completed', 'failed')
                  ORDER BY updated_at DESC
                  LIMIT -1 OFFSET 120
                )
                """
            )
            self.ctx.conn.commit()

    def delete_job(self, job_id: str) -> None:
        """Delete a job record by ID."""
        self.delete_by_key("jobs", "id", job_id)

    def clear_finished_jobs(self) -> None:
        """Remove all ``completed`` and ``failed`` jobs while preserving active/queued items."""
        self.execute_commit("DELETE FROM jobs WHERE status IN ('completed', 'failed')")

    def requeue_interrupted_jobs(self) -> int:
        """Restore active jobs left behind after a crash/restart without changing order."""
        rows = self.fetch_all(
            "SELECT data FROM jobs WHERE status IN (?,?,?,?)", _ACTIVE_STATUSES
        )
        count = 0
        for row in rows:
            try:
                job = PublishJob.from_dict(json.loads(row["data"]))
            except Exception:
                continue
            prev_status = job.status
            job.lease_until = None
            job.next_retry_at = None
            if prev_status == "scraping":
                job.status = "discovered"
                job.progress_text = "Возвращено к парсингу после перезапуска сервиса"
            else:
                job.status = "ready"
                job.progress_text = "Возвращено к загрузке после перезапуска сервиса"
            job.updated_at = utc_now_iso()
            self.save_job(job)
            count += 1
        return count