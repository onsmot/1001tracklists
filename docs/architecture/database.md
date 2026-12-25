# SQLite WAL Schema

The SQLite database in **WAL** mode (`journal_mode = WAL`, `synchronous = NORMAL`, `busy_timeout = 5000`, `foreign_keys = ON`) is the single source of truth for SetCast. Table definitions and additive migrations live in `backend/storage/schema.py`.

## Entity Relationships (Logical Schema)

```mermaid
erDiagram
    jobs ||--o| tracklist_cache : "tracklist_id"
    jobs ||--o| history : "tracklist_id (after publish)"
    history ||--o| tracked_releases : "tracklist_id (missing audio / cues)"
    history ||--o| seen_tracklists : "tracklist_id (dedup)"
    history ||--o| cue_points : "tracklist_id (manual cues)"
    history ||--o{ telegram_forwards : "channel_id:msg_id"

    settings {
        TEXT key PK
        TEXT value
    }
    jobs {
        TEXT id PK
        TEXT tracklist_id
        TEXT status
        INTEGER queue_order
        TEXT batch_id
        INTEGER retry_count
        INTEGER max_retries
        TEXT next_retry_at
        TEXT lease_until
        TEXT data
        TEXT created_at
        TEXT updated_at
    }
    tracklist_cache {
        TEXT tracklist_id PK
        TEXT url
        TEXT data
        TEXT fetched_at
    }
    history {
        TEXT tracklist_id PK
        TEXT data
        TEXT published_at
    }
    tracked_releases {
        TEXT tracklist_id PK
        TEXT data
        TEXT updated_at
    }
    seen_tracklists {
        TEXT tracklist_id PK
        TEXT url
        TEXT title
        INTEGER is_exclusive
        TEXT status
        INTEGER attempts
        TEXT last_error
        TEXT first_seen_at
        TEXT last_seen_at
    }
    telegram_forwards {
        TEXT forward_key PK
        INTEGER discussion_chat_id
        INTEGER discussion_message_id
        INTEGER created_at
    }
    cue_points {
        TEXT tracklist_id PK
        TEXT tracks_json
        TEXT cue_status
        TEXT source
        TEXT audio_url
        TEXT updated_at
        TEXT updated_by
    }
```

## Table Reference

| Table | Primary Key | Indexes | Purpose & TTL |
| --- | --- | --- | --- |
| `settings` | `key` | PK | Stores JSON blobs: `app_settings`, `autopoll_state`, `enrich_cooldown_state`, `feed_cache`, `feed_cursor`, YouTube/Mixcloud cookies, `mtproto_config`, `admin_auth_hash`, `telegram_channel_override`. |
| `jobs` | `id` | `idx_jobs_tracklist_id`, `idx_jobs_queue(status, queue_order ASC)` | Strict publishing queue. Statuses: `discovered -> scraping -> ready -> downloading -> transcoding -> uploading -> completed / failed`. `lease_until` prevents double-leasing to GHA workers. |
| `tracklist_cache` | `tracklist_id` | PK | Single-shot cache of parsed `TracklistDetails`. Retries, inspector, and `tracked_releases` reuse cached details without re-fetching 1001Tracklists. |
| `history` | `tracklist_id` | PK | Published releases (`PublishedRecord`, including `telegramTracklistTarget` with placement `audio_caption` or `messages`). |
| `tracked_releases` | `tracklist_id` | PK | Follow-up tracking for posts missing audio or timecodes (**7-day TTL**). Removed once both are filled. |
| `seen_tracklists` | `tracklist_id` | PK | Deduplication and attempt tracking (`attempts`, `last_error`) so a set is never posted twice. |
| `telegram_forwards` | `forward_key` | PK | Mapping `channel_id:channel_msg_id -> (discussion_chat_id, discussion_message_id)` populated by the webhook on `is_automatic_forward` (**30-day TTL**). |
| `cue_points` | `tracklist_id` | PK | Manual cue points from the admin UI or external editors. |

## Write & Migration Rules

- **Atomicity via `store.transaction()`:** operations touching multiple tables (e.g., inserting `history`, updating `seen_tracklists`, and queuing `tracked_releases` after publish) always run inside a single transaction with automatic rollback on error.
- **Safe additive migrations:** on startup, `init_schema()` inspects `PRAGMA table_info(jobs)` and adds missing columns (`queue_order`, `batch_id`, `retry_count`, `max_retries`, `next_retry_at`, `lease_until`) without recreating tables.
- **Startup cleanup `cleanup_ghost_history()`:** removes "ghost" `history` entries missing any Telegram message ID (`telegramMessageId`, `telegramPhotoMessageId`, `telegramAudioMessageId`) and backfills `seen_tracklists`.

!!! warning "Backing up WAL"
    Do not copy only `setcast.db` with `cp` while the container is running — without `-wal` the copy will be inconsistent. Use online backup via `sqlite3 .backup` — see the [SQLite WAL backup runbook](../runbooks/sqlite-backup.md).
