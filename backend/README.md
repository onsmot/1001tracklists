# SetCast VPS Backend (`backend/`)

Standalone Python service for self-hosted deployment on a single VPS (Docker + Caddy).
A single process serves the built frontend (`dist/`), REST API (`/api/*`), Prometheus metrics (`/metrics`), Telegram webhook (`/webhook/telegram`), SQLite (WAL) database, and sequential background worker.

## Architecture Principles

- **Modular monolith with enforced boundaries:** code is split into layers (`core/`, `storage/`, `api/`, `observability/`) and domain modules (`modules/{catalog,audio,delivery,pipeline}/`), and `backend/tests/test_architecture_boundaries.py` automatically verifies there are no forbidden dependencies (including cross-module imports inside `modules/*`) or deep imports bypassing `__init__.py`.
- **Polymorphism and reuse:**
  - `backend/modules/audio/search/base.py`: abstract base class **`AudioSearchProvider` (ABC)** — unified search contract for `HearThisProvider`, `MixcloudProvider`, `ApplePodcastsProvider`, and parameterized **`YtDlpSearchProvider`** (SoundCloud and YouTube).
  - `backend/storage/base.py`: base **`BaseRepository`** and context manager **`LocalStore.transaction()`** over SQLite WAL with shared helpers (`execute_commit`, `fetch_one`, `fetch_all`, `get_setting_json/set_setting_json`, `get_json_model`, `delete_by_key`) inherited by all 4 repositories.
  - `backend/api/responses.py`: base **`BaseApiHandler`** providing reusable CORS, security headers, JSON reading/validation, auth checks, and safe static serving of `dist/`.
- **KISS & YAGNI:** standard `ThreadingHTTPServer` + SQLite WAL without PostgreSQL, Redis, or Celery — ideal for sequential audio processing on a single VPS.

## Structure

```text
backend/
├── main.py                      # VPS entry point (queue loop, webhook, SIGINT/SIGTERM)
├── entrypoint.sh                # container launcher (exec python -m backend.main)
├── requirements.txt             # Python dependencies
├── core/                        # config, models, auth, logging_setup, telemetry, utils
├── storage/                     # SQLite WAL, schema, transaction(), repositories
├── api/                         # REST API, Telegram webhook, SPA serving (BaseApiHandler)
├── observability/               # /metrics (Prometheus) and Grafana -> Telegram alerts
├── modules/
│   ├── catalog/                 # 1001Tracklists: parsing/, scraping/ (Camoufox), gha/
│   ├── audio/                   # search/ (AudioSearchProvider) and download/ (yt-dlp, ffmpeg)
│   ├── delivery/                # Telegram Bot API, MTProto (up to 2 GB), webhook, formatting
│   └── pipeline/                # queue (queue_order ASC), intake, tracked, gha_trigger
└── tests/                       # unit and architecture tests (unittest)
```

## Code Documentation (`docstrings`)

Docstrings follow Google style (`Args:`, `Returns:`, `Raises:`) and are published via **MkDocs + mkdocstrings** (`mkdocs.yml`):

```bash
pip install -r docs/requirements-docs.txt
mkdocs serve
# or build the static site:
mkdocs build
```

## Queue, Cache, and Anti-bot Protection

- **FIFO order:** new releases are enqueued strictly in 1001Tracklists page order (`queue_order ASC`).
- **Single-shot fetch:** each tracklist page is parsed once and stored in `tracklist_cache` (SQLite). Retries, restarts, `/api/inspect`, and `tracked_releases` checks reuse the cache and external audio search.
- **Global cooldown on `403 overuse`:** `RateLimitError` pauses the queue without burning `retry_count` or marking jobs `failed`.
- **Timecodes in Telegram:** rendered as plain text (never wrapped in `<code>`) so they remain clickable.

## Run and Test

```bash
# Build and start on VPS (behind Caddy on 127.0.0.1:8000)
docker compose -f deploy/docker-compose.yml up -d --build

# Logs and health check
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health

# Local syntax check and unit test suite
python3 -m py_compile $(find backend -name '*.py')
python3 -m unittest discover -s backend/tests -v
```
