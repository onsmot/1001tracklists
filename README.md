# SetCast

Automated monitoring of new sets on 1001tracklists.com, audio downloading (MP3/M4A) with cover art, and publishing to **Plexamp / TG Drive** (with optional Telegram channel publishing, plus Telegram bot commands and Grafana alerts). Also includes a standalone **vk-sync** worker for syncing VK public tracks and full albums into Plexamp.

## Project Structure

```text
setcast/
├── .github/workflows/           # Stateless GitHub Actions (collector / enricher)
├── backend/                     # Python VPS service (HTTP API, SQLite WAL, worker)
│   ├── core/                    # config, models, auth, logging_setup, utils
│   ├── storage/                 # SQLite WAL, schema, transactions, repositories
│   ├── api/                     # REST API, Telegram webhook, SPA static serving
│   ├── observability/           # /metrics (Prometheus) and Grafana alerts
│   ├── modules/
│   │   ├── catalog/             # 1001Tracklists: parsing, scraping, Camoufox, gha/
│   │   ├── audio/               # search (search/) and download/ffmpeg (download/)
│   │   ├── delivery/            # Telegram Bot API, MTProto, Plexamp/TG Drive, webhook
│   │   └── pipeline/            # queue, intake, tracked releases, gha_trigger
│   └── tests/                   # unit and architecture tests (unittest)
├── frontend/                    # React + Vite + TypeScript SPA
│   ├── package.json
│   ├── index.html
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── src/
│   │   ├── app/                 # App, main, AuthGate, SidebarNav
│   │   ├── features/            # feed, inspector, queue, history, settings
│   │   └── shared/              # shared components, hooks, utils, api client
│   └── tests/                   # frontend utility tests (node:test)
├── contracts/                   # shared types between backend and frontend (types.ts)
├── services/                    # camoucat/ (Turnstile + VK QR playlist), vk-sync/, monitoring/, Caddyfile.snippet
├── Dockerfile                   # Multi-stage build (frontend dist + backend)
├── docker-compose.yml           # Compose stack (setcast, bgutil, camoucat, vk-sync, monitoring)
├── docs/                        # architecture, API reference, and runbooks
└── .env.example                 # environment variable template
```

## Deploy on VPS

```bash
cp .env.example .env
# populate variables in .env

docker compose config
docker compose up -d --build
```

Health check and logs:

```bash
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health
```

## Tests and Checks

```bash
# Backend (Python)
python3 -m py_compile $(find backend -name '*.py') services/camoucat/service.py services/vk-sync/sync.py
python3 -m unittest discover -s backend/tests -v
python3 -m unittest services/vk-sync/test_sync.py -v

# Frontend (TypeScript / Vite / node:test)
npm --prefix frontend run lint
npm --prefix frontend run build
npm --prefix frontend test
```

## Documentation

- [docs/index.md](docs/index.md) — unified documentation portal (`MkDocs Material + mkdocstrings + TypeDoc`, built via `mkdocs build`)
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — architecture overview
- [docs/CODE_MAP.md](docs/CODE_MAP.md) — concise map of functions and execution flows
- [docs/runbooks/index.md](docs/runbooks/index.md) — runbooks for deployment, Plexamp & VK sync, SQLite WAL, Telegram, anti-bot, and debugging
- [backend/README.md](backend/README.md) — modular Python backend, SQLite WAL, queue, and tests
- [frontend/README.md](frontend/README.md) — React SPA structure, build commands, and tests
