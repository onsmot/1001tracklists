"""Focused action handlers for Telegram post updates, deletions, cue points, and settings."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from backend.core import AppSettings, parse_cookies_payload
from backend.modules.audio import validate_external_media_url
from backend.modules.delivery import (
    build_telegram_post_texts,
    delete_telegram_messages,
    update_published_telegram_post,
)
from backend.modules.pipeline import compute_cue_status

from .state import SetCastServerState, parse_tracks_from_payload

logger = logging.getLogger("api.posts")


def handle_update_post(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Update a published Telegram post's caption/comments and sync SQLite history.

    Supports migrating the tracklist between ``audio_caption`` and ``messages``
    (discussion comments) while updating ``history.telegramTracklistTarget``.

    Args:
        state: Shared server state containing the SQLite ``LocalStore``.
        body: Parsed JSON request body. Recognised keys: ``tracklistId``,
            ``tracks``, ``genres``, ``date``, ``customFooter``,
            ``includeGenresHashtags``, ``includeSourceLink``,
            ``targetPlacement`` (``"audio_caption" | "messages"``), and
            ``deleteOldComments``.

    Returns:
        Tuple ``(http_status, payload)`` where ``200`` contains
        ``{"record": ..., "deletedCommentCount": int}``.

    Example:
        ```python
        status, payload = handle_update_post(
            state,
            {"tracklistId": "abc123", "targetPlacement": "messages"},
        )
        ```
    """
    tracklist_id = str(body.get("tracklistId") or "").strip()
    record = state.store.get_history_record(tracklist_id)
    if not record:
        return 404, {"error": "Record not found in SQLite."}
    token, channel_id = state.store.get_telegram_credentials()
    if not token or not (record.telegram_channel_id or channel_id):
        return 400, {"error": "Telegram is not configured on the server."}
    settings = state.store.get_settings()
    eff_settings = replace(
        settings,
        include_genres_hashtags=bool(
            body.get("includeGenresHashtags", settings.include_genres_hashtags)
        ),
        include_source_link=bool(
            body.get("includeSourceLink", settings.include_source_link)
        ),
        custom_footer=str(
            body.get("customFooter")
            if body.get("customFooter") is not None
            else settings.custom_footer
        ),
    )
    tracks = (
        parse_tracks_from_payload(body.get("tracks"))
        if body.get("tracks")
        else (record.tracks or [])
    )
    genres = str(
        body.get("genres") if body.get("genres") is not None else record.genres
    )
    date = str(
        body.get("date") if body.get("date") is not None else (record.date or "")
    )
    target_placement = body.get("targetPlacement")
    if target_placement not in ("audio_caption", "messages", None):
        target_placement = None

    hdr_html, tl_html, full_html = build_telegram_post_texts(
        url=record.tracklist_url,
        date=date,
        genres=genres,
        tracks=tracks,
        settings=eff_settings,
        title=record.title,
    )
    delete_old_comments = bool(body.get("deleteOldComments", True))
    try:
        def _resolve_reply_id(ch_id: str, msg_id: int) -> int | None:
            fwd = state.store.get_telegram_forward(ch_id, msg_id)
            return int(fwd[1]) if fwd else None

        res = update_published_telegram_post(
            token=token,
            channel_id=record.telegram_channel_id or channel_id,
            record=record,
            tracklist_html=tl_html,
            full_caption_html=full_html,
            header_html=hdr_html,
            target_placement=target_placement,
            delete_old_comments=delete_old_comments,
            reply_to_resolver=_resolve_reply_id,
        )
        raw_deleted = res.get("deletedCommentCount", 0)
        deleted_cnt = raw_deleted if isinstance(raw_deleted, int) else 0
        updated = state.store.update_history_record(
            record.tracklist_id,
            genres=genres,
            date=date,
            tracks=[t.to_dict() for t in tracks],
            trackCount=len(tracks),
            cueStatus=compute_cue_status(tracks),
            telegramChannelId=res["channelId"],
            telegramPhotoMessageId=res.get("photoMessageId"),
            telegramAudioMessageId=res.get("audioMessageId"),
            telegramTracklistTarget=(
                res["tracklistTarget"].to_dict() if res.get("tracklistTarget") else None
            ),
        )
        return 200, {
            "record": (updated or record).to_dict(),
            "deletedCommentCount": deleted_cnt,
        }
    except Exception as exc:
        logger.exception("handle_update_post failed tracklist=%s: %s", tracklist_id, exc)
        return 500, {"error": str(exc)}


def handle_delete_post(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Delete a release from SQLite history and optionally from Telegram."""
    tracklist_id = str(body.get("tracklistId") or "").strip()
    delete_tg = bool(body.get("deleteFromTelegram", False))
    record = state.store.get_history_record(tracklist_id)
    deleted_count = 0
    tg_warning = None
    if delete_tg and record:
        token, channel_id = state.store.get_telegram_credentials()
        ch = record.telegram_channel_id or channel_id
        if token and ch:
            try:
                ids = [
                    m
                    for m in (
                        record.telegram_photo_message_id,
                        record.telegram_audio_message_id,
                        record.telegram_message_id,
                    )
                    if m and m > 0
                ]
                deleted_count += delete_telegram_messages(
                    token, ch, list(dict.fromkeys(ids))
                )
                tgt = record.telegram_tracklist_target
                if (
                    tgt
                    and tgt.placement == "messages"
                    and tgt.chat_id
                    and tgt.message_ids
                ):
                    deleted_count += delete_telegram_messages(
                        token, tgt.chat_id, tgt.message_ids
                    )
            except Exception as exc:
                tg_warning = str(exc)
                logger.warning(
                    "handle_delete_post Telegram cleanup failed tracklist=%s: %s",
                    tracklist_id,
                    exc,
                )
    state.store.delete_history_record(tracklist_id)
    return 200, {
        "ok": True,
        "deletedTelegramCount": deleted_count,
        "telegramWarning": tg_warning,
    }


def handle_save_cue_points(
    state: SetCastServerState,
    tracklist_id: str,
    actor: dict[str, Any],
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Save cue points from admin UI or Telegram Mini App and optionally sync Telegram."""
    tracks = parse_tracks_from_payload(body.get("tracks"))
    cue_status = str(body.get("cueStatus") or compute_cue_status(tracks) or "manual")
    audio_url_raw = str(body.get("audioUrl") or "").strip()
    safe_audio_url = None
    if audio_url_raw:
        try:
            safe_audio_url = validate_external_media_url(audio_url_raw)
        except ValueError as exc:
            return 400, {"error": str(exc)}
    saved = state.store.save_cue_points(
        tracklist_id=tracklist_id,
        tracks=tracks,
        cue_status=cue_status,
        source=actor["authType"],
        audio_url=safe_audio_url,
        updated_by=actor["updatedBy"],
    )
    updated_record = state.store.update_history_record(
        tracklist_id,
        tracks=[t.to_dict() for t in tracks],
        trackCount=len(tracks),
        cueStatus=cue_status,
    )
    tg_warning = None
    if body.get("updateTelegram") and updated_record:
        try:
            token, ch_id = state.store.get_telegram_credentials()
            if token and (updated_record.telegram_channel_id or ch_id):
                settings = state.store.get_settings()
                hdr_html, tl_html, full_html = build_telegram_post_texts(
                    url=updated_record.tracklist_url,
                    date=updated_record.date or "",
                    genres=updated_record.genres,
                    tracks=tracks,
                    settings=settings,
                    title=updated_record.title,
                )
                tg_res = update_published_telegram_post(
                    token=token,
                    channel_id=updated_record.telegram_channel_id or ch_id,
                    record=updated_record,
                    tracklist_html=tl_html,
                    full_caption_html=full_html,
                    header_html=hdr_html,
                    reply_to_resolver=lambda c_id, m_id: (
                        int(fwd[1])
                        if (fwd := state.store.get_telegram_forward(c_id, m_id))
                        else None
                    ),
                )
                if isinstance(tg_res, dict):
                    state.store.update_history_record(
                        tracklist_id,
                        telegramChannelId=tg_res.get("channelId")
                        or updated_record.telegram_channel_id,
                        telegramPhotoMessageId=tg_res.get("photoMessageId"),
                        telegramAudioMessageId=tg_res.get("audioMessageId"),
                        telegramTracklistTarget=(
                            tg_res["tracklistTarget"].to_dict()
                            if tg_res.get("tracklistTarget")
                            else None
                        ),
                    )
        except Exception as exc:
            tg_warning = str(exc)
            logger.warning(
                "handle_save_cue_points Telegram sync failed tracklist=%s: %s",
                tracklist_id,
                exc,
            )
    return 200, {"cuePoints": saved, "telegramWarning": tg_warning}


def handle_save_settings(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Persist ``app_settings``, ``youtube_cookies``, or ``mixcloud_cookies``."""
    key = str(body.get("key") or "app_settings")
    val = body.get("value")
    try:
        if key == "app_settings":
            from backend.modules.catalog import validate_proxy_url

            settings = AppSettings.from_dict(val if isinstance(val, dict) else body)
            if settings.scraper_proxy_url:
                settings.scraper_proxy_url = validate_proxy_url(
                    settings.scraper_proxy_url
                )
            state.store.save_settings(settings)
            state.scraper.set_proxy_url(
                settings.scraper_proxy_url or state.env_proxy_url
            )
            state.wake_event.set()
            return 200, {
                "ok": True,
                "settings": settings.to_dict(),
                "pipelineRuntime": state.build_pipeline_runtime(),
            }
        if key in ("youtube_cookies", "mixcloud_cookies"):
            platform = "youtube" if key == "youtube_cookies" else "mixcloud"
            payload = parse_cookies_payload(val, platform)
            if platform == "youtube":
                state.store.save_youtube_cookies(payload)
            else:
                state.store.save_mixcloud_cookies(payload)
            return 200, {
                "ok": True,
                "cookies": (
                    {
                        "configured": True,
                        "lineCount": payload.line_count,
                        "updatedAt": payload.updated_at,
                    }
                    if payload
                    else {"configured": False, "lineCount": 0}
                ),
            }
        return 400, {"error": "Unknown settings key"}
    except Exception as exc:
        logger.warning("handle_save_settings failed key=%s: %s", key, exc)
        return 400, {"error": str(exc)}
