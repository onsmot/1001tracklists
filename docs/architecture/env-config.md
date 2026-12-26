# Environment Variable Reference (`.env`)

All variables below are read through centralized helpers in `backend/core/config.py` (`env_str`, `env_bool`, `env_int`) or passed into containers via `docker-compose.yml`.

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
| `CAMOUFOX_GEOIP` | `false` | Legacy fallback for `CAMOUCAT_GEOIP`. |
| `CAMOUFOX_DISABLE_COOP` | `false` | Legacy fallback for `CAMOUCAT_DISABLE_COOP`. |
| `CAMOUCAT_BASE_URL` | `http://127.0.0.1:8191` (compose) | Loopback URL of the `setcast-camoucat` sidecar (used by both `setcast` and `vk-sync`). |
| `CAMOUCAT_AUTH_TOKEN` | `""` | Optional bearer token checked via `X-Camoucat-Token` on Camoucat endpoints (`/fetch`, `/vk/*`). |
| `CAMOUCAT_DATA_DIR` | `/data` (compose) | Persistent directory inside `setcast-camoucat` storing `vk_storage_state.json`. |
| `CAMOUCAT_GEOIP` | `false` | Match Camoucat geolocation/timezone to the proxy IP. |
| `CAMOUCAT_DISABLE_COOP` | `false` | Disable COOP isolation in Camoucat if Turnstile resolution fails. |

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
| `TELEGRAM_BOT_TOKEN` | `""` | Bot token from `@BotFather` (still used for commands and alerts in Plexamp-only mode). |
| `TELEGRAM_CHANNEL_ID` | `""` | Target channel (`@username` or numeric ID like `-100...`; optional in Plexamp-only mode). |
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

## 7. Plexamp & TG Drive (`rclone_mount`)

| Variable | Default | Description |
| --- | --- | --- |
| `PLEX_URL` | `""` | Plex server URL reachable from Docker (`http://127.0.0.1:32400` in host network mode). |
| `PLEX_TOKEN` | `""` | Persistent Plex token (`PlexOnlineToken` from `Preferences.xml`). |
| `PLEX_SETS_SECTION_ID` | `""` | Plex Music library section ID for DJ sets (`/music/sets`). |
| `PLEX_VK_SECTION_ID` | `""` | Plex Music library section ID for synced VK tracks (`/music/vk`). |
| `PLEX_SETS_SUBDIR` | `sets` | Subdirectory under `TGDRIVE_MUSIC_PATH` for DJ sets. |
| `PLEX_SETS_MOUNT_PATH` | `/music/sets` | Mount path inside the Plex container used for partial refresh URLs. |
| `PLEX_VK_SUBDIR` | `vk` | Subdirectory under `TGDRIVE_MUSIC_PATH` for VK tracks. |
| `PLEX_VK_MOUNT_PATH` | `/music/vk` | Mount path inside the Plex container used for partial refresh URLs. |
| `TGDRIVE_MODE` | `rclone_mount` | Storage mode (`rclone_mount` or `teldrive_api`). |
| `TGDRIVE_MUSIC_PATH` | `/mnt/teldrive-music` (compose) | Host `rclone mount` path bind-mounted with `:rslave` into `setcast` and `vk-sync`. |
| `RCLONE_RC_URL` | `""` | Optional `rclone rc` endpoint to call `/vfs/refresh` after writes. |
| `TELDRIVE_URL` | `""` | TelDrive API URL (when `TGDRIVE_MODE=teldrive_api`). |
| `TELDRIVE_TOKEN` | `""` | TelDrive API token. |
| `TELDRIVE_ROOT_PATH` | `""` | TelDrive root path. |

## 8. VK Sync (`services/vk-sync/`)

| Variable | Default | Description |
| --- | --- | --- |
| `VK_SERVICE_TOKEN` | `""` | Personal VK service token from `dev.vk.com` (used for `wall.get` and `wall.getById`). |
| `VK_API_VERSION` | `5.199` | VK API version. |
| `VK_PUBLIC_IDS` | `""` | Comma-separated negative owner IDs (e.g. `-31352730`) or screen names. |
| `VK_PROXY_URL` | `""` | Optional HTTP/SOCKS proxy for VK requests. |
| `VK_SYNC_INTERVAL_MIN` | `30` | Poll interval in minutes (`1..1440`). |
| `VK_MAX_TRACKS_PER_RUN` | `20` | Max new tracks downloaded per cycle (`1..200`). |
| `VK_MIN_DURATION_SEC` | `60` | Minimum track duration filter in seconds. |
| `VK_MAX_DURATION_SEC` | `1500` | Maximum track duration filter in seconds (excludes long mixes/sets). |
| `VK_MAX_RELEASE_AGE_DAYS` | `365` | Skip retro releases older than N days based on parsed `Release Date:` (`0` disables). |
| `VK_SKIP_EXTENDED` | `1` | Skip tracks matching `\bextended\b`. |
| `VK_SKIP_POSTS_WITH_VIDEO` | `0` | When `1`, skip any post that includes a `video` attachment. |
| `FFMPEG_BIN` | `ffmpeg` | Binary used to convert HLS `.m3u8` playlist streams to 320 kbps MP3. |

!!! danger "Secrets"
    Never commit `.env` to Git. Only the empty template `.env.example` belongs in the repository. Also never paste `VK_SERVICE_TOKEN`, `PLEX_TOKEN`, or `vk_storage_state.json` into logs or chat.
