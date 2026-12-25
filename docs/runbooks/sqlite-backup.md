# Backup & SQLite WAL

The `setcast.db` database runs in WAL mode inside the `setcast_data` Docker volume (`/app/data/setcast.db` inside the container).

## 1. Online Backup Without Downtime

**Symptom / task:** safely snapshot the database before an update or manual change.

```bash
docker exec setcast python3 -c "import sqlite3, pathlib, datetime; src=sqlite3.connect('/app/data/setcast.db'); dst=sqlite3.connect('/app/data/backup-' + datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S') + '.db'); src.backup(dst); dst.close(); src.close(); print('backup ok')"
```

Copy the latest backup from the container to the host:

```bash
docker exec setcast sh -c "ls -1t /app/data/backup-*.db | head -n 1" | xargs -I{} sh -c "docker cp setcast:{} ./backups/ && docker exec setcast rm -f {}"
```

*(If `setcast.db-wal` grows large, manually checkpoint it into the main file: `docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('/app/data/setcast.db'); print(c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()); c.close()"`.)*

**Integrity check:**

```bash
python3 -c "import glob, sqlite3; p=sorted(glob.glob('./backups/backup-*.db'))[-1]; c=sqlite3.connect(p); print(p, c.execute('PRAGMA integrity_check').fetchall()); c.close()"
```

## 2. Quick Read-Only Table Diagnostics

Inspect job status counts in `jobs`:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status ORDER BY status').fetchall()); c.close()"
```

Inspect the last 5 published releases and where each tracklist landed (`audio_caption` or `messages`):

```bash
docker exec setcast python3 -c "import sqlite3, json; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); [print(r[0], r[1], (json.loads(r[2]).get('telegramTracklistTarget') or {}).get('placement')) for r in c.execute('SELECT tracklist_id, published_at, data FROM history ORDER BY published_at DESC LIMIT 5')]; c.close()"
```

Inspect the count of stored Telegram comment forward mappings:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT COUNT(*) FROM telegram_forwards').fetchone()); c.close()"
```

## 3. Restore From Backup

1. Stop only the `setcast` container:

```bash
docker compose -f deploy/docker-compose.yml stop setcast
```

2. Verify integrity of the backup file and copy it over `setcast.db`, removing stale `-wal` and `-shm` files inside `setcast_data`:

```bash
docker run --rm -v 1001tracklists_setcast_data:/data -v "$(pwd)/backups:/backup:ro" alpine sh -c "cp /backup/backup-YYYYMMDD-HHMMSS.db /data/setcast.db && rm -f /data/setcast.db-wal /data/setcast.db-shm"
```

3. Start the service and verify `/api/health`:

```bash
docker compose -f deploy/docker-compose.yml start setcast && curl -fsS http://127.0.0.1:8000/api/health
```

!!! note "Volume name"
    The volume name comes from `name: 1001tracklists` in `deploy/docker-compose.yml` (`1001tracklists_setcast_data`). Check the exact name with `docker volume ls | grep setcast_data`.
