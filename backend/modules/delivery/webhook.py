"""Telegram webhook update processor and authorized admin bot command router.

Separates Telegram Bot API update handling from the HTTP server layer so each
command is small, explicit, and testable in isolation.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import TYPE_CHECKING, Any, Protocol
from collections.abc import Callable

from backend.core import inc_telegram_forward_saved
from backend.modules.catalog import extract_tracklist_id

from .bot_api import notify_telegram_chat
from .formatting import escape_html

if TYPE_CHECKING:
    from backend.storage import LocalStore

logger = logging.getLogger("telegram.webhook")


class _WebhookRunner(Protocol):
    store: Any

    def dispatch_collector_poll(
        self, *, effective_mode: str, fallback_max_per_run: int = 8
    ) -> dict[str, Any]: ...

    def enqueue_publish_job(
        self,
        *,
        tracklist_url: str,
        send_to_telegram: bool,
        initial_status: str,
    ) -> Any: ...

_URL_IN_TEXT_RE = re.compile(
    r"https?://(?:www\.)?(?:1001tracklists\.com|1001\.tl)/\S+", re.I
)


def handle_telegram_update(
    update: dict[str, Any],
    *,
    store: LocalStore,
    runner: _WebhookRunner,
    wake_event: threading.Event,
    max_per_run: int,
    is_authorized_chat: Callable[[Any, Any], bool],
    effective_enrich_mode: str = "local",
) -> None:
    """Process a verified Telegram Bot API update payload.

    1. Persists automatic channel -> discussion group forward mappings.
    2. Dispatches authorized admin bot commands (``/start``, ``/help``,
       ``/status``, ``/queue``, ``/poll``, ``/publish``).
    """
    update_id = update.get("update_id")
    msg = update.get("message")
    if not isinstance(msg, dict):
        update_keys = sorted(k for k in update.keys() if k != "update_id")
        logger.debug(
            "Skipping non-message Telegram update update_id=%s keys=%s",
            update_id,
            ",".join(update_keys) or "none",
        )
        return

    if msg.get("is_automatic_forward"):
        _save_automatic_forward(msg, store, update_id=update_id)

    text = str(msg.get("text") or "").strip()
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    if not text.startswith("/") or chat_id is None:
        return
    if not is_authorized_chat(chat_id, user_id):
        cmd_preview = text.split()[0].split("@")[0].lower()
        logger.warning(
            "Ignoring unauthorized bot command cmd=%s chat_id=%s user_id=%s update_id=%s",
            cmd_preview,
            chat_id,
            user_id,
            update_id,
        )
        return

    token, _ = store.get_telegram_credentials()
    cmd = text.split()[0].split("@")[0].lower()
    chat_id_str = str(chat_id)
    logger.info(
        "Handling bot command cmd=%s chat_id=%s user_id=%s update_id=%s",
        cmd,
        chat_id_str,
        user_id,
        update_id,
    )

    if cmd in ("/start", "/help"):
        notify_telegram_chat(
            token,
            chat_id_str,
            "<b>SetCast VPS Bot</b>\n"
            "/status — статус очереди и сервера\n"
            "/queue — последние задачи\n"
            "/poll — проверить свежие сеты на 1001Tracklists\n"
            "/publish &lt;url&gt; — поставить сет в очередь",
        )
    elif cmd in ("/status", "/queue"):
        qs = store.queue_stats()
        notify_telegram_chat(
            token,
            chat_id_str,
            f"<b>SetCast очередь</b>\n"
            f"В очереди: {qs['pending']}\n"
            f"В работе: {qs['active']}\n"
            f"Готово: {qs['completed']}\n"
            f"Ошибки: {qs['failed']}",
        )
    elif cmd == "/poll":
        _dispatch_poll_command(
            token, chat_id_str, runner, wake_event, max_per_run, effective_enrich_mode
        )
    elif cmd == "/publish":
        _dispatch_publish_command(token, chat_id_str, text, runner, wake_event)


def _save_automatic_forward(
    msg: dict[str, Any], store: LocalStore, update_id: Any = None
) -> None:
    origin = msg.get("forward_origin") or {}
    fwd_chat = msg.get("forward_from_chat") or origin.get("chat") or {}
    fwd_msg_id = msg.get("forward_from_message_id") or origin.get("message_id")
    disc_chat_id = (msg.get("chat") or {}).get("id")
    disc_msg_id = msg.get("message_id")
    if fwd_chat.get("id") and fwd_msg_id and disc_chat_id and disc_msg_id:
        store.save_telegram_forward(
            channel_id=fwd_chat["id"],
            channel_message_id=int(fwd_msg_id),
            discussion_chat_id=int(disc_chat_id),
            discussion_message_id=int(disc_msg_id),
        )
        inc_telegram_forward_saved()
        logger.info(
            "Saved automatic forward ch=%s ch_msg=%s disc=%s disc_msg=%s update_id=%s",
            fwd_chat["id"],
            int(fwd_msg_id),
            int(disc_chat_id),
            int(disc_msg_id),
            update_id,
        )
    else:
        logger.warning(
            "Dropped incomplete automatic forward update_id=%s ch=%s ch_msg=%s disc=%s disc_msg=%s",
            update_id,
            fwd_chat.get("id"),
            fwd_msg_id,
            disc_chat_id,
            disc_msg_id,
        )


def _dispatch_poll_command(
    token: str,
    chat_id_str: str,
    runner: _WebhookRunner,
    wake_event: threading.Event,
    max_per_run: int,
    effective_enrich_mode: str = "local",
) -> None:
    wake_event.set()

    def _run() -> None:
        try:
            res = runner.dispatch_collector_poll(
                effective_mode=effective_enrich_mode,
                fallback_max_per_run=max_per_run,
            )
            if res["mode"] == "gha":
                notify_telegram_chat(
                    token,
                    chat_id_str,
                    f"Запущен Worker 1 (GitHub Actions, лимит {res['maxEnqueue']}).",
                )
            elif res["mode"] == "skipped_external":
                notify_telegram_chat(
                    token,
                    chat_id_str,
                    "Режим external: VPS не обращается к 1001Tracklists, а GitHub Actions dispatch не настроен.",
                )
            else:
                notify_telegram_chat(
                    token,
                    chat_id_str,
                    f"Проверка завершена: найдено {res['scanned']}, добавлено в очередь {res['enqueued']}.",
                )
            wake_event.set()
        except Exception as exc:
            logger.exception("/poll command failed chat_id=%s: %s", chat_id_str, exc)
            notify_telegram_chat(
                token, chat_id_str, f"Ошибка проверки: {escape_html(str(exc))}"
            )

    threading.Thread(target=_run, daemon=True).start()


def _dispatch_publish_command(
    token: str,
    chat_id_str: str,
    text: str,
    runner: _WebhookRunner,
    wake_event: threading.Event,
) -> None:
    m_url = _URL_IN_TEXT_RE.search(text)
    if not m_url:
        notify_telegram_chat(
            token, chat_id_str, "Укажите ссылку на 1001tracklists.com после /publish"
        )
        return
    try:
        raw_url = m_url.group(0)
        tid = extract_tracklist_id(raw_url)
        has_cache = bool(
            tid and runner.store.get_cached_tracklist_details(tid) is not None
        )
        job = runner.enqueue_publish_job(
            tracklist_url=raw_url,
            send_to_telegram=True,
            initial_status="ready" if has_cache else "discovered",
        )
        wake_event.set()
        notify_telegram_chat(
            token,
            chat_id_str,
            f"Поставлено в очередь (#{job.queue_order}): {escape_html(job.tracklist_url)}",
        )
    except Exception as exc:
        logger.exception("/publish command failed chat_id=%s: %s", chat_id_str, exc)
        notify_telegram_chat(token, chat_id_str, f"Ошибка: {escape_html(str(exc))}")
