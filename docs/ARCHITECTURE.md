# Архитектура SetCast

**SetCast** — система автоматического и ручного мониторинга новых DJ-сетов с `1001Tracklists`, скачивания/транскодирования аудио до **320 kbps** и публикации в Telegram-канал с поддержкой больших файлов (до **2 ГБ** через MTProto) и кликабельных таймкодов.

Архитектура разделена на три независимых контура: **статический SPA-фронтенд**, **постоянный Edge-слой (Cloudflare Worker + D1)** и **тяжёлый Python-воркер на GitHub Actions**.

---

## Схема архитектуры

Полный исходник диаграммы также доступен в [`docs/architecture.mmd`](./architecture.mmd).

```mermaid
flowchart TD
    subgraph CTRL["Запуск и управление"]
        direction TB
        FE["Фронтенд<br/>(React SPA: AI Studio / GitHub Pages / Cloudflare Pages)"]
        GHA["GitHub Actions<br/>(worker/gh_worker.py · cron & workflow_dispatch)"]
    end

    subgraph SYNC["Хранилище и синхронизация"]
        direction TB
        D1[("Cloudflare D1<br/>(источник истины)")]
        CFW["Cloudflare Worker<br/>(API · cron · webhook · feed_cache)"]
        CDB["CloudDbBridge<br/>(sync в начале → live-мутации → flush в конце)"]
        LS[("LocalStore / SQLite<br/>(временный буфер прогона)")]

        D1 <--> CFW
        CFW <--> CDB
        CDB <--> LS
    end

    subgraph EXEC["Исполнение задачи (Python)"]
        direction TB
        JR["JobRunner<br/>(очередь · батчинг · доотслеживание)"]
        SCR["scraper.py<br/>(curl_cffi + httpx + bs4)"]
        AUD["audio_pipeline.py<br/>(yt-dlp + bgutil + ffmpeg)"]
        TGC["telegram_client.py<br/>(<= 48 МБ · Bot API)"]
        MT["mtproto_client.py<br/>(> 48 МБ до 2 ГБ · Telethon)"]

        JR -->|"1. парсинг"| SCR
        JR -->|"2. звук"| AUD
        JR -->|"3. отправка <= 48 МБ"| TGC
        JR -->|"3. отправка > 48 МБ"| MT
    end

    subgraph EXT["Внешние сервисы"]
        direction LR
        TL["1001tracklists"]
        MEDIA["SC / HT / YT / Apple / Mixcloud"]
        TOOLS["bgutil (PO Token) / ffmpeg"]
        TG["Telegram"]
    end

    FE <-->|"REST + D1 feed_cache"| CFW
    CFW -.->|"запуск workflow<br/>(/actions/dispatch, cron)"| GHA
    GHA ==> JR
    JR <--> LS

    SCR <--> TL
    AUD <--> MEDIA
    AUD <--> TOOLS
    TGC <--> TG
    MT <--> TG
    TG -->|"webhook<br/>(связка постов и комментариев, /poll)"| CFW

    classDef ctrl fill:#fce4ec,stroke:#c2185b,color:#1a1a1a
    classDef sync fill:#e8f5e9,stroke:#2e7d32,color:#1a1a1a
    classDef exec fill:#fff9c4,stroke:#f9a825,color:#1a1a1a
    classDef ext fill:#e3f2fd,stroke:#1565c0,color:#1a1a1a

    class FE,GHA ctrl
    class D1,CFW,CDB,LS sync
    class JR,SCR,AUD,TGC,MT exec
    class TL,MEDIA,TOOLS,TG ext
```

---

## 1. Запуск и управление

### Фронтенд (`src/`, `vite.config.ts`)
- Чистое статическое React SPA без собственного бэкенда и без `/api/*` маршрутов (может размещаться в AI Studio, на GitHub Pages или Cloudflare Pages; `base: './'`).
- Напрямую обращается к Cloudflare Worker по HTTPS (`Bearer STATE_SECRET`), получая:
  - настройки, историю публикаций, активные задачи и доотслеживаемые релизы (`/db/bootstrap`),
  - **кэшированную ленту релизов** `feedCache` (ключ `feed_cache` в таблице D1 `settings`, которую обновляет Python-воркер при каждом запуске),
  - статус Telegram-бота и редактирование/удаление опубликованных постов (`/telegram/*`),
  - запуск воркера и историю workflow-прогонов (`/actions/dispatch`, `/actions/runs`).
- Для инспектора произвольной ссылки и модалки редактирования поста предусмотрен браузерный разбор HTML через `DOMParser` (`src/utils/tracklistHtmlParser.ts`) на случай, если нужного релиза ещё нет в кэше D1, а также прямой запуск публикации по URL через GitHub Actions.

### GitHub Actions (`.github/workflows/setcast-worker.yml`, `worker/gh_worker.py`)
- Основная точка исполнения тяжёлого бэкенда (`python -m worker.gh_worker` на `ubuntu-latest`, Python `3.12` + Node.js `22` для EJS-решателя `yt-dlp`).
- Запускается в двух режимах (`WORKER_MODE`):
  - `poll` — по расписанию (резервный cron `15,45 * * * *`, основной cron Cloudflare Worker, команда `/poll` в Telegram или кнопка во фронтенде);
  - `single` — публикация конкретного треклиста (`TRACKLIST_URL`) по запросу из UI или из Telegram.
- Для защиты от наложения одновременных автоопросов используется распределённая блокировка `worker_poll_lock` в D1 (`/db/lock/acquire`, `/db/lock/release`, TTL 20 минут).

---

## 2. Хранилище и синхронизация

### Cloudflare D1 + Cloudflare Worker (`cloudflare/worker.ts`)
- **D1 (`env.DB`)** — единственный источник истины для всех контуров:
  - `settings` — `app_settings`, `autopoll_state`, `feed_cache`, `youtube_cookies`, `mixcloud_cookies`, `telegram_meta`, `mtproto_config`, `worker_poll_lock`, `last_cron_dispatch`;
  - `history` — опубликованные релизы (`PublishedRecord`);
  - `tracked_releases` — релизы без аудио или без таймкодов, поставленные в доотслеживание;
  - `jobs` — журнал задач (`PublishJob`);
  - `seen_tracklists` — дедупликация просмотренных/опубликованных треклистов;
  - `telegram_forwards` — привязка сообщений канала к автоматически пересланным сообщениям в группе комментариев.
- **Webhook и cron в Cloudflare Worker:**
  - `POST /webhook` работает 24/7, перехватывает `is_automatic_forward` (чтобы воркер мог прикреплять длинные треклисты ответом в комментариях) и команды `/start`, `/id`, `/poll`, а также ссылки `1001tracklists.com` / `1001.tl`.
  - `scheduled()` по cron-триггеру проверяет `autoPollEnabled` и `autoPollIntervalMinutes` в D1 и запускает GitHub Actions через `workflow_dispatch`.

### `CloudDbBridge` (`worker/cloud_db_bridge.py`) и `LocalStore` (`worker/local_store.py`)
- **Старт прогона (`sync_from_cloud`):** скачивает снимок состояния через `GET /db/bootstrap`, заполняет эфемерную локальную SQLite БД (`data/setcast.db`) с отключёнными хуками (`_suppress_hooks=True`) и выгружает куки YouTube/Mixcloud на диск (`chmod 0600`).
- **Во время прогона:** `JobRunner` и остальные модули работают только с быстрым `LocalStore` (SQLite WAL), не блокируя сеть. При каждом изменении (`save_job`, `save_history_record`, `mark_tracklist_seen`, `save_tracked_release`, `save_auto_poll_state`) `LocalStore` вызывает зарегистрированный хук `CloudDbBridge`, который ставит HTTP-мутацию в однопоточную очередь (`ThreadPoolExecutor(max_workers=1)`).
- **Завершение прогона (`flush` + `save_feed_cache`):** `gh_worker.py` дожидается завершения всех отложенных мутаций (`cloud_bridge.flush()`), обновляет кэш ленты (`PUT /db/settings` с ключом `feed_cache`) и снимает блокировку `worker_poll_lock`.

---

## 3. Исполнение задачи (`worker/`)

### `JobRunner` (`worker/job_runner.py`)
- **Хронологический батчинг (`build_chronological_batch`):** закреплённые/эксклюзивные сеты (`kicker`) идут первыми, затем до `MAX_PER_RUN` (по умолчанию 8) непросмотренных сетов в обратном порядке (от старых к новым), чтобы самый свежий сет оказывался внизу Telegram-канала.
- **Строгий порядок публикации:** между успешными публикациями выдерживается пауза 20 секунд; при сбое одной из задач оставшиеся в пачке задачи помечаются как `Deferred after earlier job error...`, чтобы не нарушить хронологию в ленте.
- **Доотслеживание (`run_tracked_releases_check_once`):** до 3 релизов за прогон (TTL 7 дней, cooldown 20 минут). Если на `1001Tracklists` появились ссылки на аудио или таймкоды треков — докачивает звук и/или обновляет подпись/комментарий в Telegram.
- **Кэш ленты (`refresh_feed_cache`):** сохраняет до 60 актуальных сетов в `settings['feed_cache']` в D1 для мгновенной загрузки в браузере.

### `scraper.py`
- Клиент к `1001tracklists.com`: основной транспорт `curl_cffi` (`impersonate="chrome"`) с резервным `httpx` и `urllib`, разбор HTML через `BeautifulSoup` (`lxml`), резервная RSS-лента `/rss/tracklists.xml` и догрузка `/ajax/get_data.php`.
- Автоматически игнорирует локальный Tailscale-прокси (`100.64.0.0/10`) при работе внутри GitHub Actions (`GITHUB_ACTIONS=true`).

### `audio_pipeline.py`
- Приоритет источников: `SoundCloud` → `Apple Podcasts` → `HearThis.at` → `Direct` → `YouTube` → `Mixcloud`.
- Использует `yt-dlp` (для YouTube — с локальным `bgutil-ytdlp-pot-provider` сервером на `127.0.0.1:4416` и Node.js EJS runtime), а при необходимости перекодирует поток через `ffmpeg` в **MP3** (CBR до 320 kbps с автоподбором битрейта под лимит **48 МБ** Bot API либо до **1.95 ГБ** при активном MTProto) или **M4A (AAC)**, вшивает ID3/MP4-теги и квадратную обложку.

### `telegram_client.py` и `mtproto_client.py`
- Если итоговый файл **<= 48 МБ** — отправка идёт через стандартный Telegram Bot API (`sendAudio` multipart).
- Если файл **> 48 МБ** (до **2 ГБ**) — используется клиент **Telethon** (`mtproto_client.py`) с переиспользованием строки сессии.
- **Форматирование таймкодов:** префиксы времени (`04:15`, `1:02:30`) всегда выводятся обычным текстом вне `<code>...</code>`, чтобы клиент Telegram автоматически делал их кликабельными для перемотки аудио. Если треклист длиннее 1024 символов, он публикуется комментарием к пересланному посту в привязанной группе обсуждений (координаты берутся через `/forward` из D1).

---

## 4. Секреты и конфигурация

| Контур | Переменные / Секреты |
| :--- | :--- |
| **Cloudflare Worker** | `DB` (D1 binding), `STATE_SECRET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `ALLOWED_CHAT_ID`, `GITHUB_TOKEN`, `GITHUB_REPO`, `GITHUB_WORKFLOW_FILE`, `GITHUB_BRANCH` |
| **GitHub Actions Secrets** | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_MTPROTO_SESSION`, `CF_STATE_URL`, `CF_STATE_SECRET`, `TRACKLISTS_PROXY_URL` |
| **Фронтенд (UI → localStorage)** | URL Cloudflare Worker и Bearer-токен (`STATE_SECRET`) |
