"""SQLite WAL schema creation, safe additive migrations, and startup cleanup."""

from __future__ import annotations

import json
import logging

from backend.core import utc_now_iso

from .base import DatabaseContext

logger = logging.getLogger("store")

SCHEMA_SQL = """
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
  lease_until TEXT,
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
CREATE INDEX IF NOT EXISTS idx_telegram_forwards_created_at ON telegram_forwards(created_at);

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

_JOB_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    (
        "queue_order",
        "ALTER TABLE jobs ADD COLUMN queue_order INTEGER NOT NULL DEFAULT 0",
    ),
    ("batch_id", "ALTER TABLE jobs ADD COLUMN batch_id TEXT"),
    (
        "retry_count",
        "ALTER TABLE jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "max_retries",
        "ALTER TABLE jobs ADD COLUMN max_retries INTEGER NOT NULL DEFAULT 2",
    ),
    ("next_retry_at", "ALTER TABLE jobs ADD COLUMN next_retry_at TEXT"),
    ("lease_until", "ALTER TABLE jobs ADD COLUMN lease_until TEXT"),
)


def init_schema(ctx: DatabaseContext) -> None:
    """Create all SetCast tables, apply safe additive migrations, and ensure indexes."""
    with ctx.lock:
        ctx.conn.executescript(SCHEMA_SQL)
        existing_cols = {
            row["name"]
            for row in ctx.conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        for col_name, ddl in _JOB_COLUMN_MIGRATIONS:
            if col_name not in existing_cols:
                ctx.conn.execute(ddl)
        ctx.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_queue ON jobs(status, queue_order ASC)"
        )
        ctx.conn.commit()


def cleanup_ghost_history(ctx: DatabaseContext) -> None:
    """Remove orphan history entries lacking Telegram message IDs and backfill ``seen_tracklists``."""
    with ctx.lock:
        try:
            rows = ctx.conn.execute(
                "SELECT tracklist_id, data, published_at FROM history"
            ).fetchall()
            for row in rows:
                try:
                    parsed = json.loads(row["data"])
                except Exception as exc:
                    logger.warning(
                        "Skipping corrupt history row %s during ghost cleanup: %s",
                        row["tracklist_id"],
                        exc,
                    )
                    continue
                has_tg = bool(
                    (parsed.get("telegramMessageId") or 0) > 0
                    or (parsed.get("telegramPhotoMessageId") or 0) > 0
                    or (parsed.get("telegramAudioMessageId") or 0) > 0
                )
                if not has_tg:
                    tid = row["tracklist_id"]
                    ctx.conn.execute(
                        "DELETE FROM history WHERE tracklist_id = ?", (tid,)
                    )
                    ctx.conn.execute(
                        "DELETE FROM tracked_releases WHERE tracklist_id = ?", (tid,)
                    )
                    ctx.conn.execute(
                        "DELETE FROM seen_tracklists WHERE tracklist_id = ?", (tid,)
                    )
                    continue
                now = row["published_at"] or utc_now_iso()
                ctx.conn.execute(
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
            ctx.conn.commit()
        except Exception as exc:
            logger.warning("Startup history migration skipped: %s", exc)
