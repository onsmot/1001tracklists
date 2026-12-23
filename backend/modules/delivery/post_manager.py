"""Update existing published Telegram captions and comment tracklists."""

from __future__ import annotations

import logging
from typing import Any

from backend.core import PublishedRecord, TelegramTracklistTarget
from .bot_api import delete_telegram_messages, fetch_channel_chat_info, telegram_request
from .formatting import compact_tracks_text, split_telegram_chunks

logger = logging.getLogger("telegram")


def safe_edit_caption(token: str, chat_id: str, msg_id: int, caption: str) -> None:
    """Edit a message caption, ignoring Telegram's ``message is not modified`` error."""
    try:
        telegram_request(
            token,
            "editMessageCaption",
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "caption": caption[:1024],
                "parse_mode": "HTML",
            },
        )
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def safe_edit_text(token: str, chat_id: str, msg_id: int, text: str) -> bool:
    """Edit a text message, returning ``False`` when Telegram reports no change."""
    try:
        telegram_request(
            token,
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        return True
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return False
        raise


def update_published_telegram_post(
    *,
    token: str,
    channel_id: str,
    record: PublishedRecord,
    tracklist_html: str,
    full_caption_html: str,
    target_placement: str | None = None,
) -> dict[str, Any]:
    """Update an already-published Telegram post's tracklist caption or comment messages.

    Can optionally migrate a tracklist from discussion comments to the audio
    caption (deleting old comment messages) or vice versa.

    Args:
        token: Telegram bot token.
        channel_id: Channel ``@username`` or numeric ID.
        record: Existing :class:`~backend.core.models.PublishedRecord`.
        tracklist_html: Rendered HTML tracklist block.
        full_caption_html: Rendered HTML header + tracklist caption.
        target_placement: Optional override (``"audio_caption"`` or ``"messages"``).

    Returns:
        Dict with updated ``channelId``, ``photoMessageId``, ``audioMessageId``,
        and ``tracklistTarget``.

    Raises:
        RuntimeError: If no target message ID is known for the requested placement.
    """
    numeric_channel_id, linked_chat_id = fetch_channel_chat_info(token, channel_id)
    if not numeric_channel_id:
        numeric_channel_id = record.telegram_channel_id or channel_id

    audio_msg_id = record.telegram_audio_message_id
    target = record.telegram_tracklist_target
    if not target:
        if target_placement == "audio_caption" and audio_msg_id:
            target = TelegramTracklistTarget(
                chat_id=numeric_channel_id, placement="audio_caption", message_ids=[audio_msg_id]
            )
        elif target_placement == "messages" and linked_chat_id:
            target = TelegramTracklistTarget(chat_id=linked_chat_id, placement="messages", message_ids=[])
        else:
            raise RuntimeError("Не сохранён ID сообщения с треклистом для обновления.")

    desired = target_placement or target.placement
    if desired == "audio_caption":
        target_audio_id = (
            audio_msg_id
            or (target.message_ids[0] if target.message_ids else None)
            or record.telegram_message_id
        )
        if not target_audio_id:
            raise RuntimeError("Не найден ID аудиосообщения для аннотации.")
        cap = tracklist_html if record.publish_mode == "photo_then_audio" else full_caption_html
        if len(cap) > 1024:
            cap, _ = compact_tracks_text(cap, 1010)
        if target.placement == "messages" and target.message_ids:
            delete_telegram_messages(token, target.chat_id, target.message_ids)
        safe_edit_caption(token, numeric_channel_id, target_audio_id, cap)
        new_target = TelegramTracklistTarget(
            chat_id=numeric_channel_id, placement="audio_caption", message_ids=[target_audio_id]
        )
        return {
            "channelId": numeric_channel_id,
            "photoMessageId": record.telegram_photo_message_id,
            "audioMessageId": target_audio_id,
            "tracklistTarget": new_target,
        }

    reply_chat = (
        target.chat_id
        if (target.placement == "messages" and target.chat_id != numeric_channel_id)
        else (linked_chat_id or target.chat_id or numeric_channel_id)
    )
    chunks = split_telegram_chunks(tracklist_html)
    old_ids = target.message_ids if target.placement == "messages" else []
    new_ids: list[int] = []
    for idx, chunk in enumerate(chunks):
        if idx < len(old_ids):
            try:
                safe_edit_text(token, reply_chat, old_ids[idx], chunk)
                new_ids.append(old_ids[idx])
                continue
            except Exception as exc:
                logger.debug("Could not edit comment chunk %s, sending new message: %s", old_ids[idx], exc)
        payload: dict[str, Any] = {
            "chat_id": reply_chat,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if target.reply_to_message_id:
            payload["reply_to_message_id"] = target.reply_to_message_id
        sent = telegram_request(token, "sendMessage", payload)
        new_ids.append(int(sent["message_id"]))

    return {
        "channelId": numeric_channel_id,
        "photoMessageId": record.telegram_photo_message_id,
        "audioMessageId": audio_msg_id,
        "tracklistTarget": TelegramTracklistTarget(
            chat_id=reply_chat,
            placement="messages",
            message_ids=new_ids,
            reply_to_message_id=target.reply_to_message_id,
        ),
    }


# Backwards-compatible private aliases
_safe_edit_caption = safe_edit_caption
_safe_edit_text = safe_edit_text
