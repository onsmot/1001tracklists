"""Repository for the strict Last Added 3-stage SQLite job pipeline."""

from __future__ import annotations

import json
import logging

from backend.core import PublishJob, iso_after_seconds, utc_now_iso

from .base import BaseRepository

logger = logging.getLogger("storage.jobs")

_ACTIVE_STATUSES = ("scraping", "downloading", "transcoding", "uploading")
_WAITING_STATUSES = ("discovered", "queued", "ready")
_UNFINISHED_STATUSES = (*_WAITING_STATUSES, *_ACTIVE_STATUSES)
_UNFINISHED_PLACEHOLDERS = ",".join("?" for _ in _UNFINISHED_STATUSES)
_ACTIVE_PLACEHOLDERS = ",".join("?" for _ in _ACTIVE_STATUSES)
_WAITING_PLACEHOLDERS = ",".join("?" for _ in _WAITING_STATUSES)


def _parse_job_row(row: object) -> PublishJob | None:
    """Decode a JSON-encoded ``jobs.data`` SQLite row into a :class:`PublishJob`."""
    if not row:
        return None
    try:
        return PublishJob.from_dict(json.loads(row["data"]))  # type: ignore[index]
    except Exception as exc:
        try:
            job_id = row["id"]  # type: ignore[index]
        except Exception:
            job_id = "unknown"
        logger.warning("Skipping corrupt jobs row %s: %s", job_id, exc)
        return None


class JobsRepository(BaseRepository):
    """Manages strictly ordered :class:`PublishJob` records without Redis or Celery.

    Lifecycle:
        ``discovered`` -> ``scraping`` (leased) -> ``ready`` -> ``downloading`` ->
        ``transcoding`` -> ``uploading`` -> ``completed`` (or ``failed``).

    Legacy ``queued`` jobs remain fully supported for backwards compatibility.
    """

    def _head_window_ids(self, max_ahead: int | None) -> set[str] | None:
        """Return IDs of the earliest *max_ahead* unfinished jobs, or ``None`` if unbounded."""
        if max_ahead is None or int(max_ahead) <= 0:
            return None
        head_rows = self.fetch_all(
            f"""
            SELECT id FROM jobs
            WHERE status IN ({_UNFINISHED_PLACEHOLDERS})
            ORDER BY queue_order ASC, created_at ASC
            LIMIT ?
            """,
            (*_UNFINISHED_STATUSES, int(max_ahead)),
        )
        return {str(r["id"]) for r in head_rows}

    def _query_enrich_candidates(
        self,
        now_iso: str,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
        limit: int | None = None,
    ) -> list[PublishJob]:
        """Query and filter ``discovered`` / expired ``scraping`` jobs lacking cache entries."""
        head_window_ids = self._head_window_ids(max_ahead)
        if head_window_ids is not None and not head_window_ids:
            return []

        # Skip rows already present in tracklist_cache, and allow reclaiming expired
        # scraping leases so crashed enricher workers cannot permanently stall the queue.
        sql = """
            SELECT j.id, j.data FROM jobs j
            LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
            WHERE (
                (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
            )
              AND c.tracklist_id IS NULL
            ORDER BY j.queue_order ASC, j.created_at ASC
        """
        params: tuple[object, ...] = (now_iso, now_iso)
        if limit is not None and int(limit) > 0:
            sql += "\n            LIMIT ?"
            params = (*params, int(limit))

        candidates: list[PublishJob] = []
        for row in self.fetch_all(sql, params):
            if head_window_ids is not None and str(row["id"]) not in head_window_ids:
                continue
            job = _parse_job_row(row)
            if job is None:
                continue
            if prefer_local_only and not job.enrich_prefer_local:
                continue
            if not include_local_preferred and job.enrich_prefer_local:
                continue
            if job.status == "scraping":
                logger.warning(
                    "Reclaiming expired scraping lease job=%s tracklist=%s lease_until=%s",
                    job.id,
                    job.tracklist_id,
                    job.lease_until or "none",
                )
            candidates.append(job)
        return candidates

    def next_queue_order(self) -> int:
        """Return the next monotonic ``queue_order`` preserving chronological order."""
        row = self.fetch_one(
            "SELECT COALESCE(MAX(queue_order), 0) AS max_ord FROM jobs"
        )
        return int(row["max_ord"] or 0) + 1 if row else 1

    def get_head_unfinished_job(self) -> PublishJob | None:
        """Return the lowest ``queue_order`` job that is not yet completed or failed."""
        row = self.fetch_one(
            f"""
            SELECT data FROM jobs
            WHERE status IN ({_UNFINISHED_PLACEHOLDERS})
            ORDER BY queue_order ASC, created_at ASC
            LIMIT 1
            """,
            _UNFINISHED_STATUSES,
        )
        return _parse_job_row(row)

    def get_next_runnable_job(
        self, strict_head_of_line: bool = True
    ) -> PublishJob | None:
        """Return the next job ready for the Publisher (Worker 3).

        When *strict_head_of_line* is ``True`` (default), later jobs never overtake
        an earlier unfinished job that is still ``discovered``, ``scraping``, or
        waiting on a short retry backoff.
        """
        now_iso = utc_now_iso()
        if strict_head_of_line:
            # Inspect only the earliest unfinished job; if it is still waiting on enrich
            # or retry backoff, later ready jobs must wait to preserve strict order.
            head = self.get_head_unfinished_job()
            if not head or head.status not in ("ready", "queued"):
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
        return _parse_job_row(row)

    def find_active_job_by_tracklist(self, tracklist_id: str) -> PublishJob | None:
        """Return the first unfinished job matching *tracklist_id* via ``idx_jobs_tracklist_id``."""
        tid = (tracklist_id or "").strip()
        if not tid:
            return None
        row = self.fetch_one(
            """
            SELECT data FROM jobs
            WHERE tracklist_id = ? AND status NOT IN ('completed', 'failed')
            LIMIT 1
            """,
            (tid,),
        )
        return _parse_job_row(row)

    def has_local_preferred_discovered_job(self) -> bool:
        """Return ``True`` when at least one discovered job was handed off to the local VPS enricher."""
        now_iso = utc_now_iso()
        row = self.fetch_one(
            """
            SELECT 1 FROM jobs j
            LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
            WHERE (
                (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
            )
              AND c.tracklist_id IS NULL
              AND json_extract(j.data, '$.enrichPreferLocal') = 1
            LIMIT 1
            """,
            (now_iso, now_iso),
        )
        return row is not None

    def has_eligible_discovered_job(
        self,
        *,
        include_local_preferred: bool = True,
        prefer_local_only: bool = False,
        max_ahead: int | None = None,
    ) -> bool:
        """Return ``True`` if at least one job would currently be leased by ``lease_jobs_for_enrich``."""
        now_iso = utc_now_iso()
        head_window_ids = self._head_window_ids(max_ahead)
        if head_window_ids is not None and not head_window_ids:
            return False
        where_extra = ""
        params: list[object] = [now_iso, now_iso]
        if prefer_local_only:
            where_extra += " AND json_extract(j.data, '$.enrichPreferLocal') = 1"
        elif not include_local_preferred:
            where_extra += " AND COALESCE(json_extract(j.data, '$.enrichPreferLocal'), 0) != 1"
        if head_window_ids is not None:
            ph = ",".join("?" for _ in head_window_ids)
            where_extra += f" AND j.id IN ({ph})"
            params.extend(head_window_ids)
        row = self.fetch_one(
            f"""
            SELECT 1 FROM jobs j
            LEFT JOIN tracklist_cache c ON c.tracklist_id = j.tracklist_id
            WHERE (
                (j.status = 'discovered' AND (j.next_retry_at IS NULL OR j.next_retry_at <= ?))
                OR (j.status = 'scraping' AND (j.lease_until IS NULL OR j.lease_until <= ?))
            )
              AND c.tracklist_id IS NULL
              {where_extra}
            LIMIT 1
            """,
            tuple(params),
        )
        return row is not None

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
        # Hold the DB lock across query + lease updates so concurrent callers cannot
        # lease the same job twice.
        with self.ctx.lock:
            candidates = self._query_enrich_candidates(
                now_iso,
                include_local_preferred=include_local_preferred,
                prefer_local_only=prefer_local_only,
                max_ahead=max_ahead,
            )
            if include_local_preferred and not prefer_local_only:
                # Prioritize jobs already handed off from GHA before newer unattempted ones.
                candidates.sort(
                    key=lambda j: (
                        0 if j.enrich_prefer_local else 1,
                        int(j.queue_order or 0),
                    )
                )

            for job in candidates[:cap]:
                job.status = "scraping"
                job.lease_until = lease_iso
                job.next_retry_at = None
                job.progress_text = (
                    "Парсится страница (треклист, таймкоды, медиассылки)..."
                )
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
            self.ctx.commit_if_outer()
        return leased

    def release_enrich_lease(
        self,
        job_id: str,
        progress_text: str,
        error: str | None = None,
        retry_after_seconds: int = 0,
        increment_retry: bool = False,
        *,
        job: PublishJob | None = None,
    ) -> PublishJob | None:
        """Return a leased ``scraping`` job back to ``discovered`` without changing order."""
        target = job if job is not None else self.get_job(job_id)
        if not target:
            return None
        target.status = "discovered"
        target.lease_until = None
        target.progress_text = progress_text
        if error is not None:
            target.error = error
        if increment_retry:
            target.retry_count = int(target.retry_count or 0) + 1
        target.next_retry_at = (
            iso_after_seconds(retry_after_seconds) if retry_after_seconds > 0 else None
        )
        target.updated_at = utc_now_iso()
        self.save_job(target)
        return target

    def mark_job_ready(
        self,
        job_id: str,
        *,
        title: str = "",
        performer: str = "",
        artwork_url: str = "",
        track_count: int = 0,
        progress_text: str = "Готов к загрузке (детали и ссылки собраны)",
        job: PublishJob | None = None,
    ) -> PublishJob | None:
        """Transition a job to ``ready`` after details have been saved in ``tracklist_cache``."""
        target = job if job is not None else self.get_job(job_id)
        if not target:
            return None
        target.status = "ready"
        target.lease_until = None
        target.next_retry_at = None
        target.error = None
        target.enrich_rate_limit_hits = 0
        target.enrich_prefer_local = False
        if title:
            target.title = title
        if performer:
            target.performer = performer
        if artwork_url:
            target.artwork_url = artwork_url
        target.track_count = int(track_count or 0)
        target.progress_text = progress_text
        target.updated_at = utc_now_iso()
        self.save_job(target)
        return target

    def queue_stats(self) -> dict[str, int]:
        """Return counts of pipeline stages for API and UI summaries."""
        rows = self.fetch_all(
            "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
        )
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
            f"""
            SELECT data FROM jobs
            ORDER BY
              CASE WHEN status IN ({_ACTIVE_PLACEHOLDERS}) THEN 0
                   WHEN status IN ({_WAITING_PLACEHOLDERS}) THEN 1
                   ELSE 2 END ASC,
              CASE WHEN status IN ({_WAITING_PLACEHOLDERS}) THEN queue_order ELSE -queue_order END ASC,
              created_at DESC
            LIMIT ?
            """,
            (*_ACTIVE_STATUSES, *_WAITING_STATUSES, *_WAITING_STATUSES, limit),
        )
        return [job for row in rows if (job := _parse_job_row(row)) is not None]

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
            if job.status in ("completed", "failed"):
                # Bound SQLite growth by retaining only the latest 120 finished jobs;
                # active and queued rows are never pruned.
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
            self.ctx.commit_if_outer()

    def delete_job(self, job_id: str) -> None:
        """Delete a job record by ID."""
        self.delete_by_key("jobs", "id", job_id)

    def clear_finished_jobs(self) -> None:
        """Remove all ``completed`` and ``failed`` jobs while preserving active/queued items."""
        self.execute_commit("DELETE FROM jobs WHERE status IN ('completed', 'failed')")

    def requeue_interrupted_jobs(self) -> int:
        """Restore active jobs left behind after a crash/restart without changing order."""
        rows = self.fetch_all(
            f"SELECT data FROM jobs WHERE status IN ({_ACTIVE_PLACEHOLDERS})",
            _ACTIVE_STATUSES,
        )
        count = 0
        for row in rows:
            job = _parse_job_row(row)
            if job is None:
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
