# Frontend API (TypeScript)

React + Vite + TypeScript + Tailwind CSS SPA organized into vertical slices:

| Slice / Directory | Purpose |
| --- | --- |
| `contracts/types.ts` | Shared types and constants (`GENRE_OPTIONS`, `PublishedRecord`, `PublishJob`, `AppSettings`, `TrackItem`); Python sync is checked by `backend/tests/test_contracts.py`. |
| `frontend/src/app/` | SPA shell: `App.tsx`, `AuthGate.tsx`, `SidebarNav.tsx`, `useWorkspaceData.ts`, `main.tsx`. |
| `frontend/src/features/feed/` | 1001Tracklists release feed (`ReleasesFeedView`, `useFeed`, `feedApi`). |
| `frontend/src/features/inspector/` | URL inspector, HTML import, audio source selector, and Telegram preview. |
| `frontend/src/features/queue/` | Publishing queue (`JobsView`, `jobsApi`). |
| `frontend/src/features/history/` | Publication history, post editing, and caption <-> comments placement moves (`HistoryView`, `telegramApi`). |
| `frontend/src/features/settings/` | Pipeline, proxy, Telegram, cookies, and server status settings. |
| `frontend/src/shared/` | Bearer-auth API client (`client.ts`, `auth.ts`), shared components, hooks, and parsers/formatters. |

## Generating TypeDoc Reference (Markdown)

Generated files are written to `docs/reference/frontend/api/` (gitignored).

```bash
# Option 1: standard TypeDoc run (when installed TypeScript is supported by TypeDoc)
npx --yes --package=typedoc --package=typedoc-plugin-markdown typedoc --options docs/typedoc.json

# Option 2: isolated run with TypeScript 5.8 (if TypeScript 7.x in frontend/ is not yet supported)
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json
```

After generating, rebuild the unified portal (`mkdocs build`) so the new Markdown pages are indexed by search and styled consistently.

!!! note "Key frontend checks"
    Use `--prefix frontend` to run frontend scripts directly:
    ```bash
    npm --prefix frontend run lint && npm --prefix frontend run test && npm --prefix frontend run build
    ```
