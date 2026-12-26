# Operational Runbooks

Practical guides in **"symptom -> diagnostics -> one-liner -> verification"** format. Every command is designed to run on a single line (no `\` continuations) from the repository root on the VPS.

## Quick Triage

| Symptom | Likely Cause | Go To |
| --- | --- | --- |
| Need to update the service or `/docs` portal after `git pull` | Container deploy / publishing `site/` | [Deploy & Update](deploy-and-update.md) |
| Need a database backup before migration or need to inspect records | SQLite WAL operations | [Backup & SQLite WAL](sqlite-backup.md) |
| Tracklist landed in audio caption instead of comments, or `/poll` fails | Webhook / `linked_chat_id` / `telegram_forwards` | [Telegram Webhook & Comments](telegram-webhook.md) |
| Queue paused, logs show `403 limited due to overuse` or `Turnstile` | 1001Tracklists anti-bot / proxy / Camoufox | [Anti-bot, 403 & Camoufox](antibot-and-proxy.md) |
| YouTube/Mixcloud downloads fail, `tracked_releases` stuck without audio | `setcast-bgutil`, cookies, or ffmpeg | [Audio, cookies & bgutil](audio-and-bgutil.md) |
| Plexamp library not updating, `vk-sync` skips albums 11+, or `vk_session_expired` | TelDrive `rclone mount`, Plex token, or Camoucat QR login | [Plexamp & VK Sync](plexamp-and-vk-sync.md) |
| Grafana alert fired or need to debug a flow locally | Metrics / Loki logs / VSCodium Debug Test | [Monitoring & Debugging](observability-and-debug.md) |

!!! danger "Golden rule of Docker"
    Never delete Compose named volumes — that permanently destroys `setcast_data` (SQLite WAL DB, history, cookies), Prometheus metrics, Loki logs, and Grafana state.
