# SetCast Docs

Единый портал технической документации **SetCast** — self-hosted системы мониторинга DJ-сетов с `1001Tracklists`, загрузки аудио (до 2 ГБ через MTProto) и публикации в Telegram-канал с кликабельными таймкодами.

<div class="grid cards" markdown>

-   :material-sitemap: **Архитектура и потоки**

    ---

    Устройство модульного монолита, границы пакетов, 4 Mermaid-диаграммы ключевых цепочек, схема SQLite WAL и справочник `.env`.

    [:octicons-arrow-right-24: Обзор архитектуры](ARCHITECTURE.md) · [Карта цепочек](CODE_MAP.md) · [Графы зависимостей](architecture/dependencies.md)

-   :material-language-python: **Backend API (Python)**

    ---

    Автогенерируемый справочник через `mkdocstrings`: сигнатуры, типы, Google-style `Args/Returns/Raises`, примеры и исходный код.

    [:octicons-arrow-right-24: Открыть справочник](reference/backend/index.md)

-   :material-language-typescript: **Frontend API (TypeScript)**

    ---

    Справочник React SPA, хуков состояния, API-клиентов и общих контрактов (`contracts/types.ts`), экспортируемый через TypeDoc.

    [:octicons-arrow-right-24: Открыть справочник](reference/frontend/index.md)

-   :material-book-open-variant: **Runbooks эксплуатации**

    ---

    Пошаговые инструкции формата «симптом → диагностика → однострочная команда → проверка» для деплоя, SQLite, Telegram, антибота и мониторинга.

    [:octicons-arrow-right-24: Открыть runbooks](runbooks/index.md)

</div>

## Карта контуров

```mermaid
flowchart LR
    UI["React SPA<br/>(frontend/src/)"] <-->|"HTTPS Bearer"| API["SetCast VPS<br/>(backend/main.py)"]
    TG["Telegram<br/>Bot API / MTProto"] <-->|"webhook + send"| API
    API <--> DB[("SQLite WAL<br/>data/setcast.db")]
    API <--> SCR["1001Tracklists<br/>HTTP / Camoufox"]
    API <--> AUD["Аудио-источники<br/>+ bgutil (4416)"]
    GHA["GitHub Actions<br/>Collector / Enricher"] -.->|"/api/internal/*"| API
    OBS["Prometheus + Loki<br/>+ Grafana (/logs/)"] <-->|"metrics / alerts"| API
```

## Быстрая пересборка портала

Документация собирается вручную без утяжеления боевого Docker-образа:

```bash
# 1. Установка инструментов документации (один раз в .venv)
.venv/bin/pip install -r docs/requirements-docs.txt

# 2. Генерация Frontend API (TypeDoc -> Markdown) и сборка единого сайта (MkDocs Material)
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json && .venv/bin/mkdocs build --strict

# 3. Публикация в /srv/setcast-docs (однострочно для VPS)
sudo mkdir -p /srv/setcast-docs && sudo rm -rf /srv/setcast-docs/* && sudo cp -r site/. /srv/setcast-docs/ && sudo chmod -R a+rX /srv/setcast-docs
```

!!! tip "Поиск работает по всему порталу"
    Используйте строку поиска сверху (клавиши ++slash++ или ++s++), чтобы мгновенно находить функции Python/TypeScript, таблицы SQLite, переменные `.env` и инструкции runbooks на русском и английском языках.

!!! note "Связанные разделы"
    - [Карта функций и цепочек (`CODE_MAP.md`)](CODE_MAP.md) — краткая шпаргалка «кто кого вызывает» для отладки.
    - [Схема SQLite WAL](architecture/database.md) — таблицы, индексы, миграции и транзакции.
    - [Графы зависимостей (`pydeps`)](architecture/dependencies.md) — 15 SVG-схем импортов по всем пакетам и подпакетам `backend/`.
    - [Справочник `.env`](architecture/env-config.md) — все переменные окружения и значения по умолчанию.
