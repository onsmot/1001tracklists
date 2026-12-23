# Архитектура SetCast

**SetCast** — self-hosted система мониторинга новых DJ-сетов с `1001Tracklists`, поиска/скачивания/транскодирования аудио и публикации в Telegram-канал с поддержкой файлов до **2 ГБ** (через MTProto) и кликабельных таймкодов.

Архитектура построена как **модульный монолит** вокруг **одного VPS с SQLite WAL** (единый источник истины), двух опциональных stateless-воркеров в **GitHub Actions** и локального стека наблюдаемости (`Prometheus + Loki + Promtail + Grafana`).

---

## Схема архитектуры

Полный исходник диаграммы: [`docs/architecture.mmd`](./architecture.mmd).

```mermaid
flowchart TD
    subgraph UI["Интерфейс и управление"]
        FE["React SPA (src/)<br/>настройки · очередь · история"]
        TG_IN["Telegram Bot Webhook<br/>(/poll · /publish · forward-связка)"]
    end

    subgraph VPS["VPS (Docker Compose · worker/main.py)"]
        API["HTTP API (worker/http_api/)<br/>/api/* · /api/internal/* · /metrics · SPA dist"]
        DB[("SQLite WAL (worker/store/)<br/>единый источник истины · store.transaction()")]
        SCHED["Планировщик и Intake<br/>(ENRICH_MODE: hybrid / external / local)"]
        SCRAPER["Scraper + Camoufox<br/>(role-scoped HTTP + Xvfb browser fallback)"]
        PUB["Worker 3 — Publisher<br/>(строгий queue_order ASC)"]
        MEDIA["worker/media/ + worker/search/<br/>yt-dlp · bgutil · ffmpeg"]
        TG_OUT["worker/telegram/ (вкл. mtproto_client.py)<br/>Bot API <= 48 МБ · Telethon <= 2 ГБ"]
    end

    subgraph MON["Наблюдаемость (monitoring/, 127.0.0.1)"]
        PROM["Prometheus + node-exporter<br/>скрейп /metrics и VPS"]
        LOKI["Promtail + Loki<br/>логи setcast и bgutil"]
        GRAF["Grafana (/logs/)<br/>3 дашборда + 5 алертов"]
    end

    subgraph GHA["GitHub Actions (stateless)"]
        W1["Worker 1 — Collector<br/>setcast-collector.yml (Last Added)"]
        W2["Worker 2 — Enricher & Tracked<br/>setcast-enricher.yml"]
    end

    subgraph EXT["Внешние сервисы"]
        TL["1001Tracklists"]
        PROXY["Tailscale HTTP-прокси<br/>(опционально, только на VPS)"]
        SRC["SoundCloud / HearThis / Apple / YouTube / Mixcloud"]
        TG["Telegram"]
    end

    FE <-->|"HTTPS Bearer session"| API
    TG_IN -->|"POST /webhook/telegram"| API
    API <--> DB
    SCHED <--> DB
    SCHED -.->|"workflow_dispatch"| W1
    SCHED -.->|"workflow_dispatch"| W2

    W1 -->|"GET /api/internal/config<br/>POST /api/internal/feed/ingest"| API
    W2 -->|"GET /api/internal/enrich/next<br/>POST /api/internal/enrich/result<br/>/api/internal/tracked/*"| API
    W1 <--> TL
    W2 <--> TL

    SCHED -->|"collector / enricher / tracked"| SCRAPER
    SCRAPER <-->|"через прокси или direct"| PROXY
    PROXY <--> TL

    PUB <--> DB
    PUB --> MEDIA
    MEDIA <--> SRC
    PUB --> TG_OUT
    TG_OUT <--> TG

    PROM -->|"GET 127.0.0.1:8000/metrics"| API
    LOKI -->|"Docker logs"| VPS
    GRAF <--> PROM
    GRAF <--> LOKI
    GRAF -->|"POST /api/internal/alerts/grafana"| API
```

---

## Принципы и границы модульного монолита

- **Единый процесс без лишних брокеров (KISS):** один Python-сервис раздаёт `dist/`, REST API, метрики и вебхук Telegram, читает/пишет в SQLite WAL и выполняет фоновую очередь последовательно.
- **Строгие границы пакетов (`tests/test_architecture_boundaries.py`):**
  - Чистый слой (`models.py`, `parsing/`, `utils.py`, `config.py`) не зависит от сети и БД.
  - Инфраструктурные и доменные пакеты (`store/`, `scraping/`, `media/`, `search/`, `telegram/`) изолированы друг от друга, не импортируют `jobs/` или `http_api/` в runtime и общаются только через публичные `__init__.py`.
  - Оркестрация сосредоточена в `jobs/` (`intake.py`, `runner.py`, `tracked.py`) и транспортном слое `http_api/`.
- **Атомарность записи (`store.transaction()`):** многотабличные обновления после публикации (история, `seen_tracklists`, `tracked_releases`) выполняются в единой SQLite-транзакции с откатом при сбое.

---

## Контуры

### 1. VPS (`docker-compose.yml`, `worker/main.py`)
- Основные контейнеры: `setcast` (Python HTTP-сервер + собранный React `dist/` + фоновые воркеры + Camoufox) и `setcast-bgutil` (PO Token провайдер для YouTube на `127.0.0.1:4416`).
- **SQLite WAL (`worker/store/`)** — единый источник истины:
  - `settings` — `app_settings`, `autopoll_state`, `enrich_cooldown_state`, `feed_cache`, `feed_cursor`, cookies YouTube/Mixcloud, `mtproto_config`, `admin_auth_hash`, `telegram_channel_override`;
  - `jobs` — строгая очередь с монотонным `queue_order ASC` и статусами `discovered → scraping → ready → downloading → transcoding → uploading → completed / failed`;
  - `tracklist_cache` — разовый кэш распарсенных деталей треклиста;
  - `history` — опубликованные в канал релизы;
  - `tracked_releases` — доотслеживание постов без аудио или без таймкодов (TTL 7 дней);
  - `seen_tracklists` — дедупликация;
  - `telegram_forwards` — связка постов канала с пересланными сообщениями в группе комментариев;
  - `cue_points` — ручные таймкоды.
- **HTTP API (`worker/http_api/`)**:
  - Публичные/админские `/api/*` (`admin_handlers.py`, `post_handlers.py`, `job_handlers.py`) и раздача SPA из `dist/`.
  - Внутренние `/api/internal/*` (`internal_handlers.py`, защищены `Bearer INGEST_SECRET`) для GitHub Actions: `config`, `status`, `feed/ingest`, `enrich/next`, `enrich/result`, `tracked/next`, `tracked/result`.
  - Внутренний loopback-only эндпоинт `/metrics` (`metrics.py`) и приёмник алертов `POST /api/internal/alerts/grafana` (`alerts.py`).
  - Webhook `POST /webhook/telegram` (`X-Telegram-Bot-Api-Secret-Token`): сохраняет `is_automatic_forward`, обрабатывает `/start`, `/help`, `/status`, `/queue`, `/poll`, `/publish <url>`.

### 2. Скрапер и обход защиты (`worker/scraping/`)
- **`scraper.py`** — единый HTTP-клиент (`curl_cffi` → `httpx` → `urllib`) с маркировкой вызовов по ролям (`collector`, `enricher`, `tracked`, `publisher`, `manual`), прокси через `TRACKLISTS_PROXY_URL` и эскалирующим антибот-бэкоффом при `403 limited due to overuse`.
- **`browser_fetcher.py`** — автоматический fallback на браузер **Camoufox** под Xvfb (`headless="virtual"`), запускаемый при получении `Cloudflare Turnstile` / `Managed Challenge` / `HTTP 206` и сохраняющий `cf_clearance` + `User-Agent` для повторного использования HTTP-клиентом.

### 3. Stateless GitHub Actions (`worker/gha/`)
- **Worker 1** (`.github/workflows/setcast-collector.yml`, `--mode collect`): парсит главную `Last Added` (с AJAX-пагинацией до `collectorMaxEnqueue`) и отправляет в `POST /api/internal/feed/ingest`.
- **Worker 2** (`.github/workflows/setcast-enricher.yml`, `--mode enrich`): берёт в аренду задачи `discovered` в окне `enrichMaxAhead`, обогащает их и обновляет до `trackedMaxPerRun` релизов из `tracked_releases`.
- Живые настройки считываются с VPS (`GET /api/internal/config`), запуск по расписанию идёт через `worker/gha/trigger.py` (`workflow_dispatch`).

### 4. Режимы `ENRICH_MODE` (приоритет: UI SQLite → `.env`)
- `hybrid` — основной сбор и парсинг идут через GitHub Actions; при антиботе задача передаётся локальному прокси на VPS (`enrich_prefer_local=True`).
- `external` — VPS не обращается к `1001Tracklists` напрямую; работают только GitHub Actions.
- `local` — сбор и обогащение выполняются прямо на VPS (через `TRACKLISTS_PROXY_URL`, включая Tailscale `100.64.0.0/10`).

### 5. Аудио и публикация (`worker/media/`, `worker/search/`, `worker/telegram/`)
- **Worker 3 (Publisher)** строго публикует головную задачу в `queue_order ASC`, не обгоняя незавершённые более ранние сеты.
- Приоритет источников: `SoundCloud → Apple Podcasts → HearThis.at → Direct → YouTube → Mixcloud` (с полиморфным расширенным поиском `AudioSearchProvider` при отсутствии или сбое первичной ссылки).
- Файлы `<= 48 МБ` отправляются через Bot API (`bot_api.py`), `> 48 МБ` (до `2 ГБ`) — через Telethon (`mtproto_client.py`).
- Таймкоды выводятся обычным текстом вне `<code>...</code>`; длинные треклисты публикуются комментарием к пересланному посту.

### 6. Наблюдаемость и алертинг (`monitoring/`)
- Стек из 5 контейнеров (`prometheus`, `node-exporter`, `loki`, `promtail`, `grafana`) привязан строго к `127.0.0.1` и публикуется через Caddy (`monitoring/Caddyfile.snippet`) под `/logs/` с обязательной авторизацией в Grafana.
- **3 преднастроенных дашборда** (`monitoring/grafana/provisioning/dashboards/json/`):
  - `setcast-metrics.json` — состояние воркера, живая очередь, круговые таймеры антибот-пауз, запросы на 1001Tracklists по ролям и Camoufox, RAM/БД/Caddy, железо VPS;
  - `setcast-logs.json` — сводка капч (без ложных `overuse`), сбои прокси, ошибки, фильтр по компонентам и этапы пайплайна;
  - `setcast-audio-timecodes.json` — источники аудио, объём, статусы таймкодов, логи `bgutil` и доотслеживания.
- **5 правил алертинга** (`monitoring/grafana/provisioning/alerting/`) отправляют уведомления в Telegram через `POST /api/internal/alerts/grafana` (падение API/воркера, `failed`-задачи, частый `overuse`, перегрев диска/RAM, ошибки `setcast`).

### 7. Фронтенд (`src/`, `shared/types.ts`)
- React + Vite + Tailwind SPA: лента релизов, инспектор ссылки (плюс ручной импорт HTML), очередь, история с редактированием постов и единый раздел настроек конвейера.
- В dev-среде AI Studio фронтенд запускается через `server.ts` (порт 3000); в продакшене на VPS его раздаёт Python-сервер `worker/main.py` (порт 8000).
