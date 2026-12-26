# SetCast Function & Flow Map

A concise "who calls whom -> input -> output -> SQLite/Telegram side effect" reference.
Overall architecture: [`ARCHITECTURE.md`](./ARCHITECTURE.md) · Import boundaries: `backend/tests/test_architecture_boundaries.py`.

---

## 1. Four Core Scenarios

### A. Feed Collection & Enrichment (`Collector` + `Enricher`)

```mermaid
sequenceDiagram
    participant MainLoop as main._collector_enricher_loop
    participant Intake as pipeline/intake.py
    participant Scraper as catalog/scraping/scraper.py
    participant DB as SQLite (jobs / tracklist_cache)

    MainLoop->>Intake: run_auto_poll_once(max_enqueue)
    Intake->>Scraper: fetch_latest_tracklists(...)
    Scraper-->>Intake: TracklistSummary[]
    Intake->>DB: save_job(status='discovered') + mark_tracklist_seen

    MainLoop->>Intake: enrich_next_discovered_job()
    Intake->>Scraper: fetch_tracklist_details(url)
    Scraper-->>Intake: TracklistDetails (tracks + media_sources)
    Intake->>DB: save_tracklist_details + mark_job_ready(status='ready')
```

*(In `external`/`hybrid` modes, `main.py` dispatches GitHub Actions via `trigger_gha_collector()` / `trigger_gha_enricher()` instead, and workers post results back to `POST /api/internal/feed/ingest` and `/api/internal/enrich/result`.)*

### B. Set Publishing & Telegram Comment (`Publisher`)

```mermaid
sequenceDiagram
    participant MainLoop as main._publisher_loop
    participant Runner as pipeline/runner.py
    participant Audio as audio/search + download
    participant Pub as delivery/publisher.py
    participant TG as Telegram API
    participant WH as delivery/webhook.py
    participant DB as SQLite (history / telegram_forwards)

    MainLoop->>Runner: run_next_job() (strict queue_order ASC)
    Runner->>DB: get_cached_tracklist_details(tracklist_id)
    Runner->>Audio: download_and_prepare_audio(...) / search_external_media_sources(...)
    Audio-->>Runner: audio_paths, cover_hq_path, thumb_path, duration
    Runner->>Pub: publish_to_telegram(..., forward_resolver=resolve_telegram_forward(45s))
    Pub->>TG: sendPhoto + sendAudio (Bot API ≤ 48 MB / MTProto > 48 MB)
    TG-->>WH: POST /webhook/telegram (is_automatic_forward)
    WH->>DB: save_telegram_forward(channel_id, msg_id, disc_chat, disc_msg)
    Pub->>DB: poll resolve_telegram_forward (step 0.5s, timeout 45s)
    Pub->>TG: sendMessage (comment) OR fallback editMessageCaption (audio caption)
    Runner->>DB: store.transaction() -> history + seen_tracklists + tracked_releases
```

### C. Manual Tracklist Placement Move ("caption <-> comments", Frontend -> Backend)

```mermaid
sequenceDiagram
    participant UI as HistoryView.tsx
    participant API_FE as telegramApi.ts
    participant Route as api/routes.py
    participant H as api/post_handlers.py
    participant PM as delivery/post_manager.py
    participant TG as Telegram API
    participant DB as SQLite (history / telegram_forwards)

    UI->>API_FE: extractToCaption / moveToComments
    API_FE->>Route: POST /api/telegram/update-post (targetPlacement)
    Route->>H: handle_update_post(state, body)
    H->>PM: update_published_telegram_post(..., header_html, reply_to_resolver)
    PM->>DB: get_telegram_forward(channel_id, anchor_id) (when moving to messages)
    PM->>TG: sendMessage / deleteMessage / editMessageCaption
    H->>DB: update_history_record(telegramTracklistTarget)
    H-->>UI: 200 OK (record, deletedCommentCount)
```

### D. Tracking Releases Missing Audio or Timecodes

```mermaid
sequenceDiagram
    participant MainLoop as main._publisher_loop
    participant Trk as pipeline/tracked.py
    participant Audio as audio/download
    participant Pub as delivery/publisher.py / post_manager.py
    participant DB as SQLite (tracked_releases / history)

    MainLoop->>Trk: run_tracked_releases_check_once(limit, min_age_seconds)
    Trk->>DB: get_due_tracked_releases() (7-day TTL)
    Trk->>Trk: process_tracked_release(rel)
    opt missing audio
        Trk->>Audio: download_and_prepare_audio(...)
        Trk->>Pub: attach_audio_to_published_post(...)
    end
    opt new timecodes found
        Trk->>Pub: update_published_telegram_post(...)
    end
    Trk->>DB: update_history_record + remove_tracked_release (when complete)
```

---

## 2. Key Functions Table (Input -> Output -> Side Effect)

| Function | File | Input | Output / Side Effect |
| --- | --- | --- | --- |
| `main()` | `backend/main.py` | env (`PORT`, `DATA_DIR`, `ENRICH_MODE`, secrets) | Starts `LocalStore`, HTTP server, webhook registration, and 2 background threads |
| `_publisher_loop` | `backend/main.py` | `state`, `stop_event` | Continuously calls `run_next_job()`; runs `run_tracked_releases_check_once()` when idle |
| `_collector_enricher_loop` | `backend/main.py` | `state`, `stop_event` | Dispatches GHA or runs local `run_auto_poll_once()` / `enrich_next_discovered_job()` |
| `run_next_job()` | `backend/modules/pipeline/runner.py` | Head job in `queue_order ASC` | Returns `bool`; writes `history`, `seen_tracklists`, `tracked_releases`, cleans temp files |
| `process_tracked_release()` | `backend/modules/pipeline/tracked.py` | `TrackedRelease` | Returns `"resolved" \| "updated" \| "skipped" \| "rate_limited"`; attaches audio/timecodes |
| `search_external_media_sources()` | `backend/modules/audio/search/engine.py` | `title`, `performer`, `date`, `duration`, `proxy_url` | Ranked `MediaSource[]` (HearThis, Mixcloud, Apple, SoundCloud, YouTube) |
| `publish_to_telegram()` | `backend/modules/delivery/publisher.py` | `token`, `channel_id`, `details`, files, `publish_mode`, `forward_resolver` | `{ messageId, messageUrl, channelId, photoMessageId, audioMessageId, tracklistTarget }` |
| `update_published_telegram_post()` | `backend/modules/delivery/post_manager.py` | `record`, `tracklist_html`, `full_caption_html`, `header_html`, `target_placement`, `reply_to_resolver` | Moves/updates post and returns refreshed `tracklistTarget` |
| `handle_telegram_update()` | `backend/modules/delivery/webhook.py` | Telegram JSON update | Stores `telegram_forwards` (for `is_automatic_forward`) and replies to `/poll`, `/publish`, `/status` |
| `handle_update_post()` | `backend/api/post_handlers.py` | `state`, JSON body with `tracklistId`, `tracks`, `targetPlacement` | HTTP `200 { record, deletedCommentCount }`; syncs Telegram and `history` |
| `resolve_telegram_forward()` | `backend/storage/cache_repo.py` | `channel_id`, `channel_message_id`, `timeout_s=45.0` | Polls `telegram_forwards` every `0.5s`; returns `(discussion_chat_id, discussion_msg_id) \| None` |
| `fetch_channel_chat_info()` | `backend/modules/delivery/bot_api.py` | `token`, `channel_id` | `(numeric_channel_id, linked_chat_id \| None)`; logs warning on failure |
| `publish_to_plexamp()` | `backend/modules/delivery/plexamp.py` | `details`, audio/cover paths, `cfg` | Writes MP3 + `.lrc` atomically under `/music/sets`, triggers `rclone` & partial Plex refresh |
| `write_set_lrc_to_plexamp()` | `backend/modules/delivery/plexamp.py` | `record`, `tracks`, `cfg` | Atomically updates synced `.lrc` tracklist file and refreshes Plex item path |
| `fetch_vk_playlist()` | `services/camoucat/service.py` | `owner_id`, `playlist_id`, `access_hash` | Loads `vk_storage_state.json`, runs in-page `load_section`/`reload_audios`, decodes URLs |
| `run_once()` / `_sync_post()` | `services/vk-sync/sync.py` | `SyncConfig`, `SyncStore` | Parses post metadata, expands playlists via Camoucat, converts HLS via `ffmpeg`, writes ID3v2.3 |

---

## 3. SQLite WAL Tables (`backend/storage/schema.py`)

| Table | Purpose |
| --- | --- |
| `settings` | `app_settings`, `autopoll_state`, `enrich_cooldown_state`, YouTube/Mixcloud cookies, `mtproto_config`, `admin_auth_hash` |
| `jobs` | Publishing queue (`queue_order ASC`, `status`, `retry_count`, `lease_until`, `next_retry_at`) |
| `tracklist_cache` | Cache of parsed `TracklistDetails` (prevents retries and audio steps from re-scraping 1001TL) |
| `history` | Published posts (`PublishedRecord` with `telegramTracklistTarget`) |
| `tracked_releases` | Releases awaiting audio or timecodes (7-day TTL) |
| `seen_tracklists` | Deduplication so the same set is never published twice |
| `telegram_forwards` | Mapping `channel_id:channel_msg_id -> (discussion_chat_id, discussion_msg_id)` (30-day TTL) |
| `cue_points` | Manual cue points from the admin UI or Telegram Mini App |

---

## 4. How to Debug a Flow Quickly

1. Set a breakpoint in VSCodium on the target function from the table above.
2. Run the closest unit test in **Debug Test** mode (interpreter `.venv/bin/python`):
   - `backend/tests/test_pipeline_full.py` — `intake` + `runner`
   - `backend/tests/test_publisher_and_providers.py` — `publish_to_telegram` + search providers
   - `backend/tests/test_delivery_and_audio.py` — `webhook` + `post_manager` + caption <-> comments move
   - `backend/tests/test_delivery_transports_and_tracked.py` — `bot_api` + `mtproto` + `tracked`
   - `backend/tests/test_plexamp.py` — Plexamp-only publish, `.lrc`, sanitization, partial refresh
   - `services/vk-sync/test_sync.py` — VK post parsing, filters, playlist expansion/fallback, URL decoder
