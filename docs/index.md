# SetCast Docs

Unified technical documentation portal for **SetCast** — a self-hosted system for monitoring DJ sets on `1001Tracklists`, downloading audio, and publishing to **Plexamp / TG Drive** (with optional Telegram channel publishing, Telegram bot commands, Grafana alerts, and a standalone **vk-sync** worker for VK public tracks and full albums).

<div class="grid cards" markdown>

-   :material-sitemap: **Architecture & Flows**

    ---

    Modular monolith design, package boundaries, 4 Mermaid sequence diagrams for key flows, SQLite WAL schema, and `.env` reference.

    [:octicons-arrow-right-24: Architecture overview](ARCHITECTURE.md) · [Flow map](CODE_MAP.md) · [Dependency graphs](architecture/dependencies.md)

-   :material-language-python: **Backend API (Python)**

    ---

    Auto-generated reference via `mkdocstrings`: signatures, types, Google-style `Args/Returns/Raises`, examples, and source code.

    [:octicons-arrow-right-24: Open reference](reference/backend/index.md)

-   :material-language-typescript: **Frontend API (TypeScript)**

    ---

    React SPA, state hooks, API clients, and shared contracts (`contracts/types.ts`) exported via TypeDoc.

    [:octicons-arrow-right-24: Open reference](reference/frontend/index.md)

-   :material-book-open-variant: **Operational Runbooks**

    ---

    Step-by-step guides in "symptom -> diagnostics -> one-liner -> verification" format for deployment, SQLite, Telegram, anti-bot, and monitoring.

    [:octicons-arrow-right-24: Open runbooks](runbooks/index.md)

</div>

## System Context

```mermaid
flowchart LR
    UI["React SPA<br/>(frontend/src/)"] <-->|"HTTPS Bearer"| API["SetCast VPS<br/>(backend/main.py)"]
    TG["Telegram<br/>Bot API / MTProto"] <-->|"webhook + send"| API
    API <--> DB[("SQLite WAL<br/>data/setcast.db")]
    API <--> SCR["1001Tracklists<br/>HTTP / Camoucat"]
    API <--> AUD["Audio sources<br/>+ bgutil (4416)"]
    API --> PLEX["Plexamp / TG Drive<br/>(/music/sets)"]
    VK["vk-sync worker<br/>(VK API + ffmpeg)"] --> PLEX_VK["Plexamp / TG Drive<br/>(/music/vk)"]
    VK -.->|"11+ track playlists"| CAT["Camoucat (8191)<br/>VK QR session"]
    GHA["GitHub Actions<br/>Collector / Enricher"] -.->|"/api/internal/*"| API
    OBS["Prometheus + Loki<br/>+ Grafana (/logs/)"] <-->|"metrics / alerts"| API
```

## Quick Portal Rebuild

Documentation is built manually without bloating the production Docker image:

```bash
# 1. Install docs tooling (once inside .venv)
.venv/bin/pip install -r docs/requirements-docs.txt

# 2. Generate Frontend API (TypeDoc -> Markdown) and build the unified site (MkDocs Material)
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json && .venv/bin/mkdocs build --strict

# 3. Publish to /srv/setcast-docs (one-liner for VPS)
sudo mkdir -p /srv/setcast-docs && sudo rm -rf /srv/setcast-docs/* && sudo cp -r site/. /srv/setcast-docs/ && sudo chmod -R a+rX /srv/setcast-docs
```

!!! tip "Global search across the portal"
    Use the top search bar (++slash++ or ++s++) to instantly find Python/TypeScript functions, SQLite tables, `.env` variables, and runbook commands.

!!! note "Related sections"
    - [Function and flow map (`CODE_MAP.md`)](CODE_MAP.md) — quick "who calls whom" cheat sheet for debugging.
    - [SQLite WAL schema](architecture/database.md) — tables, indexes, migrations, and transactions.
    - [Dependency graphs (`pydeps`)](architecture/dependencies.md) — 15 SVG import diagrams covering `backend/` packages and subpackages.
    - [`.env` reference](architecture/env-config.md) — all environment variables and defaults.
