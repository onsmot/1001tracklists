# Справочник переменных окружения (`.env`)

Все переменные ниже читаются через централизованные хелперы `backend/core/config.py` (`env_str`, `env_bool`, `env_int`) или передаются в контейнеры через `deploy/docker-compose.yml`.

!!! info "Приоритет настроек"
    Значения, сохранённые через веб-интерфейс в SQLite (`settings`), имеют приоритет над переменными `.env` для тех параметров, которые редактируются в UI (например, канал Telegram или настройки пайплайна).

## 1. Сервер, пути и безопасность

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `HOST` | `0.0.0.0` (в compose: `127.0.0.1`) | Интерфейс, на котором слушает HTTP-сервер `backend/main.py`. |
| `PORT` | `8000` | Порт HTTP-сервера (`1..65535`). |
| `DATA_DIR` | `/app/data` | Директория с SQLite WAL базой, cookies и временными файлами. |
| `DIST_DIR` | `/app/dist` | Путь к собранному фронтенду (`frontend/dist`). |
| `LOG_LEVEL` | `INFO` | Уровень логирования (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `ADMIN_SECRET` | `""` | Секрет администратора для входа в панель управления и подписи сессий. |
| `INGEST_SECRET` | `""` | Bearer-токен для внутренних эндпоинтов `/api/internal/*` (GitHub Actions и внутренние интеграции). |
| `ALLOWED_ORIGIN` | `""` | Разрешённый CORS origin (например, `https://setcast.duckdns.org`). |
| `ALLOW_IFRAME` | `false` | Разрешить встраивание панели управления в `<iframe>` (по умолчанию отправляется `X-Frame-Options: DENY`). |
| `PUBLIC_BASE_URL` | `""` | Публичный HTTPS-адрес сервиса (используется при авторегистрации Telegram webhook). |
| `DISABLE_HMR` | `""` | Служебный флаг окружения разработки для отключения HMR. |

## 2. Пайплайн, 1001Tracklists, прокси и Camoufox

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `ENRICH_MODE` | `local` | Режим сбора и обогащения: `local` (только VPS), `hybrid` (GHA с fallback на VPS при антиботе), `external` (только GHA; ручной retry переводит задачу в `discovered`). |
| `MAX_PER_RUN` | `8` | Лимит задач за один проход (`1..30`). |
| `TRACKLISTS_PROXY_URL` | `""` | HTTP/SOCKS-прокси для запросов к 1001Tracklists (включая Tailscale `100.64.0.0/10`). |
| `ALLOW_DIRECT_PROXY_FALLBACK` | `false` | Разрешить ли прямой запрос без прокси при его недоступности. |
| `ENABLE_BROWSER_FALLBACK` | `true` | Включить автоматический fallback на Camoufox (Xvfb) при Cloudflare Turnstile / HTTP 206. |
| `CAMOUFOX_GEOIP` | `false` | Подбор геолокации/таймзоны Camoufox по IP прокси. |
| `CAMOUFOX_DISABLE_COOP` | `false` | Отключить изоляцию COOP в Camoufox при сбоях прохождения Turnstile. |

## 3. GitHub Actions (stateless-воркеры)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `GITHUB_TOKEN` | `""` | Токен с правом `workflow_dispatch` для запуска воркеров с VPS. |
| `GITHUB_REPO` | `""` | Репозиторий в формате `owner/repo`. |
| `GITHUB_BRANCH` | `main` | Ветка, в которой запускаются workflow. |
| `GITHUB_WORKFLOW_FILE` | `setcast-collector.yml` | Имя файла workflow для Worker 1 (Collector). |
| `GITHUB_ENRICHER_WORKFLOW_FILE` | `setcast-enricher.yml` | Имя файла workflow для Worker 2 (Enricher & Tracked). |
| `VPS_BASE_URL` | `""` | URL VPS для обратных вызовов из GitHub Actions (используется в GHA Secrets). |

## 4. Telegram (Bot API, webhook и MTProto до 2 ГБ)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | `""` | Токен бота от `@BotFather`. |
| `TELEGRAM_CHANNEL_ID` | `""` | Целевой канал (`@username` или числовой ID вида `-100...`). |
| `TELEGRAM_WEBHOOK_SECRET` | `""` | Значение заголовка `X-Telegram-Bot-Api-Secret-Token` для проверки `POST /webhook/telegram`. |
| `TELEGRAM_ADMIN_CHAT_ID` | `""` | ID чата/пользователя для команд админа и алертов Grafana (поддерживается несколько через запятую). |
| `TELEGRAM_API_ID` | `""` | API ID Telegram-приложения (для MTProto / Telethon, файлы > 48 МБ). |
| `TELEGRAM_API_HASH` | `""` | API Hash Telegram-приложения (для MTProto / Telethon). |
| `TELEGRAM_MTPROTO_SESSION` | `""` | Строковая сессия Telethon (`StringSession`). |

## 5. Аудио и YouTube PO Token (`bgutil`)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `BGUTIL_BASE_URL` | `http://127.0.0.1:4416` (в compose) | Локальный адрес контейнера `setcast-bgutil` для генерации PO Token при скачивании с YouTube. |

## 6. Наблюдаемость (Grafana)

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `GRAFANA_ADMIN_USER` | `admin` | Логин администратора Grafana. |
| `GRAFANA_ADMIN_PASSWORD` | *обязательно* | Пароль Grafana (compose не стартует без этой переменной). |
| `GRAFANA_PORT` | `3001` | Локальный порт Grafana (`127.0.0.1:3001`, проксируется Caddy на `/logs/`). |
| `GRAFANA_ROOT_URL` | `https://setcast.duckdns.org/logs/` | Внешний URL Grafana с подпутём `/logs/`. |

!!! danger "Секреты"
    Никогда не коммитьте `.env` в Git. В репозитории хранится только шаблон `.env.example` с пустыми значениями.
