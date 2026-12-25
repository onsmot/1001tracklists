# Бэкап и SQLite WAL

База `setcast.db` работает в режиме WAL внутри Docker volume `setcast_data` (внутри контейнера: `/app/data/setcast.db`).

## 1. Онлайн-бэкап без остановки сервиса

**Симптом / задача:** нужно безопасно снять копию базы перед обновлением или ручной правкой.

```bash
docker exec setcast python3 -c "import sqlite3, pathlib, datetime; src=sqlite3.connect('/app/data/setcast.db'); dst=sqlite3.connect('/app/data/backup-' + datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S') + '.db'); src.backup(dst); dst.close(); src.close(); print('backup ok')"
```

Скопировать последний бэкап из контейнера на хост:

```bash
docker exec setcast sh -c "ls -1t /app/data/backup-*.db | head -n 1" | xargs -I{} sh -c "docker cp setcast:{} ./backups/ && docker exec setcast rm -f {}"
```

*(При разрастании `setcast.db-wal` можно вручную сбросить его в основной файл: `docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('/app/data/setcast.db'); print(c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()); c.close()"`.)*

**Проверка целостности:**

```bash
python3 -c "import glob, sqlite3; p=sorted(glob.glob('./backups/backup-*.db'))[-1]; c=sqlite3.connect(p); print(p, c.execute('PRAGMA integrity_check').fetchall()); c.close()"
```

## 2. Быстрая read-only диагностика таблиц

Посмотреть распределение статусов в очереди `jobs`:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status ORDER BY status').fetchall()); c.close()"
```

Посмотреть последние 5 опубликованных релизов и куда ушёл треклист (`audio_caption` или `messages`):

```bash
docker exec setcast python3 -c "import sqlite3, json; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); [print(r[0], r[1], (json.loads(r[2]).get('telegramTracklistTarget') or {}).get('placement')) for r in c.execute('SELECT tracklist_id, published_at, data FROM history ORDER BY published_at DESC LIMIT 5')]; c.close()"
```

Посмотреть число сохранённых forward-связок для комментариев Telegram:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT COUNT(*) FROM telegram_forwards').fetchone()); c.close()"
```

## 3. Восстановление из бэкапа

1. Остановите только контейнер `setcast`:

```bash
docker compose -f deploy/docker-compose.yml stop setcast
```

2. Проверьте целостность резервного файла и скопируйте его поверх `setcast.db`, удалив старые `-wal` и `-shm` файлы внутри тома `setcast_data`:

```bash
docker run --rm -v 1001tracklists_setcast_data:/data -v "$(pwd)/backups:/backup:ro" alpine sh -c "cp /backup/backup-YYYYMMDD-HHMMSS.db /data/setcast.db && rm -f /data/setcast.db-wal /data/setcast.db-shm"
```

3. Запустите сервис и проверьте `/api/health`:

```bash
docker compose -f deploy/docker-compose.yml start setcast && curl -fsS http://127.0.0.1:8000/api/health
```

!!! note "Имя volume"
    Имя тома формируется из `name: 1001tracklists` в `deploy/docker-compose.yml` (`1001tracklists_setcast_data`). Проверить точное имя можно командой `docker volume ls | grep setcast_data`.
