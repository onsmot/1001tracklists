# Audio, cookies & `bgutil`

Diagnostics for audio search, downloading, and transcoding (`SoundCloud -> Apple Podcasts -> HearThis.at -> Direct -> YouTube -> Mixcloud`).

## 1. YouTube Requires a PO Token / `bot check` Errors

**Symptom:** YouTube downloads fail and `tracked_releases` accumulates posts without audio.

**Check `setcast-bgutil` (`127.0.0.1:4416`):**

```bash
docker ps --filter name=setcast-bgutil && docker logs --tail 50 setcast-bgutil
```

```bash
curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:4416/ping || curl -i --max-time 5 http://127.0.0.1:4416/
```

**Resolution:**
- Restart only `bgutil`:

```bash
docker compose -f deploy/docker-compose.yml restart bgutil
```

- Confirm `BGUTIL_BASE_URL=http://127.0.0.1:4416` is passed to `setcast`.
- Refresh YouTube/Mixcloud cookies in the UI (**Settings -> Cookies**).

## 2. Check `yt-dlp` and `ffmpeg` Versions

```bash
docker exec setcast sh -c "yt-dlp --version && ffmpeg -version | head -n 1"
```

## 3. Stale `tracked_releases`

Inspect how many releases are still awaiting audio or timecodes (7-day TTL):

```bash
docker exec setcast python3 -c "import sqlite3, json; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); total=c.execute('SELECT COUNT(*) FROM tracked_releases').fetchone()[0]; rows=c.execute('SELECT tracklist_id, updated_at, data FROM tracked_releases ORDER BY updated_at DESC LIMIT 10').fetchall(); print('total:', total); [print(r[0], r[1], 'hasAudio=' + str(json.loads(r[2]).get('hasAudio')), 'hasTimecodes=' + str(json.loads(r[2]).get('hasTimecodes'))) for r in rows]; c.close()"
```

## 4. Quick Audio & Timecode Log Check

```bash
docker logs --tail 250 setcast | grep -iE "yt-dlp|ffmpeg|bgutil|hearthis|mixcloud|soundcloud|tracked"
```

See also the provisioned dashboard **Grafana -> `setcast-audio-timecodes.json`** at `https://setcast.duckdns.org/logs/`.
