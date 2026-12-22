# SetCast VPS Backend (`worker/`)

Автономный Python-сервис для self-hosted запуска на одном VPS (Docker + Caddy).
Один процесс обслуживает статический фронтенд (`dist/`), REST API (`/api/*`), вебхук Telegram (`/webhook/telegram`), базу SQLite (WAL) и последовательный фоновый воркер.

## Принципы архитектуры

- **Компактные подпакеты (~50–400 строк на файл):** каждая предметная область разнесена на отдельные читаемые модули внутри подпакета (`store/`, `search/`, `parsing/`, `media/`, `telegram/`, `http_api/`).
- **Полиморфизм и переиспользование:**
  - `worker/search/base.py`: абстрактный класс **`AudioSearchProvider` (ABC)** — единый контракт поиска для `HearThisProvider`, `MixcloudProvider`, `ApplePodcastsProvider` и параметризованного **`YtDlpSearchProvider`** (переиспользуется для SoundCloud и YouTube). Новую платформу можно добавить одним подклассом и передать в `providers=...` без правок движка.
  - `worker/store/base.py`: базовый **`BaseRepository`** над SQLite WAL с общими методами `execute_commit`, `fetch_one`, `fetch_all`, `get_setting_json/set_setting_json`, `get_json_model`, `delete_by_key` — его наследуют все 4 репозитория (`SettingsRepository`, `JobsRepository`, `HistoryRepository`, `CacheRepository`).
  - `worker/http_api/responses.py`: базовый **`BaseApiHandler`** с переиспользуемыми CORS, security-заголовками, чтением/валидацией JSON, проверкой авторизации и безопасной раздачей `dist/`.
- **Прямые импорты без лишних фасадов:** модули импортируются напрямую из пакетов (`worker.media`, `worker.search`, `worker.store`, `worker.parsing`, `worker.telegram`, `worker.http_api`).
- **KISS & YAGNI:** без PostgreSQL, Redis, Celery и лишних веб-фреймворков — стандартный `ThreadingHTTPServer` + SQLite WAL достаточно для последовательной обработки аудио на одном VPS.

## Структура подпакетов

| Путь | Назначение |
| --- | --- |
| `main.py` | Точка входа VPS: восстановление задач, регистрация вебхука, цикл очереди и автоопроса, `SIGINT`/`SIGTERM`. |
| `config.py` | Общие хелперы чтения env-переменных и парсинга флагов (`parse_bool`, `env_str`, `env_bool`, `env_int`). |
| `logging_setup.py` | Единая настройка структурированного логирования (`configure_logging`). |
| `auth.py` | Безопасность: `scrypt`-хеш пароля, in-memory Bearer-сессии, HMAC-проверка Telegram WebApp `initData`, разбор Netscape cookies. |
| `models.py` | Typed dataclasses (`PublishJob`, `PublishedRecord`, `TracklistDetails`, `TrackItem`, `MediaSource`, `AppSettings` и др.). |
| `utils.py` | Общие утилиты: `utc_now_iso`, `iso_after_seconds`, `parse_iso_timestamp`, `normalize_chat_key`, `mask_secret`. |
| **`jobs/`** | `runner.py` (оркестратор очереди `queue_order ASC`), `intake.py` (Collector/Enricher), `tracked.py` (трекинг релизов), `helpers.py`, `__init__.py`. |
| **`scraping/`** | `scraper.py` (HTTP-клиент 1001Tracklists: `curl_cffi` → `httpx` → `urllib`, бэкофф при `overuse`), `browser_fetcher.py` (Camoufox fallback), `__init__.py`. |
| **`gha/`** | `main.py` (CLI `--mode collect/enrich/all`), `collect.py` (Worker 1), `enrich.py` (Worker 2 + tracked), `client.py`, `trigger.py`, `__init__.py`. |
| **`store/`** | `base.py` (`BaseRepository`), `schema.py`, `settings_repo.py`, `jobs_repo.py`, `history_repo.py`, `cache_repo.py`, `__init__.py` (`LocalStore`). |
| **`search/`** | `base.py` (`AudioSearchProvider` ABC + скоринг + варианты запросов Mixcloud), `providers.py`, `engine.py` (DI `providers=`), `__init__.py`. |
| **`parsing/`** | `url_utils.py`, `cues.py`, `mixcloud.py`, `listing_parser.py`, `details_parser.py`, `__init__.py` (чистый парсинг без сети). |
| **`media/`** | `security.py`, `ffmpeg_tools.py`, `hearthis.py`, `bbc.py`, `strategies.py`, `downloader.py`, `__init__.py`. |
| **`telegram/`** | `formatting.py`, `bot_api.py`, `publisher.py`, `post_manager.py`, `webhook.py`, `mtproto_client.py`, `__init__.py`. |
| **`http_api/`** | `state.py`, `responses.py` (`BaseApiHandler`), `post_handlers.py`, `routes.py` (`SetCastHandler`), `server.py`, `__init__.py`. |

### Тонкие фасады совместимости

`api_server.py`, `audio_pipeline.py`, `audio_search.py`, `local_store.py`, `telegram_client.py`, `tracklist_parser.py` — просто реэкспортируют API из соответствующих подпакетов.

## Документация кода (`docstrings`) и сайт документации

Встроенная документация к функциям, классам и модулям в Python называется **docstrings** (здесь оформлены на английском в формате **Google style**: `Args:`, `Returns:`, `Raises:`).

Чтобы смотреть её как удобный сайт в браузере:

### 1. Самый простой способ — **pdoc** (1 команда)

```bash
pip install pdoc

# Локальный живой сайт в браузере (http://127.0.0.1:8080)
pdoc worker

# Или выгрузить статический HTML-сайт в папку docs/api
pdoc worker -o docs/api
```

### 2. Альтернативы, если понадобится большой портал документации

- **MkDocs** (`mkdocs` + `mkdocs-material` + `mkdocstrings`) — красивый сайт, объединяющий Markdown-руководства и автогенерацию из `docstrings`.
- **Sphinx** (`sphinx` + `autodoc` + `napoleon`) — стандарт для крупных Python-библиотек (поддерживает Google-style docstrings).

## Очередь, кэш и защита от антибота

- **Прямой порядок:** новые релизы ставятся строго по порядку со страницы 1001Tracklists (`queue_order ASC`).
- **Разовый сбор:** каждая страница треклиста считывается один раз и сохраняется в `tracklist_cache` (SQLite). Повторы, перезапуски, `/api/inspect` и проверка `tracked_releases` (раз в 6 ч) работают по кэшу и внешнему поиску.
- **Глобальная пауза при `403 overuse`:** `RateLimitError` ставит очередь на паузу без сжигания `retry_count` и без пометки задач `failed`.
- **Таймкоды в Telegram:** всегда выводятся обычным текстом (не внутри `<code>`), чтобы оставались кликабельными.

## Запуск и тесты

```bash
# Сборка и запуск на VPS (за Caddy на 127.0.0.1:8000)
docker compose up -d --build

# Логи и проверка здоровья
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health

# Локальная проверка синтаксиса и всех модульных тестов
python3 -m py_compile $(find worker tests -name '*.py')
python3 -m unittest discover -s tests -v
```
