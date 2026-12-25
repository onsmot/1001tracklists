"""Telegram audio/photo publishing and comment-thread attachment workflows."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable

from backend.core import (
    AppSettings,
    PublishedRecord,
    TelegramTracklistTarget,
    TracklistDetails,
    inc_telegram_comment_dropped,
    inc_telegram_forward_timeout,
)

from .bot_api import (
    BOT_API_SAFE_LIMIT_BYTES,
    delete_telegram_messages,
    fetch_channel_chat_info,
    telegram_multipart_upload,
    telegram_request,
)
from .formatting import (
    build_telegram_message_url,
    build_telegram_post_texts,
    compact_tracks_text,
    has_tracklist_timecodes,
    split_telegram_chunks,
    truncate_telegram_html,
)
from .mtproto_client import send_audio_via_mtproto
from .post_manager import safe_edit_caption

logger = logging.getLogger("telegram")


def _send_audio_parts(
    *,
    token: str,
    channel_id: str,
    audio_paths: list[str],
    thumb_path: str | None,
    set_title: str,
    performer: str,
    duration_seconds: int,
    caption_for_part: Callable[[int, str], str],
    mtproto: dict[str, Any] | None,
    on_session_updated: Callable[[str], None] | None,
    on_progress: Callable[[str], None] | None,
) -> int:
    """Upload one or more audio parts and return the first message ID (or 0)."""
    first_msg_id = 0
    total = len(audio_paths)
    for idx, ap in enumerate(audio_paths):
        part_title = f"{set_title} (Part {idx + 1}/{total})" if total > 1 else set_title
        msg_id = _send_single_audio(
            token=token,
            channel_id=channel_id,
            audio_path=ap,
            thumb_path=thumb_path,
            title=part_title,
            performer=performer,
            duration_seconds=duration_seconds,
            caption=caption_for_part(idx, part_title),
            part_index=idx,
            total_parts=total,
            mtproto=mtproto,
            on_session_updated=on_session_updated,
            on_progress=on_progress,
        )
        if idx == 0:
            first_msg_id = msg_id
    return first_msg_id


def _classify_comment_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "can't parse entities" in msg or "parse entities" in msg:
        return "html_parse"
    if "forbidden" in msg or "403" in msg or "not enough rights" in msg:
        return "forbidden"
    if "too many requests" in msg or "429" in msg:
        return "rate_limited"
    if "bad request" in msg or "400" in msg:
        return "bad_request"
    if "timeout" in msg or "timed out" in msg or "connection" in msg:
        return "network"
    return "api_error"


def _try_send_comment(
    *,
    token: str,
    linked_chat_id: str | int | None,
    anchor_id: int,
    tracklist_html: str,
    wait_for_forward: Callable[[int], tuple[int, int] | None],
) -> TelegramTracklistTarget | None:
    if not tracklist_html or not anchor_id:
        return None
    if not linked_chat_id:
        inc_telegram_comment_dropped("no_linked_chat")
        logger.warning(
            "Комментарий для поста %s пропущен: у канала не привязана группа обсуждений (linked_chat_id=None)",
            anchor_id,
        )
        return None
    forwarded = wait_for_forward(anchor_id)
    if not forwarded:
        inc_telegram_forward_timeout()
        inc_telegram_comment_dropped("no_forward_id")
        logger.warning(
            "Таймаут ожидания автопересылки Telegram для поста %s — комментарий с треклистом не отправлен",
            anchor_id,
        )
        return None
    d_chat, d_msg = forwarded
    try:
        return _send_comment_chunks(token, d_chat, d_msg, tracklist_html)
    except Exception as exc:
        reason = _classify_comment_error(exc)
        inc_telegram_comment_dropped(reason)
        logger.warning(
            "Не удалось отправить комментарий (%s, reason=%s): %s",
            d_chat,
            reason,
            exc,
        )
        return None


def _send_comment_chunks(
    token: str, chat_id: str | int, reply_to_message_id: int, html_text: str
) -> TelegramTracklistTarget:
    """Send a multi-part HTML tracklist reply and return its target descriptor."""
    sent_ids: list[int] = []
    for chunk in split_telegram_chunks(html_text):
        sent = telegram_request(
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "reply_to_message_id": reply_to_message_id,
                "disable_web_page_preview": True,
            },
        )
        sent_ids.append(int(sent["message_id"]))
    return TelegramTracklistTarget(
        chat_id=str(chat_id),
        placement="messages",
        message_ids=sent_ids,
        reply_to_message_id=reply_to_message_id,
    )


def _send_single_audio(
    *,
    token: str,
    channel_id: str,
    audio_path: str,
    thumb_path: str | None,
    title: str,
    performer: str,
    duration_seconds: int,
    caption: str,
    reply_to_id: int | None = None,
    part_index: int = 0,
    total_parts: int = 1,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> int:
    """Send one audio file via Bot API (<=48 MB) or Telethon MTProto (<=2 GB)."""
    p = Path(audio_path)
    file_size = p.stat().st_size if p.exists() else 0
    size_mb = file_size / (1024 * 1024)
    part_label = f" ({part_index + 1}/{total_parts})" if total_parts > 1 else ""

    if file_size > BOT_API_SAFE_LIMIT_BYTES:
        if not mtproto or not mtproto.get("api_id") or not mtproto.get("api_hash"):
            raise RuntimeError(
                f"Размер аудио ({size_mb:.1f} МБ) превышает лимит Bot API (50 МБ). "
                "Укажите TELEGRAM_API_ID и TELEGRAM_API_HASH для загрузки через MTProto до 2 ГБ."
            )
        if on_progress:
            on_progress(
                f"Отправка через MTProto{part_label}: 0% (0.0 / {size_mb:.1f} МБ)..."
            )
        started = time.monotonic()
        last_report = [0.0]

        def _mt_progress(uploaded: int, total: int) -> None:
            now = time.monotonic()
            if uploaded < total and now - last_report[0] < 0.7:
                return
            last_report[0] = now
            if on_progress:
                pct = min(99, round((uploaded / total) * 100)) if total > 0 else 0
                sent_mb = uploaded / (1024 * 1024)
                total_mb = total / (1024 * 1024)
                elapsed = max(0.5, now - started)
                spd = sent_mb / elapsed
                spd_str = f" · {spd:.1f} МБ/с" if spd >= 0.1 else ""
                msg = (
                    f"Финализация аудио в Telegram через MTProto{part_label} ({total_mb:.1f} МБ)..."
                    if pct >= 99
                    else f"Отправка через MTProto{part_label}: {pct}% ({sent_mb:.1f} / {total_mb:.1f} МБ{spd_str})"
                )
                on_progress(msg)

        return send_audio_via_mtproto(
            api_id=int(mtproto["api_id"]),
            api_hash=str(mtproto["api_hash"]),
            bot_token=token,
            session_string=str(mtproto.get("session_string") or ""),
            channel_id=channel_id,
            audio_path=audio_path,
            thumb_path=thumb_path,
            title=title,
            performer=performer,
            duration_seconds=duration_seconds,
            caption_html=caption,
            reply_to_message_id=reply_to_id,
            on_session_updated=on_session_updated,
            on_progress=_mt_progress,
        )

    mime = "audio/mp4" if audio_path.endswith(".m4a") else "audio/mpeg"
    fields: dict[str, str] = {
        "chat_id": channel_id,
        "title": title,
        "performer": performer,
        "duration": str(int(duration_seconds)),
        "parse_mode": "HTML",
    }
    if caption:
        fields["caption"] = truncate_telegram_html(caption, 1024)
    if reply_to_id:
        fields["reply_to_message_id"] = str(reply_to_id)

    files: dict[str, tuple[str, str, str]] = {"audio": (p.name, audio_path, mime)}
    if thumb_path and Path(thumb_path).exists():
        files["thumbnail"] = ("thumb.jpg", thumb_path, "image/jpeg")

    if on_progress:
        on_progress(f"Отправка аудио в Telegram{part_label} ({size_mb:.1f} МБ)...")

    res = telegram_multipart_upload(token, "sendAudio", fields, files)
    return int(res["message_id"])


def publish_to_telegram(
    *,
    token: str,
    channel_id: str,
    details: TracklistDetails,
    audio_paths: list[str],
    cover_hq_path: str | None,
    thumb_path: str | None,
    duration_seconds: int,
    publish_mode: str,
    settings: AppSettings,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    forward_resolver: Callable[[str, int], tuple[int, int] | None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Publish a tracklist release (cover, audio, and/or comment tracklist) to Telegram.

    Supports ``photo_then_audio``, ``audio_with_tracklist``, and text-only
    fallback when no audio file is available.

    Args:
        token: Telegram bot token.
        channel_id: Target channel ``@username`` or numeric ID.
        details: Parsed tracklist metadata and tracks.
        audio_paths: Prepared local audio file paths (empty for text-only posts).
        cover_hq_path: Optional path to the high-resolution cover JPEG.
        thumb_path: Optional path to the 320px thumbnail JPEG.
        duration_seconds: Audio duration in seconds.
        publish_mode: Configured layout mode (e.g. ``"photo_then_audio"``).
        settings: Active :class:`~backend.core.models.AppSettings`.
        mtproto: Optional MTProto credentials dict for files >48 MB.
        on_session_updated: Callback fired when Telethon updates its session string.
        forward_resolver: Callback waiting for the channel's auto-forward message ID.
        on_progress: Optional progress text callback.

    Returns:
        Dict with ``messageId``, ``messageUrl``, ``channelId``, ``photoMessageId``,
        ``audioMessageId``, and ``tracklistTarget``.

    Raises:
        RuntimeError: If no primary message could be delivered.
    """
    header_html, tracklist_html, full_caption_html = build_telegram_post_texts(
        url=details.url,
        date=details.date,
        genres=details.genres,
        tracks=details.tracks,
        settings=settings,
        title=details.title,
        audio_missing=(not audio_paths),
    )
    numeric_channel_id, linked_chat_id = fetch_channel_chat_info(token, channel_id)

    primary_message_id = 0
    photo_message_id: int | None = None
    audio_message_id: int | None = None
    tracklist_target: TelegramTracklistTarget | None = None

    def wait_for_forward(anchor_id: int) -> tuple[int, int] | None:
        return (
            forward_resolver(numeric_channel_id, anchor_id)
            if forward_resolver is not None
            else None
        )

    if publish_mode == "photo_then_audio":
        has_cover = bool(cover_hq_path and Path(cover_hq_path).exists())
        if has_cover and cover_hq_path:
            if on_progress:
                on_progress("Отправка обложки в Telegram...")
            photo_fields = {"chat_id": channel_id, "parse_mode": "HTML"}
            if header_html:
                photo_fields["caption"] = truncate_telegram_html(header_html, 1024)
            photo_res = telegram_multipart_upload(
                token,
                "sendPhoto",
                photo_fields,
                {"photo": ("cover.jpg", cover_hq_path, "image/jpeg")},
            )
            primary_message_id = int(photo_res["message_id"])
            photo_message_id = primary_message_id

        has_tc = has_tracklist_timecodes(details.tracks)
        audio_caption_fn: Callable[[int, str], str] = (
            (lambda _idx, _title: "")
            if has_cover
            else (lambda idx, pt: truncate_telegram_html(header_html, 1024) if idx == 0 else pt)
        )
        first_audio_msg_id = _send_audio_parts(
            token=token,
            channel_id=channel_id,
            audio_paths=audio_paths,
            thumb_path=thumb_path,
            set_title=details.set_title,
            performer=details.performer,
            duration_seconds=duration_seconds,
            caption_for_part=audio_caption_fn,
            mtproto=mtproto,
            on_session_updated=on_session_updated,
            on_progress=on_progress,
        )
        if first_audio_msg_id:
            audio_message_id = first_audio_msg_id
            if not primary_message_id:
                primary_message_id = first_audio_msg_id

        comment_anchor_id = first_audio_msg_id or photo_message_id or 0
        if tracklist_html and comment_anchor_id:
            if on_progress:
                on_progress(
                    "Публикация треклиста с таймкодами в комментариях..."
                    if has_tc
                    else "Публикация треклиста в комментариях..."
                )
            tracklist_target = _try_send_comment(
                token=token,
                linked_chat_id=linked_chat_id,
                anchor_id=comment_anchor_id,
                tracklist_html=tracklist_html,
                wait_for_forward=wait_for_forward,
            )

    elif publish_mode == "audio_with_tracklist":
        fits_caption = len(full_caption_html) <= 1024
        first_audio_msg_id = _send_audio_parts(
            token=token,
            channel_id=channel_id,
            audio_paths=audio_paths,
            thumb_path=thumb_path,
            set_title=details.set_title,
            performer=details.performer,
            duration_seconds=duration_seconds,
            caption_for_part=lambda idx, pt: (
                (full_caption_html if fits_caption else header_html) if idx == 0 else pt
            ),
            mtproto=mtproto,
            on_session_updated=on_session_updated,
            on_progress=on_progress,
        )
        if first_audio_msg_id:
            primary_message_id = first_audio_msg_id
            audio_message_id = first_audio_msg_id
            if fits_caption:
                tracklist_target = TelegramTracklistTarget(
                    chat_id=numeric_channel_id,
                    placement="audio_caption",
                    message_ids=[first_audio_msg_id],
                )
        if not fits_caption and tracklist_html and first_audio_msg_id:
            tracklist_target = _try_send_comment(
                token=token,
                linked_chat_id=linked_chat_id,
                anchor_id=first_audio_msg_id,
                tracklist_html=tracklist_html,
                wait_for_forward=wait_for_forward,
            )
            if tracklist_target is None and not linked_chat_id:
                tracklist_target = _send_comment_chunks(
                    token,
                    numeric_channel_id or channel_id,
                    first_audio_msg_id,
                    tracklist_html,
                )
            elif tracklist_target is None:
                logger.warning(
                    "Не удалось отправить длинный треклист в комментарии для поста %s (пересылка не пришла); публикация в ленту канала пропущена.",
                    first_audio_msg_id,
                )

    else:
        first_audio_msg_id = _send_audio_parts(
            token=token,
            channel_id=channel_id,
            audio_paths=audio_paths,
            thumb_path=thumb_path,
            set_title=details.set_title,
            performer=details.performer,
            duration_seconds=duration_seconds,
            caption_for_part=lambda idx, pt: (
                truncate_telegram_html(header_html, 1024) if idx == 0 else pt
            ),
            mtproto=mtproto,
            on_session_updated=on_session_updated,
            on_progress=on_progress,
        )
        if first_audio_msg_id:
            primary_message_id = first_audio_msg_id
            audio_message_id = first_audio_msg_id
            if tracklist_html:
                tracklist_target = _try_send_comment(
                    token=token,
                    linked_chat_id=linked_chat_id,
                    anchor_id=first_audio_msg_id,
                    tracklist_html=tracklist_html,
                    wait_for_forward=wait_for_forward,
                )

    if not primary_message_id and not audio_paths:
        if on_progress:
            on_progress("Публикация релиза в Telegram (без аудио)...")
        text_to_post = header_html if linked_chat_id else full_caption_html
        chunks = split_telegram_chunks(text_to_post or header_html or details.title)
        for idx, chunk in enumerate(chunks):
            sent = telegram_request(
                token,
                "sendMessage",
                {
                    "chat_id": channel_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if idx == 0:
                primary_message_id = int(sent["message_id"])

        if linked_chat_id and tracklist_html and primary_message_id:
            tracklist_target = _try_send_comment(
                token=token,
                linked_chat_id=linked_chat_id,
                anchor_id=primary_message_id,
                tracklist_html=tracklist_html,
                wait_for_forward=wait_for_forward,
            )

    if not primary_message_id:
        raise RuntimeError("Не удалось отправить ни одного сообщения в Telegram-канал.")

    message_url = build_telegram_message_url(
        channel_id if channel_id.startswith("@") else numeric_channel_id,
        primary_message_id,
    )
    return {
        "messageId": primary_message_id,
        "messageUrl": message_url,
        "channelId": numeric_channel_id,
        "photoMessageId": photo_message_id,
        "audioMessageId": audio_message_id,
        "tracklistTarget": tracklist_target,
    }


def attach_audio_to_published_post(
    *,
    token: str,
    channel_id: str,
    record: PublishedRecord,
    details: TracklistDetails,
    audio_paths: list[str],
    thumb_path: str | None,
    duration_seconds: int,
    settings: AppSettings,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    forward_resolver: Callable[[str, int], tuple[int, int] | None] | None = None,
) -> dict[str, Any]:
    """Upload late-found audio as a reply to the cover post, link it from the cover,
    and duplicate the tracklist + source link into the new audio's comments without
    deleting the existing cover comment."""
    target_channel = record.telegram_channel_id or channel_id
    if not audio_paths:
        return {
            "channelId": target_channel,
            "audioMessageId": record.telegram_audio_message_id,
            "tracklistTarget": record.telegram_tracklist_target,
        }

    numeric_channel_id, linked_chat_id = fetch_channel_chat_info(token, target_channel)
    if not numeric_channel_id:
        numeric_channel_id = target_channel

    is_photo_mode = record.publish_mode == "photo_then_audio"
    _, tracklist_html, full_caption_html = build_telegram_post_texts(
        url=details.url or record.tracklist_url,
        date=details.date or record.date or "",
        genres=details.genres or record.genres,
        tracks=details.tracks or record.tracks or [],
        settings=settings,
        title=details.title or record.title,
    )
    has_tc = has_tracklist_timecodes(details.tracks or record.tracks or [])
    final_tracklist = tracklist_html
    use_caption = (
        (not is_photo_mode)
        and has_tc
        and bool(final_tracklist)
        and len(final_tracklist) <= 1024
    )
    if (
        (not is_photo_mode)
        and has_tc
        and final_tracklist
        and len(final_tracklist) > 1024
    ):
        compacted, _ = compact_tracks_text(final_tracklist, 1010)
        if len(compacted) <= 1024:
            final_tracklist = compacted
            use_caption = True

    first_audio_msg_id = 0
    for idx, ap in enumerate(audio_paths):
        part_title = (
            f"{details.set_title} (Part {idx + 1}/{len(audio_paths)})"
            if len(audio_paths) > 1
            else details.set_title
        )
        if idx == 0:
            cap = (
                ""
                if is_photo_mode
                else (
                    final_tracklist
                    if use_caption
                    else truncate_telegram_html(full_caption_html, 1024)
                )
            )
        else:
            cap = part_title
        reply_id = (
            (record.telegram_photo_message_id or record.telegram_message_id or None)
            if idx == 0
            else None
        )
        msg_id = _send_single_audio(
            token=token,
            channel_id=target_channel,
            audio_path=ap,
            thumb_path=thumb_path,
            title=part_title,
            performer=details.performer,
            duration_seconds=duration_seconds,
            caption=cap,
            reply_to_id=reply_id,
            part_index=idx,
            total_parts=len(audio_paths),
            mtproto=mtproto,
            on_session_updated=on_session_updated,
        )
        if idx == 0:
            first_audio_msg_id = msg_id

    warnings: list[str] = []
    next_target = record.telegram_tracklist_target
    if is_photo_mode and first_audio_msg_id:
        # 1) Update original cover caption: replace "Аудио пока нет..." with clickable link to the new audio.
        link_channel = channel_id if channel_id.startswith("@") else numeric_channel_id
        audio_url = build_telegram_message_url(link_channel, first_audio_msg_id)
        if record.telegram_photo_message_id and audio_url:
            updated_header, _, _ = build_telegram_post_texts(
                url=details.url or record.tracklist_url,
                date=details.date or record.date or "",
                genres=details.genres or record.genres,
                tracks=details.tracks or record.tracks or [],
                settings=settings,
                title=details.title or record.title,
                audio_message_url=audio_url,
            )
            if updated_header:
                try:
                    safe_edit_caption(
                        token,
                        numeric_channel_id,
                        record.telegram_photo_message_id,
                        updated_header,
                    )
                except Exception as exc:
                    msg = f"Не удалось обновить подпись обложки ({record.telegram_photo_message_id}): {exc}"
                    warnings.append(msg)
                    logger.warning("%s", msg)

        # 2) Duplicate tracklist + 1001Tracklists link into the new audio's comments WITHOUT deleting cover comment.
        if tracklist_html:
            if not linked_chat_id:
                inc_telegram_comment_dropped("no_linked_chat")
                msg = (
                    f"Комментарий к позднему аудио ({first_audio_msg_id}) пропущен: "
                    "у канала не привязана группа обсуждений."
                )
                warnings.append(msg)
                logger.warning("%s", msg)
            elif forward_resolver is None:
                inc_telegram_comment_dropped("no_forward_id")
                msg = (
                    f"Комментарий к позднему аудио ({first_audio_msg_id}) пропущен: "
                    "не настроен обработчик автопересылок."
                )
                warnings.append(msg)
                logger.warning("%s", msg)
            else:
                forwarded = forward_resolver(numeric_channel_id, first_audio_msg_id)
                if forwarded:
                    d_chat, d_msg = forwarded
                    try:
                        next_target = _send_comment_chunks(
                            token, d_chat, d_msg, tracklist_html
                        )
                    except Exception as exc:
                        reason = _classify_comment_error(exc)
                        inc_telegram_comment_dropped(reason)
                        msg = (
                            f"Не удалось продублировать комментарий к аудио "
                            f"({d_chat}, reason={reason}): {exc}"
                        )
                        warnings.append(msg)
                        logger.warning("%s", msg)
                else:
                    inc_telegram_forward_timeout()
                    inc_telegram_comment_dropped("no_forward_id")
                    msg = (
                        f"Таймаут ожидания автопересылки для позднего аудио "
                        f"({first_audio_msg_id}) — комментарий не отправлен."
                    )
                    warnings.append(msg)
                    logger.warning("%s", msg)
    elif use_caption and first_audio_msg_id:
        if (
            record.telegram_tracklist_target
            and record.telegram_tracklist_target.placement == "messages"
            and record.telegram_tracklist_target.message_ids
        ):
            delete_telegram_messages(
                token,
                record.telegram_tracklist_target.chat_id,
                record.telegram_tracklist_target.message_ids,
            )
        next_target = TelegramTracklistTarget(
            chat_id=numeric_channel_id,
            placement="audio_caption",
            message_ids=[first_audio_msg_id],
        )

    return {
        "channelId": numeric_channel_id,
        "audioMessageId": first_audio_msg_id or record.telegram_audio_message_id,
        "tracklistTarget": next_target,
        "warnings": warnings,
    }
