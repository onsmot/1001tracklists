# Telegram Webhook & Comments

Guide for checking the bot, `is_automatic_forward`, linked discussion group (`linked_chat_id`), `audio_caption <-> messages` moves, and MTProto for files > 48 MB.

## 1. Tracklist Landed in Audio Caption Instead of Comments

**Symptom:** the post was published, but the tracklist ended up in `audio_caption` instead of the discussion comment thread (`messages`).

**Diagnostics:**

1. Check webhook status and Telegram delivery errors (`last_error_message`):

```bash
docker exec setcast python3 -c "import os, urllib.request; print(urllib.request.urlopen('https://api.telegram.org/bot' + os.environ['TELEGRAM_BOT_TOKEN'] + '/getWebhookInfo').read().decode())"
```

2. Verify the channel has `linked_chat_id` and the bot receives updates in `setcast` logs:

```bash
docker logs --tail 200 setcast | grep -iE "forward|linked_chat|comment|caption|webhook"
```

3. Verify entries are being stored in `telegram_forwards`:

```bash
docker exec setcast python3 -c "import sqlite3; c=sqlite3.connect('file:/app/data/setcast.db?mode=ro', uri=True); print(c.execute('SELECT COUNT(*) FROM telegram_forwards').fetchone(), c.execute('SELECT forward_key, discussion_chat_id, discussion_message_id FROM telegram_forwards ORDER BY created_at DESC LIMIT 5').fetchall()); c.close()"
```

**Resolution:**
- If the webhook is empty or points to an old URL, click webhook setup in the UI (**Settings -> Telegram**) or call `/api/telegram/setup-webhook` with a valid `PUBLIC_BASE_URL` and `TELEGRAM_WEBHOOK_SECRET`.
- If `linked_chat_id` is `None`, link a discussion group to the channel in Telegram settings and ensure the bot is an admin with post/edit permissions in both.
- If a single post fell back because the auto-forward took > 45s, open **History** and move it to comments (or back to caption).

## 2. Checking `TELEGRAM_WEBHOOK_SECRET`

If Telegram sends updates but they are rejected:

```bash
docker logs --tail 100 setcast | grep -i "secret"
```

Confirm `TELEGRAM_WEBHOOK_SECRET` is set in `.env` and re-register the webhook so Telegram sends the matching `X-Telegram-Bot-Api-Secret-Token` header.

## 3. Uploading Files > 48 MB (MTProto / Telethon)

- **Symptom:** large sets (> 48 MB) fail with a size error or get compressed.
- **Check:** verify `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `TELEGRAM_MTPROTO_SESSION` are configured (in `.env` or `settings.mtproto_config` via the UI) and MTProto is enabled.
- **Log diagnostics:**

```bash
docker logs --tail 200 setcast | grep -iE "mtproto|telethon|48 MB|48MB|BOT_API|upload"
```

## 4. Admin Bot Commands

The bot only responds to chats listed in `TELEGRAM_ADMIN_CHAT_ID`:

- `/status` — queue status and anti-bot cooldowns;
- `/queue` — earliest jobs in `queue_order ASC`;
- `/poll` — trigger an immediate feed poll;
- `/publish <url>` — enqueue a specific 1001Tracklists URL.
