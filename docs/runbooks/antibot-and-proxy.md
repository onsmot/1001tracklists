# Anti-bot, 403 & Camoufox

How to diagnose and safely recover from `1001Tracklists` blocks (`403 limited due to overuse`, `Cloudflare Turnstile`, `HTTP 206`).

## 1. Queue Paused Due to `403 limited due to overuse`

**Symptom:** `RateLimitError` in logs and an active cooldown gauge on `setcast-metrics.json`. This is **expected protection**: `retry_count` is not burned and jobs are not marked `failed`.

**Diagnostics:**

```bash
docker logs --tail 200 setcast | grep -iE "403|overuse|ratelimit|cooldown|turnstile|camoufox|cf_clearance|lease"
```

Inspect `enrich_cooldown_state` in SQLite (read-only):

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute(\"SELECT value FROM settings WHERE key='enrich_cooldown_state'\").fetchone()); c.close()"
```

**Action:**
1. Let the cooldown timer expire — frequent manual retries only extend the IP ban.
2. If `overuse` keeps recurring, switch `ENRICH_MODE` to `hybrid` (primary parsing via GitHub Actions with VPS proxy fallback) or reduce `enrichMaxAhead`.

## 2. Testing the Proxy (`TRACKLISTS_PROXY_URL`)

Including Tailscale proxies in the `100.64.0.0/10` range:

```bash
docker exec setcast python3 -c "import os, httpx; p=os.environ.get('TRACKLISTS_PROXY_URL',''); print('proxy:', bool(p)); r=httpx.get('https://api.ipify.org?format=json', proxy=p or None, timeout=10); print(r.status_code, r.text)"
```

!!! warning "Do not enable `ALLOW_DIRECT_PROXY_FALLBACK=true` unless required"
    If the proxy is temporarily down, direct fallback exposes the VPS IP directly to `1001Tracklists` and can trigger faster `403 overuse` blocks.

## 3. Camoufox / Turnstile Issues

If logs show browser fallback launch failures:

1. Verify `ENABLE_BROWSER_FALLBACK=true` (default) and `shm_size: "1gb"` is configured for `camoucat` in `docker-compose.yml`.
2. If challenge iframes fail to load, try enabling `CAMOUFOX_DISABLE_COOP=true` or `CAMOUFOX_GEOIP=true` (when using a proxy in another region).
3. Check available container memory:

```bash
docker stats --no-stream setcast setcast-bgutil
```

## 4. `ENRICH_MODE` Summary

| Mode | Feed Collection | Detail Enrichment | When to Choose |
| --- | --- | --- | --- |
| `hybrid` | GitHub Actions (`setcast-collector.yml`) | GitHub Actions -> VPS fallback on anti-bot | Recommended balance for VPS |
| `external` | GitHub Actions | GitHub Actions only | When the VPS IP is strictly rate-limited |
| `local` | Locally on VPS | Locally on VPS (via `TRACKLISTS_PROXY_URL`) | When you have a clean residential / Tailscale proxy |
