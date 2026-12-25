# Backend API Reference

Auto-generated reference for the Python backend (`backend/`) powered by `mkdocstrings` (Google-style docstrings, type annotations, expandable source code).

## Modular Monolith Dependency Graph

```mermaid
flowchart TD
    CORE["core/<br/>(config · models · auth · logging · utils)"]
    STOR["storage/<br/>(SQLite WAL · repositories)"]
    OBS["observability/<br/>(metrics · alerts)"]
    CAT["modules/catalog/<br/>(parsing · scraping · gha)"]
    AUD["modules/audio/<br/>(search · download)"]
    DEL["modules/delivery/<br/>(bot_api · mtproto · publisher · webhook)"]
    PIPE["modules/pipeline/<br/>(intake · tracked · runner · gha_trigger)"]
    API["api/<br/>(server · routes · handlers)"]
    MAIN["main.py"]

    STOR --> CORE
    OBS --> CORE
    CAT --> CORE
    AUD --> CORE
    DEL --> CORE
    DEL --> CAT
    PIPE --> CORE
    PIPE --> STOR
    PIPE --> CAT
    PIPE --> AUD
    PIPE --> DEL
    API --> CORE
    API --> STOR
    API --> OBS
    API --> PIPE
    API --> DEL
    API --> CAT
    API --> AUD
    MAIN --> API
    MAIN --> PIPE
    MAIN --> OBS
    MAIN --> STOR
```

!!! note "Boundary enforcement"
    Acyclicity and prohibition of deep/bypass imports are verified by `backend/tests/test_architecture_boundaries.py`.

## Sections

- [Entry point (`main`)](main.md)
- [Core (`config`, `models`, `auth`, `logging_setup`, `utils`)](core.md)
- [Storage (`base`, `schema`, SQLite WAL repositories)](storage.md)
- [HTTP API (`server`, `state`, `responses`, `routes`, handlers)](api.md)
- [Observability (`metrics`, `alerts`)](observability.md)
- [Catalog (`parsing`, `scraping`, `gha`)](catalog.md)
- [Audio (`search`, `download`)](audio.md)
- [Delivery (`bot_api`, `mtproto_client`, `formatting`, `publisher`, `post_manager`, `webhook`)](delivery.md)
- [Pipeline (`helpers`, `intake`, `tracked`, `runner`, `gha_trigger`)](pipeline.md)
