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

Внутри `frontend/` (а также в Stage 1 файла `deploy/Dockerfile`):

```bash
npm run dev      # Vite dev-сервер
npm run lint     # tsc --noEmit -p tsconfig.json
npm run build    # сборка в frontend/dist
npm test         # юнит-тесты утилит (tsx --test tests/*.test.ts)
```

Из корня репозитория можно запускать через `--prefix frontend`:

```bash
npm --prefix frontend run lint
npm --prefix frontend run build
npm --prefix frontend test
```

## Среды запуска

- **Продакшен (VPS):** `deploy/Dockerfile` собирает `frontend/dist`, после чего статику раздаёт Python-сервер `backend/main.py` (порт `8000`).
- **Локальная разработка:** `npm --prefix frontend run dev` запускает Vite dev-сервер по конфигу `frontend/vite.config.ts`.
