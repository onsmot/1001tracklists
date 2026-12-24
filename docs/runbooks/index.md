# Runbooks эксплуатации

Практические инструкции в формате **«симптом → диагностика → однострочная команда → проверка»**. Все команды рассчитаны на запуск одной строкой (без переносов через `\`) из корня репозитория на VPS.

## Быстрый триаж

| Симптом | Вероятная причина | Куда идти |
| --- | --- | --- |
| После `git pull` нужно обновить сервис или портал `/docs` | Деплой контейнеров / публикация `site/` | [Деплой и обновление](deploy-and-update.md) |
| Нужно сделать резервную копию БД перед миграцией или проверить записи | Работа с SQLite WAL | [Бэкап и SQLite WAL](sqlite-backup.md) |
| Треклист уходит в подпись аудио вместо комментария, не работает `/poll` | Webhook / `linked_chat_id` / `telegram_forwards` | [Telegram Webhook и комментарии](telegram-webhook.md) |
| Очередь на паузе, в логах `403 limited due to overuse` или `Turnstile` | Антибот 1001Tracklists / прокси / Camoufox | [Антибот, 403 и Camoufox](antibot-and-proxy.md) |
| Не качается YouTube/Mixcloud, `tracked_releases` висит без аудио | `setcast-bgutil`, cookies или ffmpeg | [Аудио, cookies и bgutil](audio-and-bgutil.md) |
| Пришёл алерт из Grafana или нужно отладить цепочку локально | Метрики / логи Loki / VSCodium Debug Test | [Мониторинг и отладка](observability-and-debug.md) |

!!! danger "Золотое правило Docker"
    Никогда не выполняйте команду удаления именованных томов Compose — это безвозвратно уничтожит `setcast_data` (базу SQLite WAL, историю, cookies), метрики Prometheus, логи Loki и настройки Grafana.
