# SetCast VPS Backend (`backend/`)

Автономный Python-сервис для self-hosted запуска на одном VPS (Docker + Caddy).
Один процесс обслуживает статический фронтенд (`dist/`), REST API (`/api/*`), метрики (`/metrics`), вебхук Telegram (`/webhook/telegram`), базу SQLite (WAL) и последовательный фоновый воркер.

## Принципы архитектуры

- **Модульный монолит с проверяемыми границами:** код разбит на слои (`core/`, `storage/`, `api/`, `observability/`) и доменные модули (`modules/{catalog,audio,delivery,pipeline}/`), а `backend/tests/test_architecture_boundaries.py` автоматически проверяет отсутствие запрещённых зависимостей (включая границы между `modules/*`) и импортов в обход `__init__.py`.
- **Полиморфизм и переиспользование:**
  - `backend/modules/audio/search/base.py`: абстрактный класс **`AudioSearchProvider` (ABC)** — единый контракт поиска для `HearThisProvider`, `MixcloudProvider`, `ApplePodcastsProvider` и параметризованного **`YtDlpSearchProvider`** (SoundCloud и YouTube).
  - `backend/storage/base.py`: базовый **`BaseRepository`** и контекстный менеджер **`LocalStore.transaction()`** над SQLite WAL с общими методами `execute_commit`, `fetch_one`, `fetch_all`, `get_setting_json/set_setting_json`, `get_json_model`, `delete_by_key` — его наследуют все 4 репозитория.
  - `backend/api/responses.py`: базовый **`BaseApiHandler`** с переиспользуемыми CORS, security-заголовками, чтением/валидацией JSON, проверкой авторизации и безопасной раздачей `dist/`.
- **KISS & YAGNI:** стандартный `ThreadingHTTPServer` + SQLite WAL без PostgreSQL, Redis и Celery — оптимально для последовательной обработки аудио на одном VPS.

## Структура

```text
backend/
├── main.py                      # точка входа VPS (цикл очереди, вебхук, SIGINT/SIGTERM)
├── entrypoint.sh                # запуск контейнера (exec python -m backend.main)
├── requirements.txt             # зависимости Python
├── core/                        # config, models, auth, logging_setup, telemetry, utils
├── storage/                     # SQLite WAL, schema, transaction(), репозитории
├── api/                         # REST API, webhook Telegram, раздача SPA (BaseApiHandler)
├── observability/               # /metrics (Prometheus) и алерты Grafana → Telegram
├── modules/
│   ├── catalog/                 # 1001Tracklists: parsing/, scraping/ (Camoufox), gha/
│   ├── audio/                   # search/ (AudioSearchProvider) и download/ (yt-dlp, ffmpeg)
│   ├── delivery/                # Telegram Bot API, MTProto (до 2 ГБ), webhook, форматирование
│   └── pipeline/                # очередь (queue_order ASC), intake, tracked, gha_trigger
└── tests/                       # модульные и архитектурные тесты (unittest)
```

## Документация кода (`docstrings`)

Docstrings оформлены в формате Google style (`Args:`, `Returns:`, `Raises:`) и публикуются через **MkDocs + mkdocstrings** (`mkdocs.yml`):

```bash
pip install -r docs/requirements-docs.txt
mkdocs serve
# или сборка статического сайта:
mkdocs build
```

## Очередь, кэш и защита от антибота

- **Прямой порядок:** новые релизы ставятся строго по порядку со страницы 1001Tracklists (`queue_order ASC`).
- **Разовый сбор:** каждая страница треклиста считывается один раз и сохраняется в `tracklist_cache` (SQLite). Повторы, перезапуски, `/api/inspect` и проверка `tracked_releases` работают по кэшу и внешнему поиску.
- **Глобальная пауза при `403 overuse`:** `RateLimitError` ставит очередь на паузу без сжигания `retry_count` и без пометки задач `failed`.
- **Таймкоды в Telegram:** выводятся обычным текстом (не внутри `<code>`), чтобы оставались кликабельными.

## Запуск и тесты

```bash
# Сборка и запуск на VPS (за Caddy на 127.0.0.1:8000)
docker compose -f deploy/docker-compose.yml up -d --build

# Логи и проверка здоровья
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health

# Локальная проверка синтаксиса и всех модульных тестов
python3 -m py_compile $(find backend -name '*.py')
python3 -m unittest discover -s backend/tests -v
```
