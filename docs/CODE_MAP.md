# Шпаргалка по функциям и цепочкам SetCast

Короткая карта «кто кого вызывает → что на входе → что на выходе → что меняет в SQLite/Telegram».
Общая архитектура: [`ARCHITECTURE.md`](./ARCHITECTURE.md) · Границы импортов: `backend/tests/test_architecture_boundaries.py`.

---

## 1. Четыре главных сценария

### A. Сбор ленты и обогащение (`Collector` + `Enricher`)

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
    Scraper-->>Intake: TracklistDetails (треки + media_sources)
    Intake->>DB: save_tracklist_details + mark_job_ready(status='ready')
```

*(В режимах `external`/`hybrid` вместо локального вызова `main.py` запускает GitHub Actions через `trigger_gha_collector()` / `trigger_gha_enricher()`, а те присылают результат на `POST /api/internal/feed/ingest` и `/api/internal/enrich/result`.)*

### B. Публикация сета и комментарий в Telegram (`Publisher`)

```mermaid
sequenceDiagram
    participant MainLoop as main._publisher_loop
    participant Runner as pipeline/runner.py
    participant Audio as audio/search + download
    participant Pub as delivery/publisher.py
    participant TG as Telegram API
    participant WH as delivery/webhook.py
    participant DB as SQLite (history / telegram_forwards)

    MainLoop->>Runner: run_next_job() (строгий queue_order ASC)
    Runner->>DB: get_cached_tracklist_details(tracklist_id)
    Runner->>Audio: download_and_prepare_audio(...) / search_external_media_sources(...)
    Audio-->>Runner: audio_paths, cover_hq_path, thumb_path, duration
    Runner->>Pub: publish_to_telegram(..., forward_resolver=resolve_telegram_forward(45s))
    Pub->>TG: sendPhoto + sendAudio (Bot API ≤ 48 МБ / MTProto > 48 МБ)
    TG-->>WH: POST /webhook/telegram (is_automatic_forward)
    WH->>DB: save_telegram_forward(channel_id, msg_id, disc_chat, disc_msg)
    Pub->>DB: poll resolve_telegram_forward (шаг 0.5s, таймаут 45s)
    Pub->>TG: sendMessage (комментарий) ИЛИ fallback editMessageCaption (подпись аудио)
    Runner->>DB: store.transaction() → history + seen_tracklists + tracked_releases
```

### C. Ручной перенос треклиста «аннотация ↔ комментарии» (Фронт → Бэк)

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
    PM->>DB: get_telegram_forward(channel_id, anchor_id) (при переносе в messages)
    PM->>TG: sendMessage / deleteMessage / editMessageCaption
    H->>DB: update_history_record(telegramTracklistTarget)
    H-->>UI: 200 OK (record, deletedCommentCount)
```

### D. Доотслеживание релизов без аудио или таймкодов

```mermaid
sequenceDiagram
    participant MainLoop as main._publisher_loop
    participant Trk as pipeline/tracked.py
    participant Audio as audio/download
    participant Pub as delivery/publisher.py / post_manager.py
    participant DB as SQLite (tracked_releases / history)

    MainLoop->>Trk: run_tracked_releases_check_once(limit, min_age_seconds)
    Trk->>DB: get_due_tracked_releases() (TTL 7 дней)
    Trk->>Trk: process_tracked_release(rel)
    opt нет аудио
        Trk->>Audio: download_and_prepare_audio(...)
        Trk->>Pub: attach_audio_to_published_post(...)
    end
    opt появились таймкоды
        Trk->>Pub: update_published_telegram_post(...)
    end
    Trk->>DB: update_history_record + remove_tracked_release (когда всё есть)
```

---

## 2. Таблица ключевых функций (Вход → Выход → Побочный эффект)

| Функция | Файл | Вход | Выход / побочный эффект |
| --- | --- | --- | --- |
| `main()` | `backend/main.py` | env (`PORT`, `DATA_DIR`, `ENRICH_MODE`, секреты) | Поднимает `LocalStore`, HTTP-сервер, регистрирует webhook и 2 фоновых потока |
| `_publisher_loop` | `backend/main.py` | `state`, `stop_event` | По кругу зовёт `run_next_job()`; если очередь пуста — `run_tracked_releases_check_once()` |
| `_collector_enricher_loop` | `backend/main.py` | `state`, `stop_event` | Диспатчит GHA или запускает локальные `run_auto_poll_once()` / `enrich_next_discovered_job()` |
| `run_next_job()` | `backend/modules/pipeline/runner.py` | Головная задача `queue_order ASC` | Возвращает `bool`; пишет `history`, `seen_tracklists`, `tracked_releases`, чистит временные файлы |
| `process_tracked_release()` | `backend/modules/pipeline/tracked.py` | `TrackedRelease` | Возвращает `"resolved" \| "updated" \| "skipped" \| "rate_limited"`; докидывает аудио/таймкоды |
| `search_external_media_sources()` | `backend/modules/audio/search/engine.py` | `title`, `performer`, `date`, `duration`, `proxy_url` | Ранжированный список `MediaSource[]` (HearThis, Mixcloud, Apple, SoundCloud, YouTube) |
| `publish_to_telegram()` | `backend/modules/delivery/publisher.py` | `token`, `channel_id`, `details`, файлы, `publish_mode`, `forward_resolver` | `{ messageId, messageUrl, channelId, photoMessageId, audioMessageId, tracklistTarget }` |
| `update_published_telegram_post()` | `backend/modules/delivery/post_manager.py` | `record`, `tracklist_html`, `full_caption_html`, `header_html`, `target_placement`, `reply_to_resolver` | Переносит/обновляет пост и возвращает обновлённый `tracklistTarget` |
| `handle_telegram_update()` | `backend/modules/delivery/webhook.py` | JSON update от Telegram | Пишет `telegram_forwards` (для `is_automatic_forward`) и отвечает на `/poll`, `/publish`, `/status` |
| `handle_update_post()` | `backend/api/post_handlers.py` | `state`, JSON body с `tracklistId`, `tracks`, `targetPlacement` | HTTP `200 { record, deletedCommentCount }`; синхронизирует Telegram и `history` |
| `resolve_telegram_forward()` | `backend/storage/cache_repo.py` | `channel_id`, `channel_message_id`, `timeout_s=45.0` | Опрашивает `telegram_forwards` каждые `0.5s`; возвращает `(discussion_chat_id, discussion_msg_id) \| None` |
| `fetch_channel_chat_info()` | `backend/modules/delivery/bot_api.py` | `token`, `channel_id` | `(numeric_channel_id, linked_chat_id \| None)`; при сбое пишет warning |

---

## 3. Таблицы SQLite WAL (`backend/storage/schema.py`)

| Таблица | Зачем нужна |
| --- | --- |
| `settings` | `app_settings`, `autopoll_state`, `enrich_cooldown_state`, cookies YouTube/Mixcloud, `mtproto_config`, `admin_auth_hash` |
| `jobs` | Очередь публикаций (`queue_order ASC`, `status`, `retry_count`, `lease_until`, `next_retry_at`) |
| `tracklist_cache` | Кэш распарсенных `TracklistDetails` (чтобы ретраи и аудио не ходили повторно на 1001TL) |
| `history` | Опубликованные посты (`PublishedRecord` с `telegramTracklistTarget`) |
| `tracked_releases` | Релизы без аудио или без таймкодов (TTL 7 дней) |
| `seen_tracklists` | Дедупликация, чтобы не постить один сет дважды |
| `telegram_forwards` | Связка `channel_id:channel_msg_id → (discussion_chat_id, discussion_msg_id)` (TTL 30 дней) |
| `cue_points` | Ручные таймкоды из админки или Telegram Mini App |

---

## 4. Как быстро отлаживать нужную цепочку

1. Поставить breakpoint в VSCodium на нужную функцию из таблицы выше.
2. Запустить ближайший unit-тест в режиме **Debug Test** (интерпретатор `.venv/bin/python`):
   - `backend/tests/test_pipeline_full.py` — `intake` + `runner`
   - `backend/tests/test_publisher_and_providers.py` — `publish_to_telegram` + поисковые провайдеры
   - `backend/tests/test_delivery_and_audio.py` — `webhook` + `post_manager` + перенос «аннотация ↔ комментарии»
   - `backend/tests/test_delivery_transports_and_tracked.py` — `bot_api` + `mtproto` + `tracked`
