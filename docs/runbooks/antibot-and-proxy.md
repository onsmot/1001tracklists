# Антибот, 403 и Camoufox

Как диагностировать и безопасно снимать блокировки `1001Tracklists` (`403 limited due to overuse`, `Cloudflare Turnstile`, `HTTP 206`).

## 1. Пауза очереди из-за `403 limited due to overuse`

**Симптом:** `RateLimitError` в логах, круговой таймер антибот-паузы на дашборде `setcast-metrics.json`. Это **штатная защита**: `retry_count` не сжигается и задачи не помечаются `failed`.

**Диагностика:**

```bash
docker logs --tail 200 setcast | grep -iE "403|overuse|ratelimit|cooldown|turnstile|camoufox|cf_clearance|lease"
```

Проверить состояние `enrich_cooldown_state` в SQLite (read-only):

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute(\"SELECT value FROM settings WHERE key='enrich_cooldown_state'\").fetchone()); c.close()"
```

**Что делать:**
1. Дайте таймеру паузы истечь — частые ручные ретраи только продлевают бан IP.
2. При повторяющемся `overuse` переведите режим `ENRICH_MODE` в `hybrid` (основной парсинг через GitHub Actions с fallback на локальный прокси) или снизьте частоту/лимит `enrichMaxAhead`.

## 2. Проверка прокси (`TRACKLISTS_PROXY_URL`)

Включая Tailscale-прокси в диапазоне `100.64.0.0/10`:

```bash
docker exec setcast python3 -c "import os, httpx; p=os.environ.get('TRACKLISTS_PROXY_URL',''); print('proxy:', bool(p)); r=httpx.get('https://api.ipify.org?format=json', proxy=p or None, timeout=10); print(r.status_code, r.text)"
```

!!! warning "Не включайте `ALLOW_DIRECT_PROXY_FALLBACK=true` без необходимости"
    Если прокси временно недоступен, прямой fallback засветит основной IP VPS на `1001Tracklists` и может ускорить `403 overuse`.

## 3. Проблемы с Camoufox / Turnstile

Если в логах видны сбои запуска браузерного fallback:

1. Убедитесь, что `ENABLE_BROWSER_FALLBACK=true` (значение по умолчанию) и в `deploy/docker-compose.yml` задан `shm_size: "1gb"`.
2. При ошибках загрузки challenge-фреймов попробуйте включить `CAMOUFOX_DISABLE_COOP=true` или `CAMOUFOX_GEOIP=true` (при использовании прокси из другого региона).
3. Проверьте доступную память контейнера:

```bash
docker stats --no-stream setcast setcast-bgutil
```

## 4. Сводка режимов `ENRICH_MODE`

| Режим | Где идёт сбор ленты | Где идёт обогащение деталей | Когда выбирать |
| --- | --- | --- | --- |
| `hybrid` | GitHub Actions (`setcast-collector.yml`) | GitHub Actions → fallback на VPS при антиботе | Рекомендуемый баланс для VPS |
| `external` | GitHub Actions | Только GitHub Actions | Если IP VPS жёстко ограничен |
| `local` | Локально на VPS | Локально на VPS (через `TRACKLISTS_PROXY_URL`) | Когда есть чистый резидентный / Tailscale-прокси |
