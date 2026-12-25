# Dependency Graphs (`pydeps`)

Auto-generated SVG graphs of internal imports inside `backend/` (excluding `tests` and third-party libraries), organized to mirror the source directory hierarchy.

!!! info "How to read arrows on these graphs"
    In `pydeps`, arrows point **from provider to consumer** (`A -> B` means "module `B` imports `A`").

    - **Outgoing arrows only** — independent base module (e.g., `core`, excluding its own submodules).
    - **Incoming arrows only** — entry point / orchestrator (e.g., `main` without tests).
    - Bidirectional edges on overview graphs (`api <-> observability`, and `pipeline -> delivery` on the detailed graph) are **`if TYPE_CHECKING:`** imports (`SetCastServerState` in `observability/alerts.py:13` and `observability/metrics.py:11`, `JobRunner` in `delivery/webhook.py:17`). There are no runtime cycles.

!!! tip "Interactive viewing"
    Click any graph to open the full-size SVG with hover edge highlighting.

## Layer Overview (`backend`)

[![Backend top-level layers graph](../assets/deps/layers.svg){ .dep-graph loading=lazy }](../assets/deps/layers.svg)

## Top-Level Packages

=== "api"

    [![backend.api dependency graph](../assets/deps/api/api.svg){ .dep-graph loading=lazy }](../assets/deps/api/api.svg)

=== "core"

    [![backend.core dependency graph](../assets/deps/core/core.svg){ .dep-graph loading=lazy }](../assets/deps/core/core.svg)

=== "observability"

    [![backend.observability dependency graph](../assets/deps/observability/observability.svg){ .dep-graph loading=lazy }](../assets/deps/observability/observability.svg)

=== "storage"

    [![backend.storage dependency graph](../assets/deps/storage/storage.svg){ .dep-graph loading=lazy }](../assets/deps/storage/storage.svg)

## Domain Modules (`backend/modules`)

Overview of relationships across the 4 domain packages (`audio`, `catalog`, `delivery`, `pipeline`):

[![backend.modules dependency graph](../assets/deps/modules/modules.svg){ .dep-graph loading=lazy }](../assets/deps/modules/modules.svg)

### `audio`

=== "audio (overview)"

    [![backend.modules.audio dependency graph](../assets/deps/modules/audio/audio.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/audio.svg)

=== "audio/download"

    [![backend.modules.audio.download dependency graph](../assets/deps/modules/audio/download/download.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/download/download.svg)

=== "audio/search"

    [![backend.modules.audio.search dependency graph](../assets/deps/modules/audio/search/search.svg){ .dep-graph loading=lazy }](../assets/deps/modules/audio/search/search.svg)

### `catalog`

=== "catalog (overview)"

    [![backend.modules.catalog dependency graph](../assets/deps/modules/catalog/catalog.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/catalog.svg)

=== "catalog/gha"

    [![backend.modules.catalog.gha dependency graph](../assets/deps/modules/catalog/gha/gha.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/gha/gha.svg)

=== "catalog/parsing"

    [![backend.modules.catalog.parsing dependency graph](../assets/deps/modules/catalog/parsing/parsing.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/parsing/parsing.svg)

=== "catalog/scraping"

    [![backend.modules.catalog.scraping dependency graph](../assets/deps/modules/catalog/scraping/scraping.svg){ .dep-graph loading=lazy }](../assets/deps/modules/catalog/scraping/scraping.svg)

### `delivery` & `pipeline`

=== "delivery"

    [![backend.modules.delivery dependency graph](../assets/deps/modules/delivery/delivery.svg){ .dep-graph loading=lazy }](../assets/deps/modules/delivery/delivery.svg)

=== "pipeline"

    [![backend.modules.pipeline dependency graph](../assets/deps/modules/pipeline/pipeline.svg){ .dep-graph loading=lazy }](../assets/deps/modules/pipeline/pipeline.svg)

## Full File Index

| Package | SVG File | Level |
| --- | --- | --- |
| `backend` | [`layers.svg`](../assets/deps/layers.svg) | Top-level layers (`depth=2`) |
| `backend.api` | [`api/api.svg`](../assets/deps/api/api.svg) | HTTP routes, handlers, and state |
| `backend.core` | [`core/core.svg`](../assets/deps/core/core.svg) | Config, models, auth, utilities |
| `backend.observability` | [`observability/observability.svg`](../assets/deps/observability/observability.svg) | Metrics and alerts |
| `backend.storage` | [`storage/storage.svg`](../assets/deps/storage/storage.svg) | SQLite WAL and repositories |
| `backend.modules` | [`modules/modules.svg`](../assets/deps/modules/modules.svg) | Overview of 4 domains |
| `backend.modules.audio` | [`modules/audio/audio.svg`](../assets/deps/modules/audio/audio.svg) | Audio subsystem overview |
| `backend.modules.audio.download` | [`modules/audio/download/download.svg`](../assets/deps/modules/audio/download/download.svg) | Audio download and preparation |
| `backend.modules.audio.search` | [`modules/audio/search/search.svg`](../assets/deps/modules/audio/search/search.svg) | Audio source search |
| `backend.modules.catalog` | [`modules/catalog/catalog.svg`](../assets/deps/modules/catalog/catalog.svg) | 1001Tracklists catalog overview |
| `backend.modules.catalog.gha` | [`modules/catalog/gha/gha.svg`](../assets/deps/modules/catalog/gha/gha.svg) | GitHub Actions workers |
| `backend.modules.catalog.parsing` | [`modules/catalog/parsing/parsing.svg`](../assets/deps/modules/catalog/parsing/parsing.svg) | Listing, details, and timecode parsing |
| `backend.modules.catalog.scraping` | [`modules/catalog/scraping/scraping.svg`](../assets/deps/modules/catalog/scraping/scraping.svg) | HTTP/Camoufox page fetching |
| `backend.modules.delivery` | [`modules/delivery/delivery.svg`](../assets/deps/modules/delivery/delivery.svg) | Telegram Bot API, MTProto, and webhook |
| `backend.modules.pipeline` | [`modules/pipeline/pipeline.svg`](../assets/deps/modules/pipeline/pipeline.svg) | Job queue, intake, and tracked |

## Regenerating Graphs

Move an already generated `deps/` folder into docs:

```bash
mkdir -p docs/assets && rm -rf docs/assets/deps && mv deps docs/assets/deps
```

Regenerate all 15 SVGs directly into `docs/assets/deps/` (requires `graphviz` and `pydeps` inside `.venv`):

```bash
rm -rf docs/assets/deps && find backend -name __init__.py -not -path '*/tests/*' | sort | while read -r f; do d=$(dirname "$f"); p=$(echo "$d" | tr / .); depth=$(echo "$p" | awk -F. '{print NF+1}'); if [ "$d" = "backend" ]; then out="docs/assets/deps/layers.svg"; else out="docs/assets/deps/${d#backend/}/$(basename "$d").svg"; fi; mkdir -p "$(dirname "$out")"; .venv/bin/pydeps backend --noshow --only "$p" --exclude backend.tests "backend.tests.*" --max-module-depth="$depth" --rmprefix "${p}." -o "$out"; done
```
