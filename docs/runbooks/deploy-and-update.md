# Deploy & Update

Guide for initial startup, routine container updates on the VPS, and publishing the documentation portal at `https://setcast.duckdns.org/docs`.

## 1. Initial Launch on VPS

- **Step 1 (config):** create `.env` from the template and fill in required variables (see [`.env` Reference](../architecture/env-config.md)):

```bash
cp .env.example .env && nano .env
```

- **Step 2 (validate and start the stack):**

```bash
docker compose -f deploy/docker-compose.yml config && docker compose -f deploy/docker-compose.yml up -d --build
```

- **Verification:**

```bash
docker ps --format "table {{.Names}}\t{{.Status}}" && curl -fsS http://127.0.0.1:8000/api/health
```

## 2. Routine Update After `git pull`

1. Before a major update, take an online SQLite WAL backup (see [Backup & SQLite WAL](sqlite-backup.md)).
2. Pull changes and rebuild only the required service (usually `setcast`):

```bash
git pull --ff-only && docker compose -f deploy/docker-compose.yml up -d --build setcast
```

3. Check recent logs and healthcheck:

```bash
docker logs --tail 60 setcast && curl -fsS http://127.0.0.1:8000/api/health
```

## 3. Publishing the Documentation Portal (`/docs`)

The portal is built locally on the VPS (or in dev) without changing the production Docker image:

```bash
.venv/bin/pip install -r docs/requirements-docs.txt
```

```bash
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json && .venv/bin/mkdocs build --strict
```

```bash
sudo mkdir -p /srv/setcast-docs && sudo rm -rf /srv/setcast-docs/* && sudo cp -r site/. /srv/setcast-docs/ && sudo chmod -R a+rX /srv/setcast-docs
```

### Wiring `/docs` into Caddy (one-time)

1. Generate a bcrypt password hash:

```bash
caddy hash-password
```

2. Uncomment the `/docs` block in `/etc/caddy/Caddyfile` (reference: `deploy/Caddyfile.snippet`) and replace `$2a$14$REPLACE_WITH_HASH` with your hash.
3. Validate and reload with zero downtime:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

- **Verification:** open `https://setcast.duckdns.org/docs` — the browser should prompt for `basic_auth` credentials and render the portal home page.

!!! warning "If `caddy validate` complains"
    Make sure the `handle_path /docs/*` block sits **above** the catch-all `handle { reverse_proxy 127.0.0.1:8000 }`, otherwise `/docs` requests fall through to the SPA router in `backend/main.py`.
