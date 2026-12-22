# Архитектура SetCast

**SetCast** — self-hosted система мониторинга новых DJ-сетов с `1001Tracklists`, поиска/скачивания/транскодирования аудио и публикации в Telegram-канал с поддержкой файлов до **2 ГБ** (через MTProto) и кликабельных таймкодов.

Актуальная архитектура построена вокруг **одного VPS с SQLite WAL** (единый источник истины) и **двух stateless GitHub Actions-воркеров** для обхода антибота на сборе и обогащении страниц.

---

## Схема архитектуры

Полный исходник диаграммы: [`docs/architecture.mmd`](./architecture.mmd).

```mermaid
flowchart TD
    subgraph UI["Интерфейс и управление"]
        FE["React SPA (src/)"]
        TG_IN["Telegram Bot Webhook"]
    end

    subgraph VPS["VPS (Docker Compose · worker/main.py)"]
        API["HTTP API (worker/http_api/)"]
        DB[("SQLite WAL (worker/store/)")]
        SCHED["Планировщик (hybrid / external / local)"]
        PUB["Worker 3 — Publisher (queue_order ASC)"]
        MEDIA["worker/media/ + worker/search/"]
        TG_OUT["worker/telegram/ (вкл. mtproto_client.py)"]
    end

    subgraph GHA["GitHub Actions (stateless)"]
        W1["Worker 1 — Collector"]
        W2["Worker 2 — Enricher & Tracked"]
    end

    subgraph EXT["Внешние сервисы"]
        TL["1001Tracklists"]
        PROXY["Tailscale HTTP-прокси (только VPS)"]
        SRC["SC / HT / Apple / YT / Mixcloud"]
        TG["Telegram"]
    end

    FE <-->|"REST"| API
    TG_IN --> API
    API <--> DB
    SCHED <--> DB
    SCHED -.->|"workflow_dispatch"| W1
    SCHED -.->|"workflow_dispatch"| W2
    W1 <--> API
    W2 <--> API
    W1 <--> TL
    W2 <--> TL
    SCHED -.->|"hybrid / local"| PROXY
    PROXY <--> TL
    PUB <--> DB
    PUB --> MEDIA
    MEDIA <--> SRC
    PUB --> TG_OUT
    TG_OUT <--> TG
```

---

## Контуры

### 1. VPS (`docker-compose.yml`, `worker/main.py`)
- Контейнеры: `setcast` (Python HTTP-сервер + собранный React `dist/` + фоновые потоки) и `setcast-bgutil` (PO Token провайдер для YouTube на `127.0.0.1:4416`).
- **SQLite WAL** (`worker/store/`) — единственный источник истины:
  - `settings` — `app_settings`, `autopoll_state`, `enrich_cooldown_state`, `feed_cache`, `feed_cursor`, cookies YouTube/Mixcloud, `mtproto_config`, `admin_auth_hash`, `telegram_channel_override`;
  - `jobs` — строгая очередь с монотонным `queue_order ASC` и статусами `discovered → scraping → ready → downloading → transcoding → uploading → completed / failed`;
  - `tracklist_cache` — разовый кэш распарсенных деталей треклиста;
  - `history` — опубликованные в канал релизы;
  - `tracked_releases` — доотслеживание постов без аудио или без таймкодов (TTL 7 дней);
  - `seen_tracklists` — дедупликация;
  - `telegram_forwards` — связка постов канала с пересланными сообщениями в группе комментариев;
  - `cue_points` — ручные таймкоды.
- **HTTP API (`worker/http_api/`)**:
  - Публичные/админские `/api/*` (сессия по паролю или `ADMIN_SECRET`) и раздача SPA из `dist/`.
  - Внутренние `/api/internal/*` (защищены `Bearer INGEST_SECRET`) для GitHub Actions: `config`, `status`, `feed/ingest`, `enrich/next`, `enrich/result`, `tracked/next`, `tracked/result`.
  - Webhook `POST /webhook/telegram` (`X-Telegram-Bot-Api-Secret-Token`): сохраняет `is_automatic_forward`, обрабатывает `/start`, `/help`, `/status`, `/queue`, `/poll`, `/publish <url>`.

### 2. Stateless GitHub Actions (`worker/gha/main.py`, `collect.py`, `enrich.py`)
- **Worker 1** (`.github/workflows/setcast-collector.yml`, `--mode collect`): парсит только главную `Last Added` (с AJAX-пагинацией до `collectorMaxEnqueue`, без смешивания с RSS) и пушит в `POST /api/internal/feed/ingest`.
- **Worker 2** (`.github/workflows/setcast-enricher.yml`, `--mode enrich`): берёт в аренду до `enrichMaxPerRun` самых ранних задач `discovered` в окне `enrichMaxAhead`, обогащает их и обновляет до `trackedMaxPerRun` старых релизов из `tracked_releases`.
- Живые настройки считываются напрямую с VPS (`GET /api/internal/config`).
- Вызываются по расписанию планировщиком VPS через `worker/gha/trigger.py` (`workflow_dispatch`).

### 3. Режимы `ENRICH_MODE` (приоритет: UI SQLite → `.env`)
- `hybrid` — основной сбор и парсинг идут через GitHub Actions; при первом срабатывании антибота/Turnstile задача сразу передаётся локальному прокси на VPS (`enrich_prefer_local=True`).
- `external` — VPS никогда не обращается к `1001Tracklists` напрямую; работают только GitHub Actions.
- `local` — сбор и обогащение выполняются прямо на VPS (через `TRACKLISTS_PROXY_URL`, включая Tailscale `100.64.0.0/10`).

### 4. Аудио и публикация (`worker/media/`, `worker/search/`, `worker/telegram/`)
- **Worker 3 (Publisher)** строго публикует головную задачу в `queue_order ASC`, не обгоняя незавершённые более ранние сеты.
- Приоритет источников: `SoundCloud → Apple Podcasts → HearThis.at → Direct → YouTube → Mixcloud` (с расширенным поиском при отсутствии или сбое первичной ссылки).
- Файлы `<= 48 МБ` отправляются через Bot API (`worker/telegram/bot_api.py`, с повторами при временных сбросах соединения), `> 48 МБ` (до `2 ГБ`) — через Telethon (`worker/telegram/mtproto_client.py`).
- Таймкоды выводятся обычным текстом вне `<code>...</code>`; длинные треклисты публикуются комментарием к пересланному посту.

### 5. Фронтенд (`src/`, `shared/types.ts`)
- React + Vite + Tailwind SPA: лента релизов, инспектор ссылки (плюс ручной импорт HTML), очередь, история с редактированием постов и единый раздел настроек конвейера.
- В dev-среде AI Studio фронтенд запускается через `server.ts` (порт 3000); в продакшене на VPS его раздаёт Python-сервер `worker/main.py` (порт 8000).
