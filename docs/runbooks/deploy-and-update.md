# Деплой и обновление

Инструкция для первичного запуска, штатного обновления контейнеров на VPS и публикации портала документации на `https://setcast.duckdns.org/docs`.

## 1. Первичный запуск на VPS

- **Шаг 1 (конфиг):** создайте `.env` из шаблона и заполните обязательные переменные (см. [Справочник `.env`](../architecture/env-config.md)):

```bash
cp .env.example .env && nano .env
```

- **Шаг 2 (проверка и запуск стека):**

```bash
docker compose -f deploy/docker-compose.yml config && docker compose -f deploy/docker-compose.yml up -d --build
```

- **Проверка:**

```bash
docker ps --format "table {{.Names}}\t{{.Status}}" && curl -fsS http://127.0.0.1:8000/api/health
```

## 2. Штатное обновление после `git pull`

1. Перед крупным обновлением сделайте онлайн-бэкап SQLite WAL (см. [Бэкап SQLite WAL](sqlite-backup.md)).
2. Подтяните изменения и пересоберите только нужный сервис (обычно `setcast`):

```bash
git pull --ff-only && docker compose -f deploy/docker-compose.yml up -d --build setcast
```

3. Проверьте последние логи и healthcheck:

```bash
docker logs --tail 60 setcast && curl -fsS http://127.0.0.1:8000/api/health
```

## 3. Публикация портала документации (`/docs`)

Портал собирается локально на VPS (или в dev-окружении) без изменения боевого Docker-образа:

```bash
.venv/bin/pip install -r docs/requirements-docs.txt
```

```bash
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json && .venv/bin/mkdocs build --strict
```

```bash
sudo mkdir -p /srv/setcast-docs && sudo rm -rf /srv/setcast-docs/* && sudo cp -r site/. /srv/setcast-docs/ && sudo chmod -R a+rX /srv/setcast-docs
```

### Подключение `/docs` в Caddy (один раз)

1. Сгенерируйте bcrypt-хэш пароля:

```bash
caddy hash-password
```

2. Раскомментируйте блок `/docs` в `/etc/caddy/Caddyfile` (эталон: `deploy/Caddyfile.snippet`) и вставьте свой хэш вместо `$2a$14$REPLACE_WITH_HASH`.
3. Проверьте и примените конфиг без простоя:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

- **Проверка:** откройте `https://setcast.duckdns.org/docs` — браузер должен запросить логин/пароль `basic_auth` и открыть главную страницу портала.

!!! warning "Если `caddy validate` ругается"
    Убедитесь, что блок `handle_path /docs/*` стоит **выше** общего `handle { reverse_proxy 127.0.0.1:8000 }`, иначе запросы на `/docs` уйдут в SPA-роутер `backend/main.py`.
