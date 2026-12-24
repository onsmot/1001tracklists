# Схема SQLite WAL

База данных SQLite в режиме **WAL** (`journal_mode = WAL`, `synchronous = NORMAL`, `busy_timeout = 5000`, `foreign_keys = ON`) — единственный источник истины SetCast. Определения таблиц и аддитивных миграций живут в `backend/storage/schema.py`.

## Связи между сущностями (логическая схема)

```mermaid
erDiagram
    jobs ||--o| tracklist_cache : "tracklist_id"
    jobs ||--o| history : "tracklist_id (после публикации)"
    history ||--o| tracked_releases : "tracklist_id (нет аудио / таймкодов)"
    history ||--o| seen_tracklists : "tracklist_id (дедупликация)"
    history ||--o| cue_points : "tracklist_id (ручные таймкоды)"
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

## Назначение таблиц

| Таблица | Первичный ключ | Индексы | Назначение и TTL |
| --- | --- | --- | --- |
| `settings` | `key` | PK | Хранит JSON-состояния: `app_settings`, `autopoll_state`, `enrich_cooldown_state`, `feed_cache`, `feed_cursor`, cookies YouTube/Mixcloud, `mtproto_config`, `admin_auth_hash`, `telegram_channel_override`. |
| `jobs` | `id` | `idx_jobs_tracklist_id`, `idx_jobs_queue(status, queue_order ASC)` | Строгая очередь публикаций. Статусы: `discovered → scraping → ready → downloading → transcoding → uploading → completed / failed`. Поле `lease_until` защищает от двойной выдачи задачи GHA-воркерам. |
| `tracklist_cache` | `tracklist_id` | PK | Разовый кэш распарсенных `TracklistDetails`. Ретраи, инспектор и `tracked_releases` читают детали из кэша без повторного запроса на 1001Tracklists. |
| `history` | `tracklist_id` | PK | Опубликованные в канал релизы (`PublishedRecord`, включая `telegramTracklistTarget` с режимом `audio_caption` или `messages`). |
| `tracked_releases` | `tracklist_id` | PK | Доотслеживание постов без аудио или без таймкодов (**TTL 7 дней**). Удаляется, когда аудио и таймкоды догружены. |
| `seen_tracklists` | `tracklist_id` | PK | Дедупликация и счётчик попыток (`attempts`, `last_error`), чтобы один сет не публиковался дважды. |
| `telegram_forwards` | `forward_key` | PK | Связка `channel_id:channel_msg_id → (discussion_chat_id, discussion_message_id)`, заполняемая webhook-ом при `is_automatic_forward` (**TTL 30 дней**). |
| `cue_points` | `tracklist_id` | PK | Ручные таймкоды из админки или внешних редакторов. |

## Правила записи и миграций

- **Атомарность через `store.transaction()`:** операции, затрагивающие несколько таблиц (например, запись в `history`, обновление `seen_tracklists` и постановка в `tracked_releases` после публикации), всегда выполняются в одной транзакции с автоматическим откатом при ошибке.
- **Безопасные аддитивные миграции:** при старте `init_schema()` проверяет `PRAGMA table_info(jobs)` и добавляет недостающие колонки (`queue_order`, `batch_id`, `retry_count`, `max_retries`, `next_retry_at`, `lease_until`) без пересоздания таблиц.
- **Стартовая очистка `cleanup_ghost_history()`:** удаляет «призрачные» записи из `history`, у которых нет ни одного Telegram message ID (`telegramMessageId`, `telegramPhotoMessageId`, `telegramAudioMessageId`), и дозаполняет `seen_tracklists`.

!!! warning "Резервное копирование WAL"
    Не копируйте один файл `setcast.db` через `cp` во время работы контейнера — без `-wal` копия окажется неконсистентной. Используйте онлайн-бэкап через `sqlite3 .backup` — см. [Runbook по бэкапу SQLite WAL](../runbooks/sqlite-backup.md).
