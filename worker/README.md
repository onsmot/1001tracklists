# SetCast VPS Backend (`worker/`)

Полностью автономный Python-сервис для self-hosted запуска на одном VPS (Docker + Caddy).
Один процесс обслуживает статический фронтенд (`dist/`), REST API (`/api/*`), вебхук Telegram (`/webhook/telegram`), базу SQLite (WAL) и последовательный фоновый воркер.

## Принципы архитектуры

- **SRP (Single Responsibility):** каждый модуль отвечает за одну зону — транспорт, парсинг, авторизация, вебхуки, очередь, хранилище, аудио-пайплайн.
- **KISS & YAGNI:** без PostgreSQL, Redis, Celery и лишних веб-фреймворков — стандартный `ThreadingHTTPServer` + SQLite WAL достаточно для последовательной обработки аудио на одном VPS.
- **DRY:** общие хелперы времени, нормализации Telegram ID и маскирования секретов вынесены в `worker/utils.py`.
- **Изоляция побочных эффектов:** `tracklist_parser.py`, `utils.py` и `models.py` — чистые модули без сети и состояния; легко читаются и покрываются unit-тестами.
- **Обратная совместимость:** `scraper.py` реэкспортирует функции из `tracklist_parser.py`, а `api_server.py` — функции из `auth.py`.

## Карта модулей

| Модуль | Ответственность |
| --- | --- |
| `main.py` | Точка входа VPS: восстановление прерванных задач, регистрация вебхука, цикл очереди и автоопроса, корректное завершение по `SIGINT`/`SIGTERM`. |
| `api_server.py` | HTTP-сервер (`ThreadingHTTPServer`): маршруты `/api/*`, раздача статики `dist/` с защитой от path traversal, строгий CORS, передача вебхука в `telegram_webhook.py`. |
| `auth.py` | Безопасность: хеширование паролей (`scrypt`), in-memory Bearer-сессии (`SessionManager`), проверка подписи Telegram Mini App (`initData` HMAC-SHA256), валидация Netscape `cookies.txt`. |
| `telegram_webhook.py` | Обработка `POST /webhook/telegram`: сохранение связки канал → чат комментариев (`is_automatic_forward`) и команды администратора (`/start`, `/help`, `/status`, `/queue`, `/poll`, `/publish`). |
| `job_runner.py` | Оркестратор очереди: прямой порядок из 1001Tracklists (`queue_order ASC`), изоляция сбоев отдельных релизов, глобальная пауза при `RateLimitError`, разовый сбор страницы с кэшем в SQLite, расширенный поиск аудио. |
| `local_store.py` | Постоянное хранилище SQLite (WAL): настройки, история, отслеживаемые релизы, очередь `jobs`, `seen_tracklists`, `tracklist_cache`, `telegram_forwards`, `cue_points` (для будущего Mini App). |
| `scraper.py` | HTTP-клиент 1001Tracklists: `curl_cffi` (Chrome TLS) → `httpx` → `urllib`, пауза между запросами (`4.5с` + джиттер), нарастающий бэкофф при `overuse` (`15 → 30 → 60 мин`). |
| `tracklist_parser.py` | Чистый разбор HTML/RSS/JSON-LD, очистка таймкодов, нормализация ссылок Mixcloud (виджеты, `data-*`, экранированные URL), фильтр жанров и проверка прокси. Без сети. |
| `audio_search.py` | Поиск аудио вне страницы 1001Tracklists: HearThis.at, Mixcloud (с компактными вариантами запроса), Apple Podcasts, SoundCloud и YouTube (`yt-dlp`), скоринг кандидатов. |
| `audio_pipeline.py` | Скачивание и подготовка аудио (`yt-dlp` + `bgutil` PO-токены + `ffmpeg`), обработка BBC Sounds, обложек и cookies. |
| `telegram_client.py` | Форматирование постов, отправка/редактирование/удаление сообщений через Bot API и маршрутизация крупных файлов в `mtproto_client.py`. |
| `mtproto_client.py` | Загрузка аудио >48 МБ (до 2 ГБ) через Telethon MTProto с автосозданием и сохранением сессии. |
| `models.py` | Typed dataclasses (`PublishJob`, `PublishedRecord`, `TracklistDetails`, `TrackItem`, `MediaSource`, `AppSettings` и др.) с `to_dict()` / `from_dict()`. |
| `utils.py` | Общие чистые утилиты: `utc_now_iso`, `iso_after_seconds`, `parse_iso_timestamp`, `normalize_chat_key`, `mask_secret`. |

## Поток данных

```text
1001Tracklists (RSS / главная / жанры)
        │
        ▼
JobRunner.run_auto_poll_once() ──► прямой порядок (queue_order ASC) ──► SQLite: jobs
                                                                             │
        ┌────────────────────────────────────────────────────────────────────┘
        ▼
tracklist_cache (SQLite) ──► есть? ── да ──► 1001Tracklists НЕ дёргается
        │
       нет (один раз!)
        ▼
ScraperClient.fetch_tracklist_details() ──► сохранить в tracklist_cache
        │
        ▼
медиассылки со страницы + audio_search (HearThis, Mixcloud, Apple, SoundCloud, YouTube)
        │
        ▼
audio_pipeline (yt-dlp + bgutil + ffmpeg) ──► Telegram Bot API / MTProto
        │
        ▼
SQLite: history + telegram_forwards (+ cue_points из будущего Telegram Mini App)
```

## Очередь, повторы и антибот

- **Прямой порядок:** новые релизы ставятся в очередь строго в том порядке, в котором идут на 1001Tracklists (`queue_order ASC`).
- **Изоляция сбоев:** обычная ошибка одного релиза (аудио, 404, ffmpeg) планирует повтор с задержкой (`60с * attempt`); при исчерпании `max_retries` только этот релиз помечается `failed`, остальные продолжают идти.
- **Защита от `403 overuse`:** при `RateLimitError` очередь **ставится на паузу** без сжигания `retry_count` и без пометки задач как `failed`. Задачи, уже лежащие в `tracklist_cache` или имеющие `custom_audio_url`, продолжают выполняться.
- **Разовый сбор:** каждый треклист скачивается со страницы 1001Tracklists один раз и сохраняется в `tracklist_cache`; повторные попытки и проверка `tracked_releases` (раз в 6 часов) работают по кэшу и внешнему поиску.

## Безопасность

- Все секреты хранятся только на сервере в `.env` (сессия входа в браузере держится в оперативной памяти).
- Пароль администратора задаётся через `ADMIN_SECRET` или одноразовую установку в UI (хранится как salted `scrypt`-хеш).
- Вебхук проверяет заголовок `X-Telegram-Bot-Api-Secret-Token` в constant-time (`hmac.compare_digest`).
- Эндпоинты `GET/PUT /api/cue-points/{tracklist_id}` принимают либо Bearer-токен администратора, либо валидную подпись Telegram WebApp `initData`.
- Все SQL-запросы параметризованы; раздача `dist/` ограничена директорией фронтенда.

## Переменные окружения

Полный шаблон — в `.env.example`:
- Обязательные для публикации: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `PUBLIC_BASE_URL`.
- Рекомендуемые для безопасности: `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_ADMIN_CHAT_ID`, `ADMIN_SECRET` (опционально — иначе пароль задаётся при первом входе).
- Для файлов >50 МБ: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` (`TELEGRAM_MTPROTO_SESSION` можно оставить пустым — Telethon создаст и сохранит сессию сам).
- Для обхода `overuse` / капчи на статическом IP VPS: `TRACKLISTS_PROXY_URL` (поддерживаются и Tailscale-адреса `100.x.x.x`).

## Запуск, проверка и тесты

```bash
# Сборка и запуск на VPS (за Caddy на 127.0.0.1:8000)
docker compose up -d --build

# Логи и здоровье
docker logs -f setcast
curl -s http://127.0.0.1:8000/api/health

# Локальная проверка синтаксиса и тестов
python3 -m py_compile worker/*.py tests/test_worker.py
python3 -m unittest tests/test_worker.py -v
```
