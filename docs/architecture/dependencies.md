# Графы зависимостей (`pydeps`)

Автогенерируемые SVG-графы внутренних импортов пакета `backend/` (без `tests` и внешних библиотек), разложенные по той же иерархии, что и исходный код.

!!! info "Как читать стрелки на этих графах"
    В `pydeps` стрелка направлена **от поставщика к потребителю** (`A → B` означает: «модуль `B` импортирует `A`»).

    - **Только исходящие стрелки** — независимый базовый модуль (например, `core`, если не считать его собственные подмодули).
    - **Только входящие стрелки** — конечная точка входа / оркестратор (например, `main` без тестов).
    - Двусторонние стрелки на обзорных графах (`api ↔ observability`, а также связь `pipeline → delivery` на детальном графе) — это импорты **под `if TYPE_CHECKING:`** (`SetCastServerState` в `observability/alerts.py:13` и `observability/metrics.py:11`, `JobRunner` в `delivery/webhook.py:17`). В рантайме зависимостей и циклов нет.

!!! tip "Интерактивный просмотр"
    Нажмите на любой граф, чтобы открыть исходный SVG в полном размере — в нём работает подсветка рёбер при наведении.

## Обзор слоёв (`backend`)

[![Граф верхнеуровневых слоёв backend](../assets/deps/layers.svg){ .dep-graph loading=lazy }](../assets/deps/layers.svg)

## Пакеты верхнего уровня

=== "api"

    [![Граф зависимостей backend.api](../assets/deps/api/api.svg){ .dep-graph loading=lazy }](../assets/deps/api/api.svg)

=== "core"

    [![Граф зависимостей backend.core](../assets/deps/core/core.svg){ .dep-graph loading=lazy }](../assets/deps/core/core.svg)

=== "observability"

    [![Граф зависимостей backend.observability](../assets/deps/observability/observability.svg){ .dep-graph loading=lazy }](../assets/deps/observability/observability.svg)

=== "storage"

    [![Граф зависимостей backend.storage](../assets/deps/storage/storage.svg){ .dep-graph loading=lazy }](../assets/deps/storage/storage.svg)

## Доменные модули (`backend/modules`)

Обзор связей между 4 доменными пакетами (`audio`, `catalog`, `delivery`, `pipeline`):

[![Граф зависимостей backend.modules](../assets/deps/modules/modules.svg){ .dep-graph loading=lazy }](../assets/deps/modules/modules.svg)

### `audio`

=== "audio (обзор)"

    [![Граф зависимостей backend.modules.audio](../assets/deps/modules/audio/audio.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/audio.svg)

=== "audio/download"

    [![Граф зависимостей backend.modules.audio.download](../assets/deps/modules/audio/download/download.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/download/download.svg)

=== "audio/search"

    [![Граф зависимостей backend.modules.audio.search](../assets/deps/modules/audio/search/search.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/search/search.svg)

### `catalog`

=== "catalog (обзор)"

    [![Граф зависимостей backend.modules.catalog](../assets/deps/modules/catalog/catalog.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/catalog.svg)

=== "catalog/gha"

    [![Граф зависимостей backend.modules.catalog.gha](../assets/deps/modules/catalog/gha/gha.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/gha/gha.svg)

=== "catalog/parsing"

    [![Граф зависимостей backend.modules.catalog.parsing](../assets/deps/modules/catalog/parsing/parsing.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/parsing/parsing.svg)

=== "catalog/scraping"

    [![Граф зависимостей backend.modules.catalog.scraping](../assets/deps/modules/catalog/scraping/scraping.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/scraping/scraping.svg)

### `delivery` и `pipeline`

=== "delivery"

    [![Граф зависимостей backend.modules.delivery](../assets/deps/modules/delivery/delivery.svg){ .dep-graph loading=lazy }](../assets/deps/modules/delivery/delivery.svg)

=== "pipeline"

    [![Граф зависимостей backend.modules.pipeline](../assets/deps/modules/pipeline/pipeline.svg){ .dep-graph loading=lazy }](../assets/deps/modules/pipeline/pipeline.svg)

## Полный индекс файлов

| Пакет | Файл SVG | Уровень |
| --- | --- | --- |
| `backend` | [`layers.svg`](../assets/deps/layers.svg) | Слои верхнего уровня (`depth=2`) |
| `backend.api` | [`api/api.svg`](../assets/deps/api/api.svg) | HTTP-роуты, обработчики и state |
| `backend.core` | [`core/core.svg`](../assets/deps/core/core.svg) | Конфигурация, модели, auth, утилиты |
| `backend.observability` | [`observability/observability.svg`](../assets/deps/observability/observability.svg) | Метрики и алерты |
| `backend.storage` | [`storage/storage.svg`](../assets/deps/storage/storage.svg) | SQLite WAL и репозитории |
| `backend.modules` | [`modules/modules.svg`](../assets/deps/modules/modules.svg) | Обзор 4 доменов |
| `backend.modules.audio` | [`modules/audio/audio.svg`](../assets/deps/modules/audio/audio.svg) | Обзор аудио-подсистемы |
| `backend.modules.audio.download` | [`modules/audio/download/download.svg`](../assets/deps/modules/audio/download/download.svg) | Загрузка и подготовка аудио |
| `backend.modules.audio.search` | [`modules/audio/search/search.svg`](../assets/deps/modules/audio/search/search.svg) | Поиск аудио-источников |
| `backend.modules.catalog` | [`modules/catalog/catalog.svg`](../assets/deps/modules/catalog/catalog.svg) | Обзор каталога 1001Tracklists |
| `backend.modules.catalog.gha` | [`modules/catalog/gha/gha.svg`](../assets/deps/modules/catalog/gha/gha.svg) | Воркеры GitHub Actions |
| `backend.modules.catalog.parsing` | [`modules/catalog/parsing/parsing.svg`](../assets/deps/modules/catalog/parsing/parsing.svg) | Парсинг листинга, деталей и таймкодов |
| `backend.modules.catalog.scraping` | [`modules/catalog/scraping/scraping.svg`](../assets/deps/modules/catalog/scraping/scraping.svg) | HTTP/Camoufox-загрузка страниц |
| `backend.modules.delivery` | [`modules/delivery/delivery.svg`](../assets/deps/modules/delivery/delivery.svg) | Telegram Bot API, MTProto и webhook |
| `backend.modules.pipeline` | [`modules/pipeline/pipeline.svg`](../assets/deps/modules/pipeline/pipeline.svg) | Очередь задач, intake и tracked |

## Обновление графов

Перенести уже сгенерированную папку `deps/` в документацию:

```bash
mkdir -p docs/assets && rm -rf docs/assets/deps && mv deps docs/assets/deps
```

Перегенерировать все 15 SVG сразу в `docs/assets/deps/` (требуются `graphviz` и `pydeps` в `.venv`):

```bash
rm -rf docs/assets/deps && find backend -name __init__.py -not -path '*/tests/*' | sort | while read -r f; do d=$(dirname "$f"); p=$(echo "$d" | tr / .); depth=$(echo "$p" | awk -F. '{print NF+1}'); if [ "$d" = "backend" ]; then out="docs/assets/deps/layers.svg"; else out="docs/assets/deps/${d#backend/}/$(basename "$d").svg"; fi; mkdir -p "$(dirname "$out")"; .venv/bin/pydeps backend --noshow --only "$p" --exclude backend.tests "backend.tests.*" --max-module-depth="$depth" --rmprefix "${p}." -o "$out"; done
```
