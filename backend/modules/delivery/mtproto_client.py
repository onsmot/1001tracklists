"""Telethon MTProto uploader for audio files > 48 MB (up to 2 GB)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from collections.abc import Callable

from .formatting import truncate_telegram_html

logger = logging.getLogger("mtproto")

try:
    from telethon import TelegramClient  # type: ignore
    from telethon.sessions import StringSession  # type: ignore
    from telethon.tl.types import DocumentAttributeAudio  # type: ignore
except ImportError:  # pragma: no cover
    TelegramClient = None  # type: ignore
    StringSession = None  # type: ignore
    DocumentAttributeAudio = None  # type: ignore


def _build_session(session_string: str) -> Any:
    if StringSession is None:
        return None
    raw = (session_string or "").strip()
    if not raw:
        return StringSession()
    try:
        return StringSession(raw)
    except Exception:
        # Existing secret may be a legacy Node GramJS session string; authenticate cleanly with bot_token
        logger.warning(
            "Ignoring incompatible legacy session string; creating fresh Telethon StringSession."
        )
        return StringSession()


async def _send_audio_async(
    *,
    api_id: int,
    api_hash: str,
    bot_token: str,
    session_string: str,
    channel_id: str,
    audio_path: str,
    thumb_path: str | None,
    title: str,
    performer: str,
    duration_seconds: int,
    caption_html: str,
    reply_to_message_id: int | None,
    on_session_updated: Callable[[str], None] | None,
    on_progress: Callable[[int, int], None] | None,
) -> int:
    if TelegramClient is None or DocumentAttributeAudio is None:
        raise RuntimeError(
            "Пакет telethon не установлен (pip install telethon cryptg)."
        )

    session_obj = _build_session(session_string)
    client = TelegramClient(session_obj, int(api_id), api_hash, receive_updates=False)
    try:
        await client.start(bot_token=bot_token)
        new_session = client.session.save()
        if new_session and new_session != session_string and on_session_updated:
            on_session_updated(new_session)

        entity_target: int | str = channel_id
        if isinstance(channel_id, str) and channel_id.lstrip("-").isdigit():
            entity_target = int(channel_id)

        audio_attr = DocumentAttributeAudio(
            duration=max(1, int(duration_seconds)),
            voice=False,
            title=title[:255],
            performer=(performer or "Various Artists")[:255],
        )

        thumb_arg = thumb_path if (thumb_path and Path(thumb_path).exists()) else None
        caption = truncate_telegram_html(caption_html, 1024) if caption_html else ""

        def _progress_cb(sent_bytes: int, total_bytes: int) -> None:
            if on_progress:
                on_progress(int(sent_bytes), int(total_bytes))

        msg = await client.send_file(
            entity_target,
            file=audio_path,
            caption=caption,
            parse_mode="html" if caption else None,
            attributes=[audio_attr],
            thumb=thumb_arg,
            reply_to=reply_to_message_id,
            supports_streaming=True,
            progress_callback=_progress_cb if on_progress else None,
        )
        return int(getattr(msg, "id", 0) or 0)
    finally:
        await client.disconnect()


def send_audio_via_mtproto(
    *,
    api_id: int,
    api_hash: str,
    bot_token: str,
    session_string: str,
    channel_id: str,
    audio_path: str,
    thumb_path: str | None = None,
    title: str = "",
    performer: str = "",
    duration_seconds: int = 0,
    caption_html: str = "",
    reply_to_message_id: int | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> int:
    """Synchronous entry point running Telethon upload cleanly and disconnecting without update-loop timeouts."""
    return asyncio.run(
        _send_audio_async(
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            session_string=session_string,
            channel_id=channel_id,
            audio_path=audio_path,
            thumb_path=thumb_path,
            title=title,
            performer=performer,
            duration_seconds=duration_seconds,
            caption_html=caption_html,
            reply_to_message_id=reply_to_message_id,
            on_session_updated=on_session_updated,
            on_progress=on_progress,
        )
    )
