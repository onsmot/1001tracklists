"""Repository for the durable direct-order SQLite job queue."""

from __future__ import annotations

import json

from ..models import PublishJob
from ..utils import utc_now_iso
from .base import BaseRepository

_ACTIVE_STATUSES = ("scraping", "downloading", "transcoding", "uploading")


class JobsRepository(BaseRepository):
    """Manages ordered :class:`PublishJob` records without Redis or Celery."""

    def next_queue_order(self) -> int:
        """Return the next monotonic ``queue_order`` preserving direct site order."""
        row = self.fetch_one("SELECT COALESCE(MAX(queue_order), 0) AS max_ord FROM jobs")
        return int(row["max_ord"] or 0) + 1 if row else 1

    def get_next_runnable_job(self) -> PublishJob | None:
        """Return the lowest ``queue_order`` queued job whose retry backoff has elapsed."""
        row = self.fetch_one(
            """
            SELECT data FROM jobs
            WHERE status = 'queued'
              AND (next_retry_at IS NULL OR next_retry_at <= ?)
            ORDER BY queue_order ASC, created_at ASC
            LIMIT 1
            """,
            (utc_now_iso(),),
        )
        if not row:
            return None
        try:
            return PublishJob.from_dict(json.loads(row["data"]))
        except Exception:
            return None

    def queue_stats(self) -> dict[str, int]:
        """Return counts of ``pending``, ``active``, ``completed``, and ``failed`` jobs."""
        rows = self.fetch_all("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status")
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        return {
            "pending": counts.get("queued", 0),
            "active": sum(counts.get(s, 0) for s in _ACTIVE_STATUSES),
            "completed": counts.get("completed", 0),
            "failed": counts.get("failed", 0),
        }

    def load_jobs(self, limit: int = 100) -> list[PublishJob]:
        """List jobs ordered with active first, queued in direct order, then finished."""
        rows = self.fetch_all(
            """
            SELECT data FROM jobs
            ORDER BY
              CASE WHEN status IN ('scraping','downloading','transcoding','uploading') THEN 0
                   WHEN status = 'queued' THEN 1
                   ELSE 2 END ASC,
              CASE WHEN status = 'queued' THEN queue_order ELSE -queue_order END ASC,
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
                (id, tracklist_id, status, queue_order, batch_id, retry_count, max_retries, next_retry_at, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        """Return any jobs left in active states after a crash/restart back to ``queued``."""
        rows = self.fetch_all(
            "SELECT data FROM jobs WHERE status IN (?,?,?,?)", _ACTIVE_STATUSES
        )
        count = 0
        for row in rows:
            try:
                job = PublishJob.from_dict(json.loads(row["data"]))
            except Exception:
                continue
            job.status = "queued"
            job.progress_text = "Возвращено в очередь после перезапуска сервиса"
            job.next_retry_at = None
            job.updated_at = utc_now_iso()
            self.save_job(job)
            count += 1
        return count
