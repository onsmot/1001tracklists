# SetCast

Автоматический мониторинг новых сетов на 1001tracklists.com, загрузка аудио (MP3/M4A) с обложкой и публикация в Telegram-канал с таймкодами и треклистом.

## Структура проекта

```text
setcast/
├── .github/workflows/           # Stateless GitHub Actions (collector / enricher)
├── backend/                     # Python VPS-сервис (HTTP API, SQLite WAL, воркер)
│   ├── core/                    # config, models, auth, logging_setup, utils
│   ├── storage/                 # SQLite WAL, schema, транзакции, репозитории
│   ├── api/                     # REST API, webhook Telegram, раздача SPA
│   ├── observability/           # /metrics (Prometheus) и Grafana-алерты
│   ├── modules/
│   │   ├── catalog/             # 1001Tracklists: parsing, scraping, Camoufox, gha/
│   │   ├── audio/               # поиск (search/) и загрузка/ffmpeg (download/)
│   │   ├── delivery/            # Telegram Bot API, MTProto, форматирование, webhook
│   │   └── pipeline/            # очередь, intake, tracked releases, gha_trigger
│   └── tests/                   # модульные и архитектурные тесты (unittest)
├── frontend/                    # React + Vite + TypeScript SPA
│   ├── package.json
│   ├── index.html
│   ├── vite.config.ts
│   ├── tsconfig.json
│   ├── src/
│   │   ├── app/                 # App, main, AuthGate, SidebarNav
│   │   ├── features/            # feed, inspector, queue, history, settings
│   │   └── shared/              # общие компоненты, хуки, утилиты, api-клиент
│   └── tests/                   # тесты утилит фронта (node:test)
├── contracts/                   # общие типы между backend и frontend (types.ts)
├── deploy/                      # Dockerfile, docker-compose.yml, Caddyfile, monitoring/
├── docs/                        # архитектура и планы
├── package.json                 # корневая обёртка для AI Studio / npm workspaces
├── server.ts                    # dev-сервер для превью в AI Studio (in-memory API)
└── .env.example                 # список переменных окружения
```

## Деплой на VPS

```bash
cp .env.example .env
# заполнить переменные в .env

docker compose -f deploy/docker-compose.yml config
docker compose -f deploy/docker-compose.yml up -d --build
```

Проверка здоровья и логов:

```bash
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health
```

## Тесты и проверки

```bash
# Бэкенд (Python)
python3 -m py_compile $(find backend -name '*.py')
python3 -m unittest discover -s backend/tests -v

# Фронтенд (TypeScript / Vite / node:test)
npm run lint
npm run build
npm test
```

## Документация

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — обзор архитектуры и потоков данных ([диаграмма](docs/architecture.mmd))
- [backend/README.md](backend/README.md) — модульный Python-бэкенд, SQLite WAL, очередь и тесты
- [frontend/README.md](frontend/README.md) — структура React SPA, команды сборки и тесты
