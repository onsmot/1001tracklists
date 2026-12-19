"""LocalStore: persistent SQLite WAL database for single-VPS SetCast deployment."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import (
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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalize_chat_key(chat_id: str | int) -> str:
    s = str(chat_id or "").strip()
    if s.startswith("-100"):
        return s[4:]
    if s.startswith("-"):
        return s[1:]
    if s.startswith("@"):
        return s[1:]
    return s


class LocalStore:
    """Thread-safe persistent SQLite store (WAL mode) with ordered durable job queue,
    Telegram forward cache, and cue-points storage for the future Telegram Mini App."""

    def __init__(self, data_dir: str | Path | None = None, db_path: str | Path | None = None) -> None:
        root_data = Path(data_dir) if data_dir is not None else Path.cwd() / "data"
        root_data.mkdir(parents=True, exist_ok=True)
        self.data_dir = root_data
        self.db_path = Path(db_path) if db_path is not None else root_data / "setcast.db"
        self.youtube_cookies_path = self.data_dir / "youtube-cookies.txt"
        self.mixcloud_cookies_path = self.data_dir / "mixcloud-cookies.txt"

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row

        self._init_schema()
        self._cleanup_ghost_history()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                PRAGMA synchronous = NORMAL;
                PRAGMA busy_timeout = 5000;
                PRAGMA foreign_keys = ON;

                CREATE TABLE IF NOT EXISTS settings (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS history (
                  tracklist_id TEXT PRIMARY KEY,
                  data TEXT NOT NULL,
                  published_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tracked_releases (
                  tracklist_id TEXT PRIMARY KEY,
                  data TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY,
                  tracklist_id TEXT NOT NULL,
                  status TEXT NOT NULL,
                  queue_order INTEGER NOT NULL DEFAULT 0,
                  batch_id TEXT,
                  retry_count INTEGER NOT NULL DEFAULT 0,
                  max_retries INTEGER NOT NULL DEFAULT 2,
                  next_retry_at TEXT,
                  data TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_tracklist_id ON jobs(tracklist_id);

                CREATE TABLE IF NOT EXISTS seen_tracklists (
                  tracklist_id TEXT PRIMARY KEY,
                  url TEXT NOT NULL,
                  title TEXT NOT NULL,
                  is_exclusive INTEGER NOT NULL DEFAULT 0,
                  status TEXT NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 1,
                  last_error TEXT,
                  first_seen_at TEXT NOT NULL,
                  last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_forwards (
                  forward_key TEXT PRIMARY KEY,
                  discussion_chat_id INTEGER NOT NULL,
                  discussion_message_id INTEGER NOT NULL,
                  created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cue_points (
                  tracklist_id TEXT PRIMARY KEY,
                  tracks_json TEXT NOT NULL,
                  cue_status TEXT NOT NULL DEFAULT 'partial',
                  source TEXT NOT NULL DEFAULT 'manual',
                  audio_url TEXT,
                  updated_at TEXT NOT NULL,
                  updated_by TEXT
                );

                CREATE TABLE IF NOT EXISTS tracklist_cache (
                  tracklist_id TEXT PRIMARY KEY,
                  url TEXT NOT NULL,
                  data TEXT NOT NULL,
                  fetched_at TEXT NOT NULL
                );
                """
            )
            # Safe schema migration for pre-existing setcast.db files
            existing_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            migrations = [
                ("queue_order", "ALTER TABLE jobs ADD COLUMN queue_order INTEGER NOT NULL DEFAULT 0"),
                ("batch_id", "ALTER TABLE jobs ADD COLUMN batch_id TEXT"),
                ("retry_count", "ALTER TABLE jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"),
                ("max_retries", "ALTER TABLE jobs ADD COLUMN max_retries INTEGER NOT NULL DEFAULT 2"),
                ("next_retry_at", "ALTER TABLE jobs ADD COLUMN next_retry_at TEXT"),
            ]
            for col_name, ddl in migrations:
                if col_name not in existing_cols:
                    self._conn.execute(ddl)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_queue ON jobs(status, queue_order ASC)"
            )
            self._conn.commit()

    def _cleanup_ghost_history(self) -> None:
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT tracklist_id, data, published_at FROM history"
                ).fetchall()
                for row in rows:
                    try:
                        parsed = json.loads(row["data"])
                    except Exception:
                        continue
                    has_tg = bool(
                        (parsed.get("telegramMessageId") or 0) > 0
                        or (parsed.get("telegramPhotoMessageId") or 0) > 0
                        or (parsed.get("telegramAudioMessageId") or 0) > 0
                    )
                    if not has_tg:
                        tid = row["tracklist_id"]
                        self._conn.execute("DELETE FROM history WHERE tracklist_id = ?", (tid,))
                        self._conn.execute("DELETE FROM tracked_releases WHERE tracklist_id = ?", (tid,))
                        self._conn.execute("DELETE FROM seen_tracklists WHERE tracklist_id = ?", (tid,))
                        continue
                    now = row["published_at"] or utc_now_iso()
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO seen_tracklists
                        (tracklist_id, url, title, is_exclusive, status, attempts, last_error, first_seen_at, last_seen_at)
                        VALUES (?, ?, ?, 0, 'published', 1, NULL, ?, ?)
                        """,
                        (
                            row["tracklist_id"],
                            parsed.get("tracklistUrl") or "",
                            parsed.get("title") or row["tracklist_id"],
                            now,
                            now,
                        ),
                    )
                self._conn.commit()
            except Exception:
                pass

    # --- Admin Auth Hash (used only when ADMIN_SECRET env var is unset) ---

    def get_admin_password_hash(self) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'admin_auth_hash'"
            ).fetchone()
        return str(row["value"]) if row and row["value"] else None

    def set_admin_password_hash(self, hashed: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('admin_auth_hash', ?)",
                (hashed,),
            )
            self._conn.commit()

    # --- Settings & State ---

    def get_settings(self) -> AppSettings:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'app_settings'"
            ).fetchone()
        if not row:
            return AppSettings()
        try:
            return AppSettings.from_dict(json.loads(row["value"]))
        except Exception:
            return AppSettings()

    def save_settings(self, settings: AppSettings) -> None:
        payload = settings.to_dict()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('app_settings', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self._conn.commit()

    def get_auto_poll_state(self) -> AutoPollState:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'autopoll_state'"
            ).fetchone()
        if not row:
            return AutoPollState()
        try:
            return AutoPollState.from_dict(json.loads(row["value"]))
        except Exception:
            return AutoPollState()

    def save_auto_poll_state(self, state: AutoPollState) -> None:
        payload = state.to_dict()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('autopoll_state', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self._conn.commit()

    # --- Feed Cache ---

    def save_feed_cache(self, items: list[TracklistSummary], source: str = "vps") -> dict[str, Any]:
        payload = {
            "updatedAt": utc_now_iso(),
            "source": source,
            "items": [it.to_dict() for it in items[:80]],
        }
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('feed_cache', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self._conn.commit()
        return payload

    def get_feed_cache(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'feed_cache'"
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["value"])
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    # --- Cookies ---

    @staticmethod
    def _parse_cookies_env(env_name: str) -> CookiesPayload | None:
        raw = (os.environ.get(env_name) or "").strip()
        if not raw:
            return None
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        lines = []
        for line in normalized.split("\n"):
            t = line.strip()
            if not t:
                continue
            if t.startswith("#HttpOnly_") and len(t.split("\t")) >= 6:
                lines.append(t)
            elif not t.startswith("#") and "\t" in t:
                lines.append(t)
        final_text = normalized + "\n" if normalized.startswith("#") else f"# Netscape HTTP Cookie File\n{normalized}\n"
        return CookiesPayload(content=final_text, line_count=len(lines) or len(normalized.split("\n")))

    def get_youtube_cookies(self) -> CookiesPayload | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'youtube_cookies'"
            ).fetchone()
        if row:
            try:
                parsed = CookiesPayload.from_dict(json.loads(row["value"]))
                if parsed:
                    return parsed
            except Exception:
                pass
        return self._parse_cookies_env("YOUTUBE_COOKIES")

    def save_youtube_cookies(self, payload: CookiesPayload | None) -> None:
        with self._lock:
            if payload is None:
                self._conn.execute("DELETE FROM settings WHERE key = 'youtube_cookies'")
                self.youtube_cookies_path.unlink(missing_ok=True)
            else:
                self._conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('youtube_cookies', ?)",
                    (json.dumps(payload.to_dict(), ensure_ascii=False),),
                )
            self._conn.commit()
        if payload is not None:
            self._sync_cookie_file(payload, self.youtube_cookies_path)

    def get_mixcloud_cookies(self) -> CookiesPayload | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'mixcloud_cookies'"
            ).fetchone()
        if row:
            try:
                parsed = CookiesPayload.from_dict(json.loads(row["value"]))
                if parsed:
                    return parsed
            except Exception:
                pass
        return self._parse_cookies_env("MIXCLOUD_COOKIES")

    def save_mixcloud_cookies(self, payload: CookiesPayload | None) -> None:
        with self._lock:
            if payload is None:
                self._conn.execute("DELETE FROM settings WHERE key = 'mixcloud_cookies'")
                self.mixcloud_cookies_path.unlink(missing_ok=True)
            else:
                self._conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('mixcloud_cookies', ?)",
                    (json.dumps(payload.to_dict(), ensure_ascii=False),),
                )
            self._conn.commit()
        if payload is not None:
            self._sync_cookie_file(payload, self.mixcloud_cookies_path)

    def _sync_cookie_file(self, payload: CookiesPayload | None, target_path: Path) -> str | None:
        if not payload or not payload.content:
            return None
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            current = target_path.read_text(encoding="utf-8") if target_path.exists() else None
            if current != payload.content:
                target_path.write_text(payload.content, encoding="utf-8")
                os.chmod(target_path, 0o600)
            return str(target_path)
        except Exception:
            return None

    def get_youtube_cookies_path(self) -> str | None:
        return self._sync_cookie_file(self.get_youtube_cookies(), self.youtube_cookies_path)

    def get_mixcloud_cookies_path(self) -> str | None:
        return self._sync_cookie_file(self.get_mixcloud_cookies(), self.mixcloud_cookies_path)

    # --- MTProto & Telegram Credentials ---

    def get_telegram_credentials(self) -> tuple[str, str]:
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        channel_id = (os.environ.get("TELEGRAM_CHANNEL_ID") or "").strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'telegram_channel_override'"
            ).fetchone()
        if row and row["value"]:
            channel_id = str(row["value"]).strip()
        return token, channel_id

    def set_telegram_channel_id(self, channel_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('telegram_channel_override', ?)",
                (channel_id.strip(),),
            )
            self._conn.commit()

    def get_mtproto_credentials(self) -> dict[str, Any] | None:
        raw_api_id = (os.environ.get("TELEGRAM_API_ID") or "").strip()
        api_hash = (os.environ.get("TELEGRAM_API_HASH") or "").strip()
        session = (os.environ.get("TELEGRAM_MTPROTO_SESSION") or "").strip()
        try:
            api_id = int(raw_api_id) if raw_api_id else 0
        except ValueError:
            api_id = 0

        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'mtproto_config'"
            ).fetchone()
        if row:
            try:
                cfg = json.loads(row["value"])
                api_id = int(cfg.get("apiId") or api_id)
                api_hash = str(cfg.get("apiHash") or api_hash)
                session = str(cfg.get("sessionString") or session)
            except Exception:
                pass

        if api_id <= 0 or not api_hash:
            return None
        return {"api_id": api_id, "api_hash": api_hash, "session_string": session}

    def update_mtproto_session(self, session_string: str) -> None:
        if not session_string:
            return
        creds = self.get_mtproto_credentials()
        if not creds:
            return
        payload = {
            "apiId": creds["api_id"],
            "apiHash": creds["api_hash"],
            "sessionString": session_string,
        }
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('mtproto_config', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self._conn.commit()

    # --- Telegram Forwards (replaces Cloudflare D1 table) ---

    def save_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        discussion_chat_id: int,
        discussion_message_id: int,
    ) -> None:
        key = f"{_normalize_chat_key(channel_id)}:{int(channel_message_id)}"
        now_s = int(time.time())
        cutoff = now_s - 30 * 24 * 3600
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO telegram_forwards
                (forward_key, discussion_chat_id, discussion_message_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (key, int(discussion_chat_id), int(discussion_message_id), now_s),
            )
            self._conn.execute("DELETE FROM telegram_forwards WHERE created_at < ?", (cutoff,))
            self._conn.commit()

    def get_telegram_forward(
        self, channel_id: str | int, channel_message_id: int
    ) -> tuple[int, int] | None:
        key = f"{_normalize_chat_key(channel_id)}:{int(channel_message_id)}"
        with self._lock:
            row = self._conn.execute(
                """
                SELECT discussion_chat_id, discussion_message_id
                FROM telegram_forwards WHERE forward_key = ? LIMIT 1
                """,
                (key,),
            ).fetchone()
        if not row:
            return None
        return int(row["discussion_chat_id"]), int(row["discussion_message_id"])

    def resolve_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        timeout_s: float = 20.0,
    ) -> tuple[int, int] | None:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            found = self.get_telegram_forward(channel_id, channel_message_id)
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return None
            time.sleep(1.0)

    # --- History ---

    def load_history(self) -> list[PublishedRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM history ORDER BY published_at DESC"
            ).fetchall()
        records: list[PublishedRecord] = []
        for row in rows:
            try:
                records.append(PublishedRecord.from_dict(json.loads(row["data"])))
            except Exception:
                continue
        return records

    def get_history_record(self, tracklist_id: str) -> PublishedRecord | None:
        if not tracklist_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM history WHERE tracklist_id = ? LIMIT 1", (tracklist_id,)
            ).fetchone()
            if row:
                try:
                    return PublishedRecord.from_dict(json.loads(row["data"]))
                except Exception:
                    return None
            rows = self._conn.execute("SELECT data FROM history").fetchall()
        for r in rows:
            try:
                parsed = json.loads(r["data"])
                if parsed.get("id") == tracklist_id or parsed.get("tracklistId") == tracklist_id:
                    return PublishedRecord.from_dict(parsed)
            except Exception:
                continue
        return None

    def has_history_record(self, tracklist_id: str) -> bool:
        if not tracklist_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM history WHERE tracklist_id = ? LIMIT 1", (tracklist_id,)
            ).fetchone()
        return row is not None

    def save_history_record(self, record: PublishedRecord) -> None:
        payload = record.to_dict()
        pub_at = record.published_at or utc_now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
                (record.tracklist_id, json.dumps(payload, ensure_ascii=False), pub_at),
            )
            self._conn.commit()

    def update_history_record(self, tracklist_id: str, **patch: Any) -> PublishedRecord | None:
        record = self.get_history_record(tracklist_id)
        if not record:
            return None
        data = record.to_dict()
        for k, v in patch.items():
            data[k] = v
        data["updatedAt"] = utc_now_iso()
        updated = PublishedRecord.from_dict(data)
        self.save_history_record(updated)
        return updated

    def delete_history_record(self, tracklist_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history WHERE tracklist_id = ?", (tracklist_id,))
            self._conn.execute("DELETE FROM tracked_releases WHERE tracklist_id = ?", (tracklist_id,))
            self._conn.execute("DELETE FROM seen_tracklists WHERE tracklist_id = ?", (tracklist_id,))
            self._conn.commit()

    def clear_history(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history")
            self._conn.execute("DELETE FROM tracked_releases")
            self._conn.execute("DELETE FROM seen_tracklists")
            self._conn.commit()

    # --- Ordered Durable Job Queue (NO Redis / NO Celery needed) ---

    def next_queue_order(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(queue_order), 0) AS max_ord FROM jobs"
            ).fetchone()
        return int(row["max_ord"] or 0) + 1 if row else 1

    def get_next_runnable_job(self) -> PublishJob | None:
        now_iso = utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT data FROM jobs
                WHERE status = 'queued'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY queue_order ASC, created_at ASC
                LIMIT 1
                """,
                (now_iso,),
            ).fetchone()
        if not row:
            return None
        try:
            return PublishJob.from_dict(json.loads(row["data"]))
        except Exception:
            return None

    def queue_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
            ).fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        active = sum(
            counts.get(s, 0) for s in ("scraping", "downloading", "transcoding", "uploading")
        )
        return {
            "pending": counts.get("queued", 0),
            "active": active,
            "completed": counts.get("completed", 0),
            "failed": counts.get("failed", 0),
        }

    def load_jobs(self, limit: int = 100) -> list[PublishJob]:
        with self._lock:
            rows = self._conn.execute(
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
            ).fetchall()
        jobs: list[PublishJob] = []
        for row in rows:
            try:
                jobs.append(PublishJob.from_dict(json.loads(row["data"])))
            except Exception:
                continue
        return jobs

    def get_job(self, job_id: str) -> PublishJob | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM jobs WHERE id = ? LIMIT 1", (job_id,)).fetchone()
        if not row:
            return None
        try:
            return PublishJob.from_dict(json.loads(row["data"]))
        except Exception:
            return None

    def save_job(self, job: PublishJob) -> None:
        if job.queue_order <= 0:
            job.queue_order = self.next_queue_order()
        payload = job.to_dict()
        with self._lock:
            self._conn.execute(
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
                    json.dumps(payload, ensure_ascii=False),
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._conn.execute(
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
            self._conn.commit()

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._conn.commit()

    def clear_finished_jobs(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM jobs WHERE status IN ('completed', 'failed')")
            self._conn.commit()

    def requeue_interrupted_jobs(self) -> int:
        active = ("scraping", "downloading", "transcoding", "uploading")
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM jobs WHERE status IN (?,?,?,?)", active
            ).fetchall()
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

    # --- Seen tracklists ---

    def is_tracklist_seen_or_handled(self, tracklist_id: str) -> bool:
        if not tracklist_id:
            return False
        if self.has_history_record(tracklist_id):
            return True
        with self._lock:
            seen_row = self._conn.execute(
                "SELECT 1 FROM seen_tracklists WHERE tracklist_id = ? AND status = 'published' LIMIT 1",
                (tracklist_id,),
            ).fetchone()
            if seen_row:
                return True
            job_row = self._conn.execute(
                "SELECT 1 FROM jobs WHERE tracklist_id = ? AND status != 'failed' LIMIT 1",
                (tracklist_id,),
            ).fetchone()
        return job_row is not None

    def mark_tracklist_seen(
        self,
        tracklist_id: str,
        url: str,
        title: str,
        status: str,
        is_exclusive: bool = False,
        last_error: str | None = None,
    ) -> None:
        if not tracklist_id:
            return
        now = utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT attempts, first_seen_at, is_exclusive FROM seen_tracklists WHERE tracklist_id = ?",
                (tracklist_id,),
            ).fetchone()
            attempts = (int(existing["attempts"]) + (1 if status == "queued" else 0)) if existing else 1
            first_seen_at = existing["first_seen_at"] if existing else now
            excl_val = 1 if ((existing and existing["is_exclusive"]) or is_exclusive) else 0
            self._conn.execute(
                """
                INSERT OR REPLACE INTO seen_tracklists
                (tracklist_id, url, title, is_exclusive, status, attempts, last_error, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tracklist_id, url, title, excl_val, status, attempts, last_error, first_seen_at, now),
            )
            self._conn.commit()

    # --- Tracked releases ---

    def get_tracked_releases(self) -> list[TrackedRelease]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM tracked_releases ORDER BY updated_at ASC"
            ).fetchall()
        res: list[TrackedRelease] = []
        for row in rows:
            try:
                res.append(TrackedRelease.from_dict(json.loads(row["data"])))
            except Exception:
                continue
        return res

    def save_tracked_release(self, release: TrackedRelease) -> None:
        now = utc_now_iso()
        if not release.created_at:
            release.created_at = now
        release.updated_at = now
        payload = release.to_dict()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO tracked_releases (tracklist_id, data, updated_at) VALUES (?, ?, ?)",
                (release.tracklist_id, json.dumps(payload, ensure_ascii=False), now),
            )
            self._conn.commit()

    def remove_tracked_release(self, tracklist_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM tracked_releases WHERE tracklist_id = ?", (tracklist_id,))
            self._conn.commit()

    # --- Cue Points (for future Telegram Mini App online cue-point editor) ---

    def get_cue_points(self, tracklist_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by
                FROM cue_points WHERE tracklist_id = ? LIMIT 1
                """,
                (tracklist_id,),
            ).fetchone()
        if not row:
            return None
        try:
            tracks = json.loads(row["tracks_json"])
        except Exception:
            tracks = []
        return {
            "tracklistId": row["tracklist_id"],
            "tracks": tracks,
            "cueStatus": row["cue_status"],
            "source": row["source"],
            "audioUrl": row["audio_url"],
            "updatedAt": row["updated_at"],
            "updatedBy": row["updated_by"],
        }

    def save_cue_points(
        self,
        tracklist_id: str,
        tracks: list[TrackItem],
        cue_status: str = "manual",
        source: str = "telegram_webapp",
        audio_url: str | None = None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        serialized = [t.to_dict() for t in tracks]
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO cue_points
                (tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tracklist_id,
                    json.dumps(serialized, ensure_ascii=False),
                    cue_status,
                    source,
                    audio_url,
                    now,
                    updated_by,
                ),
            )
            self._conn.commit()
        return {
            "tracklistId": tracklist_id,
            "tracks": serialized,
            "cueStatus": cue_status,
            "source": source,
            "audioUrl": audio_url,
            "updatedAt": now,
            "updatedBy": updated_by,
        }

    # --- Persistent tracklist page cache (scrape once, reuse media links & cues forever) ---

    def save_tracklist_details(self, details: TracklistDetails) -> None:
        if not details or not details.id:
            return
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO tracklist_cache (tracklist_id, url, data, fetched_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    details.id,
                    details.url,
                    json.dumps(details.to_dict(), ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()

    def get_cached_tracklist_details(self, tracklist_id: str) -> TracklistDetails | None:
        tid = (tracklist_id or "").strip()
        if not tid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM tracklist_cache WHERE tracklist_id = ? LIMIT 1",
                (tid,),
            ).fetchone()
        if not row:
            return None
        try:
            raw = json.loads(row["data"])
            if not isinstance(raw, dict):
                return None
            return TracklistDetails.from_dict(raw)
        except Exception:
            return None
