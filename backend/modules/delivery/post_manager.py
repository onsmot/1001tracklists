"""Update existing published Telegram captions and comment tracklists."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from backend.core import PublishedRecord, TelegramTracklistTarget

from .bot_api import delete_telegram_messages, fetch_channel_chat_info, telegram_request
from .formatting import compact_tracks_text, split_telegram_chunks, truncate_telegram_html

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
                "caption": truncate_telegram_html(caption, 1024),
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
    header_html: str = "",
    target_placement: str | None = None,
    delete_old_comments: bool = True,
    reply_to_resolver: Callable[[str, int], int | None] | None = None,
) -> dict[str, Any]:
    """Update an already-published Telegram post's tracklist caption or comment messages.

    Can optionally migrate a tracklist from discussion comments to the audio
    caption (deleting old comment messages) or vice versa (resolving the
    forwarded post ID in the discussion group and clearing the audio caption).

    Args:
        token: Telegram bot token.
        channel_id: Channel ``@username`` or numeric ID.
        record: Existing :class:`~backend.core.models.PublishedRecord`.
        tracklist_html: Rendered HTML tracklist block.
        full_caption_html: Rendered HTML header + tracklist caption.
        header_html: Optional HTML header caption without tracklist.
        target_placement: Optional override (``"audio_caption"`` or ``"messages"``).
        reply_to_resolver: Optional ``(channel_id, channel_msg_id) -> discussion_msg_id``.

    Returns:
        Dict with updated ``channelId``, ``photoMessageId``, ``audioMessageId``,
        and ``tracklistTarget``.

    Raises:
        RuntimeError: If no target message ID is known for the requested placement.

    Example:
        ```python
        result = update_published_telegram_post(
            token=token,
            channel_id=record.telegram_channel_id,
            record=record,
            tracklist_html=tl_html,
            full_caption_html=full_html,
            header_html=hdr_html,
            target_placement="messages",
            reply_to_resolver=lambda ch, mid: fwd[1] if (fwd := store.get_telegram_forward(ch, mid)) else None,
        )
        ```
    """
    numeric_channel_id, linked_chat_id = fetch_channel_chat_info(token, channel_id)
    if not numeric_channel_id:
        numeric_channel_id = record.telegram_channel_id or channel_id

    audio_msg_id = record.telegram_audio_message_id
    target = record.telegram_tracklist_target
    if not target:
        if target_placement == "audio_caption" and audio_msg_id:
            target = TelegramTracklistTarget(
                chat_id=numeric_channel_id,
                placement="audio_caption",
                message_ids=[audio_msg_id],
            )
        elif target_placement == "messages" and linked_chat_id:
            target = TelegramTracklistTarget(
                chat_id=linked_chat_id, placement="messages", message_ids=[]
            )
        else:
            raise RuntimeError("Не сохранён ID сообщения с треклистом для обновления.")

    desired = target_placement or target.placement
    if desired == "audio_caption":
        legacy_audio_id = (
            record.telegram_message_id
            if (
                record.publish_mode == "audio_with_tracklist"
                and record.telegram_message_id
                and record.telegram_message_id != record.telegram_photo_message_id
            )
            else None
        )
        target_audio_id = (
            audio_msg_id
            or (
                target.message_ids[0]
                if target.placement == "audio_caption" and target.message_ids
                else None
            )
            or legacy_audio_id
        )
        if not target_audio_id:
            raise RuntimeError("Не найден ID аудиосообщения для аннотации.")
        cap = (
            tracklist_html
            if record.publish_mode == "photo_then_audio"
            else full_caption_html
        )
        if len(cap) > 1024:
            cap, _ = compact_tracks_text(cap, 1010)
        # Edit caption BEFORE deleting old comments so a failed edit never destroys the tracklist.
        safe_edit_caption(token, numeric_channel_id, target_audio_id, cap)
        deleted_cnt = 0
        if (
            delete_old_comments
            and target.placement == "messages"
            and target.message_ids
        ):
            raw_deleted = delete_telegram_messages(
                token, target.chat_id, target.message_ids
            )
            deleted_cnt = raw_deleted if isinstance(raw_deleted, int) else 0
        new_target = TelegramTracklistTarget(
            chat_id=numeric_channel_id,
            placement="audio_caption",
            message_ids=[target_audio_id],
            reply_to_message_id=target.reply_to_message_id,
        )
        return {
            "channelId": numeric_channel_id,
            "photoMessageId": record.telegram_photo_message_id,
            "audioMessageId": target_audio_id,
            "tracklistTarget": new_target,
            "deletedCommentCount": deleted_cnt,
        }

    reply_chat = (
        target.chat_id
        if (target.placement == "messages" and target.chat_id != numeric_channel_id)
        else (
            linked_chat_id
            or (target.chat_id if target.chat_id != numeric_channel_id else "")
        )
    )
    if not reply_chat:
        raise RuntimeError("У канала не привязана группа обсуждений для комментариев.")

    reply_to_id = target.reply_to_message_id
    if not reply_to_id and reply_to_resolver is not None:
        for anchor_id in (
            audio_msg_id,
            record.telegram_photo_message_id,
            record.telegram_message_id,
        ):
            if anchor_id and int(anchor_id) > 0:
                resolved = reply_to_resolver(numeric_channel_id, int(anchor_id))
                if resolved:
                    reply_to_id = int(resolved)
                    break

    if target.placement != "messages" and not reply_to_id:
        raise RuntimeError(
            "Не найден ID пересылки этого поста в группу обсуждений — нельзя прикрепить комментарий к посту."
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
                logger.warning(
                    "Could not edit comment chunk chat=%s msg=%s, sending new message: %s",
                    reply_chat,
                    old_ids[idx],
                    exc,
                )
        payload: dict[str, Any] = {
            "chat_id": reply_chat,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_to_id:
            payload["reply_to_message_id"] = reply_to_id
        sent = telegram_request(token, "sendMessage", payload)
        new_ids.append(int(sent["message_id"]))

    deleted_cnt = 0
    if len(old_ids) > len(chunks):
        stale_ids = old_ids[len(chunks) :]
        raw_deleted = delete_telegram_messages(token, reply_chat, stale_ids)
        deleted_cnt = raw_deleted if isinstance(raw_deleted, int) else 0

    if target.placement == "audio_caption":
        target_audio_id = (
            audio_msg_id
            or (target.message_ids[0] if target.message_ids else None)
            or record.telegram_message_id
        )
        if target_audio_id:
            cleaned_caption = (
                "" if record.publish_mode == "photo_then_audio" else header_html
            )
            safe_edit_caption(
                token, numeric_channel_id, int(target_audio_id), cleaned_caption
            )

    return {
        "channelId": numeric_channel_id,
        "photoMessageId": record.telegram_photo_message_id,
        "audioMessageId": audio_msg_id,
        "tracklistTarget": TelegramTracklistTarget(
            chat_id=reply_chat,
            placement="messages",
            message_ids=new_ids,
            reply_to_message_id=reply_to_id,
        ),
        "deletedCommentCount": deleted_cnt,
    }


# Backwards-compatible private aliases
_safe_edit_caption = safe_edit_caption
_safe_edit_text = safe_edit_text
