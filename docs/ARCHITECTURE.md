# SetCast Architecture

**SetCast** is a self-hosted system for monitoring new DJ sets on `1001Tracklists`, searching/downloading/transcoding audio, and publishing to a Telegram channel with support for files up to **2 GB** (via MTProto) and clickable timecodes.

The architecture is built as a **modular monolith** around a **single VPS with SQLite WAL** (single source of truth), two optional stateless workers in **GitHub Actions**, and a local observability stack (`Prometheus + Loki + Promtail + Grafana`).

---

## Architecture Diagram

```mermaid
flowchart TD
    subgraph UI["UI & Control"]
        FE["React SPA (frontend/src/)<br/>settings · queue · history"]
        TG_IN["Telegram Bot Webhook<br/>(/poll · /publish · forward mapping)"]
    end

    subgraph VPS["VPS (deploy/docker-compose.yml · backend/main.py)"]
        API["HTTP API (backend/api/)<br/>/api/* · /api/internal/* · SPA dist"]
        OBS["Observability (backend/observability/)<br/>/metrics · /api/internal/alerts/grafana"]
        DB[("SQLite WAL (backend/storage/)<br/>single source of truth · store.transaction()")]
        SCHED["Scheduler & Intake<br/>(backend/modules/pipeline/)"]
        SCRAPER["Catalog (backend/modules/catalog/)<br/>parsing · scraping · Camoufox"]
        PUB["Worker 3 — Publisher<br/>(strict queue_order ASC)"]
        MEDIA["Audio (backend/modules/audio/)<br/>search/ · download/ (yt-dlp · ffmpeg)"]
        TG_OUT["Delivery (backend/modules/delivery/)<br/>Bot API <= 48 MB · Telethon <= 2 GB"]
    end

    subgraph MON["Observability (deploy/monitoring/, 127.0.0.1)"]
        PROM["Prometheus + node-exporter<br/>scrapes /metrics & VPS"]
        LOKI["Promtail + Loki<br/>setcast & bgutil logs"]
        GRAF["Grafana (/logs/)<br/>3 dashboards + 12 alerts"]
    end

    subgraph GHA["GitHub Actions (stateless)"]
        W1["Worker 1 — Collector<br/>setcast-collector.yml (Last Added)"]
        W2["Worker 2 — Enricher & Tracked<br/>setcast-enricher.yml"]
    end

    subgraph EXT["External Services"]
        TL["1001Tracklists"]
        PROXY["Tailscale HTTP proxy<br/>(optional, VPS only)"]
        SRC["SoundCloud / HearThis / Apple / YouTube / Mixcloud"]
        TG["Telegram"]
    end

    FE <-->|"HTTPS Bearer session"| API
    TG_IN -->|"POST /webhook/telegram"| API
    API <--> DB
    API --> OBS
    SCHED <--> DB
    SCHED -.->|"workflow_dispatch"| W1
    SCHED -.->|"workflow_dispatch"| W2

    W1 -->|"GET /api/internal/config<br/>POST /api/internal/feed/ingest"| API
    W2 -->|"GET /api/internal/enrich/next<br/>POST /api/internal/enrich/result<br/>/api/internal/tracked/*"| API
    W1 <--> TL
    W2 <--> TL

    SCHED -->|"collector / enricher / tracked"| SCRAPER
    SCRAPER <-->|"via proxy or direct"| PROXY
    PROXY <--> TL

    PUB <--> DB
    PUB --> MEDIA
    MEDIA <--> SRC
    PUB --> TG_OUT
    TG_OUT <--> TG

    PROM -->|"GET 127.0.0.1:8000/metrics"| OBS
    LOKI -->|"Docker logs"| VPS
    GRAF <--> PROM
    GRAF <--> LOKI
    GRAF -->|"POST /api/internal/alerts/grafana"| OBS
```

---

## Modular Monolith Principles & Boundaries

- **Single process without extra brokers (KISS):** one Python service serves `dist/`, REST API, metrics, and the Telegram webhook, reads/writes SQLite WAL, and processes the background queue sequentially.
- **Strict package boundaries (`backend/tests/test_architecture_boundaries.py`):**
  - The pure layer `backend/core/` (`config`, `models`, `auth`, `logging_setup`, `telemetry`, `utils`) has no dependency on network, database, or domain modules.
  - Infrastructure layers (`storage/`, `observability/`, `api/`) and domain modules (`modules/catalog/`, `modules/audio/`, `modules/delivery/`, `modules/pipeline/`) communicate strictly along an acyclic graph and only through public `__init__.py` surfaces.
  - Inside `modules/`: `catalog` and `audio` are independent; `delivery` may only import `catalog`; orchestration (`pipeline`) connects `catalog`, `audio`, `delivery`, and `storage`.
- **Atomic writes (`store.transaction()`):** multi-table updates after publishing (history, `seen_tracklists`, `tracked_releases`) run inside a single SQLite transaction with automatic rollback on failure.

---

## Subsystems

### 1. VPS (`deploy/docker-compose.yml`, `backend/main.py`)
- Primary containers: `setcast` (Python HTTP server + built React `dist/` + background workers + Camoufox) and `setcast-bgutil` (YouTube PO Token provider on `127.0.0.1:4416`).
- **SQLite WAL (`backend/storage/`)** — single source of truth:
  - `settings` — `app_settings`, `autopoll_state`, `enrich_cooldown_state`, `feed_cache`, `feed_cursor`, YouTube/Mixcloud cookies, `mtproto_config`, `admin_auth_hash`, `telegram_channel_override`;
  - `jobs` — strict queue ordered by monotonic `queue_order ASC` with statuses `discovered -> scraping -> ready -> downloading -> transcoding -> uploading -> completed / failed`;
  - `tracklist_cache` — single-shot cache of parsed tracklist details;
  - `history` — releases published to the channel;
  - `tracked_releases` — follow-up tracking for posts missing audio or timecodes (7-day TTL);
  - `seen_tracklists` — deduplication;
  - `telegram_forwards` — mapping between channel posts and auto-forwarded messages in the linked discussion group;
  - `cue_points` — manual cue points.
- **HTTP API (`backend/api/`) & Observability (`backend/observability/`)**:
  - Public/admin `/api/*` (`admin_handlers.py`, `post_handlers.py`, `job_handlers.py`) and SPA serving from `dist/`.
  - Internal `/api/internal/*` (`internal_handlers.py`, protected by `Bearer INGEST_SECRET`) for GitHub Actions: `config`, `status`, `feed/ingest`, `enrich/next`, `enrich/result`, `tracked/next`, `tracked/result`.
  - Loopback-only `/metrics` (`backend/observability/metrics.py`) and alert receiver `POST /api/internal/alerts/grafana` (`backend/observability/alerts.py`).
  - Webhook `POST /webhook/telegram` (`X-Telegram-Bot-Api-Secret-Token`): stores `is_automatic_forward` and handles `/start`, `/help`, `/status`, `/queue`, `/poll`, `/publish <url>`.

### 2. Scraper & Anti-bot Bypass (`backend/modules/catalog/`)
- **`parsing/`** — pure HTML/RSS, timecode, and Mixcloud-link parsers with no network calls.
- **`scraping/scraper.py`** — unified HTTP client (`curl_cffi` -> `httpx` -> `urllib`) tagging calls by role (`collector`, `enricher`, `tracked`, `publisher`, `manual`), routing via `TRACKLISTS_PROXY_URL`, and applying escalating anti-bot backoff on `403 limited due to overuse`.
- **`scraping/browser_fetcher.py`** — automatic fallback to **Camoufox** under Xvfb (`headless="virtual"`), triggered on `Cloudflare Turnstile` / `Managed Challenge` / `HTTP 206`, saving `cf_clearance` + `User-Agent` for reuse by the HTTP client.

### 3. Stateless GitHub Actions (`backend/modules/catalog/gha/`)
- **Worker 1** (`.github/workflows/setcast-collector.yml`, `python -m backend.modules.catalog.gha.main --mode collect`): parses the `Last Added` feed (with AJAX pagination up to `collectorMaxEnqueue`) and posts items to `POST /api/internal/feed/ingest`.
- **Worker 2** (`.github/workflows/setcast-enricher.yml`, `python -m backend.modules.catalog.gha.main --mode enrich`): leases `discovered` jobs within `enrichMaxAhead`, enriches them, and refreshes up to `trackedMaxPerRun` items from `tracked_releases`.
- Live settings are fetched from the VPS (`GET /api/internal/config`), and scheduled runs are dispatched via `backend/modules/pipeline/gha_trigger.py` (`workflow_dispatch`).

### 4. `ENRICH_MODE` Modes (precedence: UI SQLite -> `.env`)
- `hybrid` — primary collection and parsing run in GitHub Actions; on anti-bot blocks, jobs fall back to the local VPS proxy (`enrich_prefer_local=True`).
- `external` — the VPS never contacts `1001Tracklists` directly; only GitHub Actions run against it.
- `local` — collection and enrichment run directly on the VPS (via `TRACKLISTS_PROXY_URL`, including Tailscale `100.64.0.0/10`).

### 5. Audio & Publishing (`backend/modules/audio/`, `backend/modules/delivery/`, `backend/modules/pipeline/`)
- **Worker 3 (Publisher)** strictly publishes the head job in `queue_order ASC`, never overtaking unfinished earlier sets.
- Source priority: `SoundCloud -> Apple Podcasts -> HearThis.at -> Direct -> YouTube -> Mixcloud` (plus polymorphic search via `AudioSearchProvider` in `backend/modules/audio/search/`).
- Files `<= 48 MB` are sent via Bot API (`bot_api.py`); files `> 48 MB` (up to `2 GB`) use Telethon (`mtproto_client.py`).
- Timecodes are emitted as plain text outside `<code>...</code>`; long tracklists are posted as comments under the auto-forwarded post.

### 6. Observability & Alerting (`deploy/monitoring/`)
- Five-container stack (`prometheus`, `node-exporter`, `loki`, `promtail`, `grafana`) bound strictly to `127.0.0.1` and exposed through Caddy (`deploy/Caddyfile.snippet`) under `/logs/` with mandatory Grafana login.
- **3 provisioned dashboards** (`deploy/monitoring/grafana/provisioning/dashboards/json/`):
  - `setcast-metrics.json` — worker health, active queue, anti-bot cooldown gauges, 1001Tracklists requests by role and Camoufox, RAM/DB/Caddy, VPS hardware;
  - `setcast-logs.json` — captcha summary (excluding false `overuse`), proxy failures, errors, component filter, and pipeline stages;
  - `setcast-audio-timecodes.json` — audio sources, storage volume, timecode completeness, `bgutil` logs, and tracked updates.
- **12 alert rules** (`deploy/monitoring/grafana/provisioning/alerting/`) send notifications to Telegram via `POST /api/internal/alerts/grafana` (API/worker down, `failed` jobs, stalled head-of-line > 2h, `overuse` spikes, disk > 85%, Telegram webhook and alert delivery errors, audio `http_403` spikes).

### 7. Frontend (`frontend/`, `contracts/types.ts`)
- React + Vite + Tailwind SPA organized into vertical slices (`app/`, `features/{feed,inspector,queue,history,settings}/`, `shared/`), with its own `package.json`, `index.html`, `vite.config.ts`, `tsconfig.json`, and `tests/`.
- In local development, Vite runs via `npm --prefix frontend run dev` using `frontend/vite.config.ts`; in production on the VPS, `deploy/Dockerfile` builds `frontend/dist` and serves it via `backend/main.py` (port 8000).
