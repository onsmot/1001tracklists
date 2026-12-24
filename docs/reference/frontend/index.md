# Frontend API (TypeScript)

React + Vite + TypeScript + Tailwind CSS SPA, организованный по вертикальным слайсам:

| Слайс / каталог | Назначение |
| --- | --- |
| `contracts/types.ts` | Общие типы и константы (`GENRE_OPTIONS`, `PublishedRecord`, `PublishJob`, `AppSettings`, `TrackItem`), синхронизация с Python проверяется `backend/tests/test_contracts.py`. |
| `frontend/src/app/` | Оболочка SPA: `App.tsx`, `AuthGate.tsx`, `SidebarNav.tsx`, `useWorkspaceData.ts`, `main.tsx`. |
| `frontend/src/features/feed/` | Лента релизов 1001Tracklists (`ReleasesFeedView`, `useFeed`, `feedApi`). |
| `frontend/src/features/inspector/` | Инспектор ссылки, импорт HTML, выбор аудио-источника и предпросмотр Telegram. |
| `frontend/src/features/queue/` | Очередь публикаций (`JobsView`, `jobsApi`). |
| `frontend/src/features/history/` | История публикаций, редактирование постов и перенос «аннотация ↔ комментарии» (`HistoryView`, `telegramApi`). |
| `frontend/src/features/settings/` | Настройки пайплайна, прокси, Telegram, cookies и статуса сервера. |
| `frontend/src/shared/` | API-клиент с Bearer-авторизацией (`client.ts`, `auth.ts`), компоненты, хуки и парсеры/форматтеры. |

## Генерация TypeDoc-справочника (Markdown)

Сгенерированные файлы выгружаются в `docs/reference/frontend/api/` (исключено из Git).

```bash
# Вариант 1: штатный запуск TypeDoc (если установлен TypeScript, совместимый с TypeDoc)
npx --yes --package=typedoc --package=typedoc-plugin-markdown typedoc --options docs/typedoc.json

# Вариант 2: изолированный запуск с TypeScript 5.8 (если TypeScript 7.x в frontend/ ещё не поддерживается вашей версией TypeDoc)
npx --yes --package=typedoc --package=typedoc-plugin-markdown --package=typescript@5.8 typedoc --options docs/typedoc.json
```

После генерации пересоберите единый портал (`mkdocs build`) — новые Markdown-страницы автоматически попадут в общий поиск и стиль портала.

!!! note "Ключевые проверки фронтенда"
    Корневой `package.json` не используется — все команды запускаются с `--prefix frontend`:
    ```bash
    npm --prefix frontend run lint && npm --prefix frontend run test && npm --prefix frontend run build
    ```
