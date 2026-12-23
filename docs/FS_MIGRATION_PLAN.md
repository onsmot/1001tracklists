# План перехода на новую структуру файлов (FS)

Документ фиксирует целевую модульную структуру проекта SetCast и безопасный пошаговый план переезда без поломки Docker, GitHub Actions и сборочных конфигов.

---

## 1. Целевая структура

```text
setcast/
├── .github/
│   └── workflows/               # Всегда в корне (требование GitHub Actions)
│       ├── setcast-collector.yml
│       └── setcast-enricher.yml
│
├── backend/                     # Вместо worker/
│   ├── main.py                  # Точка входа VPS
│   ├── requirements.txt
│   ├── entrypoint.sh
│   ├── core/                    # config, models, auth, logging_setup, utils
│   ├── storage/                 # Бывший store/: SQLite WAL, schema, transaction(), репозитории
│   ├── api/                     # Бывший http_api/: только HTTP-маршруты и responses
│   ├── observability/           # metrics.py (/metrics) и alerts.py (/api/internal/alerts*)
│   └── modules/
│       ├── catalog/             # 1001Tracklists: scraping + parsing + browser_fetcher + gha/
│       ├── audio/               # Поиск (search) + скачивание и конвертация (media)
│       ├── delivery/            # Telegram Bot API + MTProto + форматирование + webhook
│       └── pipeline/            # Оркестрация (intake, runner, tracked, gha trigger)
│
├── frontend/                    # Вместо src/ в корне
│   └── src/
│       ├── app/                 # App.tsx, main.tsx, AuthGate, SidebarNav
│       ├── features/            # Вертикальные слайсы (UI + хуки + запросы экрана)
│       │   ├── feed/
│       │   ├── inspector/
│       │   ├── queue/
│       │   ├── history/
│       │   └── settings/
│       └── shared/              # Общие компоненты (ArtworkImage, PaginationBar), utils, api-клиент
│
├── contracts/                   # Общие контракты/типы между backend и frontend (бывший shared/)
├── tests/                       # Юнит- и архитектурные тесты (вкл. test_architecture_boundaries.py)
│
├── deploy/                      # Вся инфраструктура в одном каталоге
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── Caddyfile.snippet
│   └── monitoring/              # grafana, loki, promtail, prometheus
│
└── docs/                        # ARCHITECTURE.md, architecture.mmd и планы
```

---

## 2. Маппинг текущих модулей

| Сейчас | Целевое расположение |
| --- | --- |
| `worker/models.py`, `config.py`, `auth.py`, `logging_setup.py`, `utils.py` | `backend/core/` |
| `worker/store/` | `backend/storage/` |
| `worker/http_api/` (кроме метрик и алертов) | `backend/api/` |
| `worker/http_api/metrics.py`, `alerts.py` | `backend/observability/` |
| `worker/scraping/`, `worker/parsing/` | `backend/modules/catalog/` |
| `worker/gha/` (`main.py`, `collect.py`, `enrich.py`, `client.py`) | `backend/modules/catalog/gha/` |
| `worker/gha/trigger.py` | `backend/modules/pipeline/gha_trigger.py` |
| `worker/search/`, `worker/media/` | `backend/modules/audio/` (`search/`, `download/`) |
| `worker/telegram/` | `backend/modules/delivery/` |
| `worker/jobs/` | `backend/modules/pipeline/` |
| `src/` | `frontend/src/` (разбивка по `app/`, `features/`, `shared/`) |
| `shared/` | `contracts/` |
| `Dockerfile`, `docker-compose.yml`, `monitoring/` | `deploy/` |

---

## 3. Пошаговый порядок переезда (от безопасного к глубокому)

### Этап 1. Уборка корня и инфра-слоя (`deploy/`)
1. Перенести `Dockerfile`, `docker-compose.yml` и `monitoring/` в `deploy/`.
2. Обновить пути к `monitoring/` и контекст сборки (`context: ..`, `dockerfile: deploy/Dockerfile`) в `deploy/docker-compose.yml`.
3. На VPS запуск будет через `docker compose -f deploy/docker-compose.yml up -d --build` (либо добавить корневой `Makefile` / `docker-compose.yml`-обёртку при необходимости).

### Этап 2. Фронтенд по вертикальным фичам (`frontend/src/features/`)
1. Внутри `src/` разнести компоненты по `app/`, `features/{feed,inspector,queue,history,settings}/`, `shared/` без изменения корневых конфигов.
2. После проверки `npm run build` и `npm run lint` вынести фронтенд в `frontend/` и поправить пути в `index.html`, `vite.config.ts`, `tsconfig.json`, `server.ts`, `Dockerfile`.

### Этап 3. Бэкенд (`worker/` → `backend/`)
1. Перенести `worker/` в `backend/` с разделением на `core/`, `storage/`, `api/`, `observability/`, `modules/{catalog,audio,delivery,pipeline}/`.
2. Обновить импорты (`backend.*`), пути в `backend/entrypoint.sh`, `Dockerfile` и `.github/workflows/setcast-*.yml` (`python -m backend.modules.catalog.gha.main ...`).
3. Обновить таблицу разрешённых границ в `tests/test_architecture_boundaries.py`.

### Этап 4. Верификация после каждого этапа
- `python3 -m py_compile $(find backend tests -name '*.py')`
- `python3 -m unittest discover -s tests -v` (включая проверку границ импортов)
- `npm run lint && npm run build`
- `docker compose -f deploy/docker-compose.yml config` (валидация путей и томов без потери `volumes`)

---

## 4. Бэклог архитектурных улучшений (что ещё не внедрено)

К текущим внедрённым практикам (атомарные транзакции `store.transaction()`, чистые публичные контракты `__init__.py` и автотест границ в `tests/test_architecture_boundaries.py`) запланированы следующие шаги:

1. **Общий watchdog / дедлайн на один шаг воркера (`pipeline/`)**
   - Сейчас таймауты заданы на отдельных операциях (`yt-dlp`, `ffmpeg`, `Camoufox`, HTTP), но нет общего жёсткого лимита на обработку одного сета целиком.
   - Нужно ввести общий дедлайн шага в `runner` / `intake` / `tracked`, чтобы любое незапланированное зависание внешнего процесса гарантированно переводило задачу в повтор и не блокировало очередь.

2. **Единый типизированный результат шага (`StepResult` — паттерн «команда → отчёт»)**
   - Заменить разнородные возвращаемые значения (`bool`, строки `"resolved"` / `"rate_limited"` / `"skipped"`, `dict` и часть управляющих исключений) на единый `@dataclass(frozen=True) class StepResult`: `status` (`ok` / `retry` / `rate_limited` / `skipped` / `failed`), `cooldown_seconds`, `reason`, `payload`.

3. **Узкие интерфейсы и сервисные фасады над хранилищем и скрапером**
   - Сейчас `http_api/` и `jobs/` получают весь `LocalStore` и `ScraperClient` целиком (а часть модулей знает о внутренних деталях вроде кеша или кук).
   - Разделить доступ на узкие протоколы/фасады под конкретные задачи (`QueuePort`, `HistoryPort`, `CatalogFetcher`), чтобы каждый модуль видел только нужные ему методы и данные.

4. **Что сознательно НЕ переносим (анти-овер-инжиниринг)**
   - Не добавляем событийную шину (Event Bus), дублирование моделей в каждом модуле и отдельные БД/контейнеры под каждый пакет: на масштабе SetCast один процесс с SQLite WAL остаётся оптимальным.

