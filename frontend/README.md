# SetCast Frontend (`frontend/`)

React + Vite + TypeScript + Tailwind CSS SPA для управления очередью, историей публикаций, инспектором ссылок и настройками конвейера SetCast.

## Структура

```text
frontend/
├── package.json         # зависимости и скрипты фронтенда
├── index.html           # точка входа HTML (подключает /src/app/main.tsx)
├── vite.config.ts       # сборка в frontend/dist (root: frontend/)
├── tsconfig.json        # проверка типов src/, tests/ и ../contracts
├── src/
│   ├── app/             # App.tsx, main.tsx, index.css, AuthGate, SidebarNav, useWorkspaceData
│   ├── features/        # вертикальные слайсы по экранам
│   │   ├── feed/        # лента релизов (ReleasesFeedView, useFeed, feedApi)
│   │   ├── inspector/   # инспектор ссылки, импорт HTML, предпросмотр Telegram
│   │   ├── queue/       # очередь задач (JobsView, jobsApi)
│   │   ├── history/     # история публикаций и редактирование постов (HistoryView, telegramApi)
│   │   └── settings/    # настройки пайплайна, прокси, Telegram и cookies
│   └── shared/          # общие компоненты (ArtworkImage, PaginationBar), хуки, утилиты, api-клиент
└── tests/               # юнит-тесты утилит на встроенном node:test
```

Общие контракты типов с бэкендом лежат в `../contracts/types.ts` (синхронность `GENRE_OPTIONS` проверяется тестом `backend/tests/test_contracts.py`).

## Команды

Из корня репозитория (рекомендуется в рабочей области AI Studio / npm workspaces):

```bash
npm run lint     # tsc --noEmit -p frontend/tsconfig.json
npm run build    # сборка в frontend/dist
npm test         # юнит-тесты утилит (tsx --test frontend/tests/*.test.ts)
```

Внутри `frontend/` (а также в Stage 1 файла `deploy/Dockerfile`):

```bash
npm run dev      # Vite dev-сервер
npm run lint
npm run build
npm test
```

## Среды запуска

- **Продакшен (VPS):** `deploy/Dockerfile` собирает `frontend/dist` без корневого `package.json`, после чего статику раздаёт Python-сервер `backend/main.py` (порт `8000`).
- **AI Studio preview:** корневой `server.ts` запускает Vite в `middlewareMode` с конфигом `frontend/vite.config.ts` на порту `3000` и подменяет backend API in-memory заглушками.
