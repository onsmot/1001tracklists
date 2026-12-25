# SetCast Frontend (`frontend/`)

React + Vite + TypeScript + Tailwind CSS SPA for managing the queue, publication history, URL inspector, and SetCast pipeline settings.

## Structure

```text
frontend/
├── package.json         # frontend dependencies and scripts
├── index.html           # HTML entry point (loads /src/app/main.tsx)
├── vite.config.ts       # builds into frontend/dist (root: frontend/)
├── tsconfig.json        # type checking for src/, tests/, and ../contracts
├── src/
│   ├── app/             # App.tsx, main.tsx, index.css, AuthGate, SidebarNav, useWorkspaceData
│   ├── features/        # vertical slices per screen
│   │   ├── feed/        # releases feed (ReleasesFeedView, useFeed, feedApi)
│   │   ├── inspector/   # URL inspector, HTML import, Telegram preview
│   │   ├── queue/       # job queue (JobsView, jobsApi)
│   │   ├── history/     # publication history and post editing (HistoryView, telegramApi)
│   │   └── settings/    # pipeline, proxy, Telegram, and cookies settings
│   └── shared/          # shared components (ArtworkImage, PaginationBar), hooks, utils, api client
└── tests/               # utility unit tests using built-in node:test
```

Shared type contracts with the backend live in `../contracts/types.ts` (`GENRE_OPTIONS` sync is verified by `backend/tests/test_contracts.py`).

## Commands

Inside `frontend/` (and in Stage 1 of `deploy/Dockerfile`):

```bash
npm run dev      # Vite dev server
npm run lint     # tsc --noEmit -p tsconfig.json
npm run build    # build to frontend/dist
npm test         # utility unit tests (tsx --test tests/*.test.ts)
```

From the repository root via `--prefix frontend`:

```bash
npm --prefix frontend run lint
npm --prefix frontend run build
npm --prefix frontend test
```

## Runtime Environments

- **Production (VPS):** `deploy/Dockerfile` builds `frontend/dist`, which is then served by the Python server `backend/main.py` (port `8000`).
- **Local development:** `npm --prefix frontend run dev` starts the Vite dev server using `frontend/vite.config.ts`.
