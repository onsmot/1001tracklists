# Telegram Webhook и комментарии

Инструкция по проверке бота, `is_automatic_forward`, привязанной группы обсуждений (`linked_chat_id`), переносу `audio_caption ↔ messages` и MTProto для файлов > 48 МБ.

## 1. Треклист ушёл в подпись аудио вместо комментария

**Симптом:** пост опубликовался, но треклист оказался в `audio_caption` вместо ветки комментариев (`messages`).

**Диагностика:**

1. Проверьте статус webhook и ошибки доставки (`last_error_message`) у Telegram:

```bash
docker exec setcast python3 -c "import os, urllib.request; print(urllib.request.urlopen('https://api.telegram.org/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/getWebhookInfo').read().decode())"
```

2. Проверьте, что у канала есть `linked_chat_id` и бот видит обновления в логах `setcast`:

```bash
docker logs --tail 200 setcast | grep -iE "forward|linked_chat|comment|caption|webhook"
```

3. Проверьте, сохраняются ли записи в `telegram_forwards`:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT COUNT(*) FROM telegram_forwards').fetchone(), c.execute('SELECT forward_key, discussion_chat_id, discussion_message_id FROM telegram_forwards ORDER BY created_at DESC LIMIT 5').fetchall()); c.close()"
```

**Решение:**
- Если webhook пустой или указывает на старый URL — нажмите кнопку настройки webhook в UI (**Настройки → Telegram**) или вызовите `/api/telegram/setup-webhook` с валидным `PUBLIC_BASE_URL` и `TELEGRAM_WEBHOOK_SECRET`.
- Если `linked_chat_id` равен `None` — привяжите группу обсуждений к каналу в настройках Telegram и убедитесь, что бот добавлен в обе площадки (администратором с правом публикации/редактирования).
- Если разовый пост упал в fallback из-за задержки forward (> 45 сек) — откройте **История** и нажмите кнопку **«В комментарии»** (обратное действие — **«В аннотацию»**).

## 2. Проверка `TELEGRAM_WEBHOOK_SECRET`

Если Telegram присылает обновления, но они отклоняются:

```bash
docker logs --tail 100 setcast | grep -i "secret"
```

Убедитесь, что `TELEGRAM_WEBHOOK_SECRET` задан в `.env`, и повторно зарегистрируйте webhook, чтобы Telegram получил тот же секретный заголовок `X-Telegram-Bot-Api-Secret-Token`.

## 3. Загрузка файлов > 48 МБ (MTProto / Telethon)

- **Симптом:** большие сеты (> 48 МБ) падают с ошибкой размера или сжимаются.
- **Проверка:** убедитесь, что заполнены `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_MTPROTO_SESSION` (в `.env` или в `settings.mtproto_config` через UI) и `mtproto` включён в настройках.
- **Диагностика логов:**

```bash
docker logs --tail 200 setcast | grep -iE "mtproto|telethon|48 МБ|48MB|BOT_API|upload"
```

## 4. Команды бота-администратора

Бот отвечает только для чатов из `TELEGRAM_ADMIN_CHAT_ID`:

- `/status` — состояние очереди и антибот-пауз;
- `/queue` — ближайшие задачи в `queue_order ASC`;
- `/poll` — принудительный запуск опроса ленты;
- `/publish <url>` — поставить конкретный URL 1001Tracklists в очередь.
