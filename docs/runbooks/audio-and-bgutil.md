# Аудио, cookies и `bgutil`

Диагностика поиска, скачивания и транскодирования аудио (`SoundCloud → Apple Podcasts → HearThis.at → Direct → YouTube → Mixcloud`).

## 1. YouTube требует PO Token / ошибки `bot check`

**Симптом:** скачивание с YouTube падает, `tracked_releases` копит релизы без аудио.

**Проверка `setcast-bgutil` (`127.0.0.1:4416`):**

```bash
docker ps --filter name=setcast-bgutil && docker logs --tail 50 setcast-bgutil
```

```bash
curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:4416/ping || curl -i --max-time 5 http://127.0.0.1:4416/
```

**Решение:**
- Перезапустите только `bgutil`:

```bash
docker compose -f deploy/docker-compose.yml restart bgutil
```

- Проверьте, что в `setcast` передана переменная `BGUTIL_BASE_URL=http://127.0.0.1:4416`.
- Обновите YouTube/Mixcloud cookies в UI (**Настройки → Cookies**).

## 2. Проверка свежести `yt-dlp` и `ffmpeg`

```bash
docker exec setcast sh -c "yt-dlp --version && ffmpeg -version | head -n 1"
```

## 3. Зависшие `tracked_releases`

Посмотреть, сколько релизов ждут аудио или таймкоды (TTL 7 дней):

```bash
docker exec setcast python3 -c "import sqlite3, json; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); total=c.execute('SELECT COUNT(*) FROM tracked_releases').fetchone()[0]; rows=c.execute('SELECT tracklist_id, updated_at, data FROM tracked_releases ORDER BY updated_at DESC LIMIT 10').fetchall(); print('total:', total); [print(r[0], r[1], 'hasAudio=' + str(json.loads(r[2]).get('hasAudio')), 'hasTimecodes=' + str(json.loads(r[2]).get('hasTimecodes'))) for r in rows]; c.close()"
```

## 4. Быстрая проверка ошибок аудио и таймкодов в логах

```bash
docker logs --tail 250 setcast | grep -iE "yt-dlp|ffmpeg|bgutil|hearthis|mixcloud|soundcloud|tracked"
```

Также см. преднастроенный дашборд **Grafana → `setcast-audio-timecodes.json`** по адресу `https://setcast.duckdns.org/logs/`.
