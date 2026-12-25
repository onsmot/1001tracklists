# Environment Variable Reference (`.env`)

All variables below are read through centralized helpers in `backend/core/config.py` (`env_str`, `env_bool`, `env_int`) or passed into containers via `deploy/docker-compose.yml`.

!!! info "Configuration precedence"
    Values saved through the web UI in SQLite (`settings`) override `.env` variables for UI-editable options (for example, Telegram channel or pipeline settings).

## 1. Server, Paths & Security

| Variable | Default | Description |
| --- | --- | --- |
| `HOST` | `0.0.0.0` (compose: `127.0.0.1`) | Interface the `backend/main.py` HTTP server binds to. |
| `PORT` | `8000` | HTTP server port (`1..65535`). |
| `DATA_DIR` | `/app/data` | Directory storing the SQLite WAL database, cookies, and temporary files. |
| `DIST_DIR` | `/app/dist` | Path to the built frontend (`frontend/dist`). |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `ADMIN_SECRET` | `""` | Admin secret for panel sign-in and session verification. |
| `INGEST_SECRET` | `""` | Bearer token protecting internal `/api/internal/*` endpoints (GitHub Actions and internal integrations). |
| `ALLOWED_ORIGIN` | `""` | Allowed CORS origin (e.g., `https://setcast.duckdns.org`). |
| `ALLOW_IFRAME` | `false` | Allow embedding the admin panel inside an `<iframe>` (by default `X-Frame-Options: DENY` is sent). |
| `PUBLIC_BASE_URL` | `""` | Public HTTPS base URL of the service (used when registering the Telegram webhook). |
| `DISABLE_HMR` | `""` | Development flag used to disable HMR. |

## 2. Pipeline, 1001Tracklists, Proxy & Camoufox

| Variable | Default | Description |
| --- | --- | --- |
| `ENRICH_MODE` | `local` | Collection/enrichment mode: `local` (VPS only), `hybrid` (GHA with VPS fallback on anti-bot), `external` (GHA only; manual retry resets jobs to `discovered`). |
| `MAX_PER_RUN` | `8` | Max jobs per pass (`1..30`). |
| `TRACKLISTS_PROXY_URL` | `""` | HTTP/SOCKS proxy for 1001Tracklists requests (including Tailscale `100.64.0.0/10`). |
| `ALLOW_DIRECT_PROXY_FALLBACK` | `false` | Whether to allow direct requests without a proxy when the proxy is unreachable. |
| `ENABLE_BROWSER_FALLBACK` | `true` | Enable automatic Camoufox (Xvfb) fallback on Cloudflare Turnstile / HTTP 206. |
| `CAMOUFOX_GEOIP` | `false` | Match Camoufox geolocation/timezone to the proxy IP. |
| `CAMOUFOX_DISABLE_COOP` | `false` | Disable COOP isolation in Camoufox if Turnstile resolution fails. |

## 3. GitHub Actions (Stateless Workers)

| Variable | Default | Description |
| --- | --- | --- |
| `GITHUB_TOKEN` | `""` | Token with `workflow_dispatch` permission for triggering workers from the VPS. |
| `GITHUB_REPO` | `""` | Repository in `owner/repo` format. |
| `GITHUB_BRANCH` | `main` | Branch where workflows are dispatched. |
| `GITHUB_WORKFLOW_FILE` | `setcast-collector.yml` | Workflow filename for Worker 1 (Collector). |
| `GITHUB_ENRICHER_WORKFLOW_FILE` | `setcast-enricher.yml` | Workflow filename for Worker 2 (Enricher & Tracked). |
| `VPS_BASE_URL` | `""` | VPS URL for GitHub Actions callbacks (stored in GHA Secrets). |

## 4. Telegram (Bot API, Webhook & MTProto up to 2 GB)

| Variable | Default | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | `""` | Bot token from `@BotFather`. |
| `TELEGRAM_CHANNEL_ID` | `""` | Target channel (`@username` or numeric ID like `-100...`). |
| `TELEGRAM_WEBHOOK_SECRET` | `""` | Value of `X-Telegram-Bot-Api-Secret-Token` validated on `POST /webhook/telegram`. |
| `TELEGRAM_ADMIN_CHAT_ID` | `""` | Chat/user ID for admin commands and Grafana alerts (comma-separated list supported). |
| `TELEGRAM_API_ID` | `""` | Telegram app API ID (for MTProto / Telethon, files > 48 MB). |
| `TELEGRAM_API_HASH` | `""` | Telegram app API Hash (for MTProto / Telethon). |
| `TELEGRAM_MTPROTO_SESSION` | `""` | Telethon `StringSession` value. |

## 5. Audio & YouTube PO Token (`bgutil`)

| Variable | Default | Description |
| --- | --- | --- |
| `BGUTIL_BASE_URL` | `http://127.0.0.1:4416` (compose) | Local address of the `setcast-bgutil` container for generating YouTube PO Tokens. |

## 6. Observability (Grafana)

| Variable | Default | Description |
| --- | --- | --- |
| `GRAFANA_ADMIN_USER` | `admin` | Grafana admin username. |
| `GRAFANA_ADMIN_PASSWORD` | *required* | Grafana password (compose refuses to start without it). |
| `GRAFANA_PORT` | `3001` | Local Grafana port (`127.0.0.1:3001`, proxied by Caddy at `/logs/`). |
| `GRAFANA_ROOT_URL` | `https://setcast.duckdns.org/logs/` | External Grafana URL including the `/logs/` subpath. |

!!! danger "Secrets"
    Never commit `.env` to Git. Only the empty template `.env.example` belongs in the repository.
