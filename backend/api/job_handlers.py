"""Tracklist feed, inspection, audio search, job queue, and manual polling handlers."""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from backend.core import TracklistSummary, parse_bool, utc_now_iso
from backend.modules.audio import search_audio_candidates, validate_external_media_url
from backend.modules.catalog import assert_safe_tracklist_url, matches_genre_filter

from .internal_handlers import _sanitize_details_payload
from .state import SetCastServerState

logger = logging.getLogger("api")


def handle_get_tracklists(
    state: SetCastServerState,
    qs: dict[str, list[str]],
) -> tuple[int, dict[str, Any]]:
    genre = (qs.get("genre", [""])[0] or "").strip()
    only_audio = parse_bool(qs.get("onlyAudio", ["1"])[0], default=True)
    refresh = parse_bool(qs.get("refresh", ["0"])[0], default=False)
    feed_cache = state.store.get_feed_cache()
    raw_items: list[TracklistSummary] = []
    if refresh or not feed_cache or not feed_cache.get("items"):
        try:
            raw_items = state.scraper.fetch_latest_tracklists(
                genre_slug=genre, include_ajax_enrichment=True
            )
            if not genre and raw_items:
                feed_cache = state.store.save_feed_cache(raw_items[:60], source="vps")
        except Exception as exc:
            if not feed_cache:
                return 502, {"error": f"Не удалось загрузить 1001Tracklists: {exc}"}
    if not raw_items and feed_cache and isinstance(feed_cache.get("items"), list):
        raw_items = [
            TracklistSummary.from_dict(it)
            for it in feed_cache["items"]
            if isinstance(it, dict)
        ]

    published_ids = {r.tracklist_id for r in state.store.load_history()}
    filtered: list[dict[str, Any]] = []
    for it in raw_items:
        if genre and not matches_genre_filter(it, genre):
            continue
        if only_audio and not (
            it.has_downloadable_source or it.audio_status == "unknown"
        ):
            continue
        d = it.to_dict()
        d["published"] = it.id in published_ids
        filtered.append(d)

    return 200, {
        "items": filtered,
        "updatedAt": feed_cache.get("updatedAt") if feed_cache else None,
        "source": feed_cache.get("source") if feed_cache else "vps",
    }


def handle_inspect(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    raw_url = str(body.get("url") or "").strip()
    force_refresh = bool(body.get("forceRefresh", False))
    try:
        safe_url = assert_safe_tracklist_url(raw_url)
        tid_m = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I)
        tid = tid_m.group(1) if tid_m else ""
        cached = (
            None
            if force_refresh or not tid
            else state.store.get_cached_tracklist_details(tid)
        )
        if cached is not None:
            return 200, {"details": cached.to_dict(), "cached": True}
        with state.scraper.role_scope("manual"):
            details = state.scraper.fetch_tracklist_details(
                safe_url, force_refresh=force_refresh
            )
        state.store.save_tracklist_details(details)
        return 200, {"details": details.to_dict(), "cached": False}
    except Exception as exc:
        return 400, {"error": str(exc)}


def handle_search_audio(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    title = str(body.get("title") or "").strip()
    performer = str(body.get("performer") or "").strip()
    if not title and not performer:
        return 400, {"error": "Укажите название или исполнителя для поиска."}
    candidates = search_audio_candidates(
        title=title,
        performer=performer,
        date=str(body.get("date") or "").strip(),
        duration=str(body.get("duration") or "").strip(),
        proxy_url=state.scraper.proxy_url,
        min_score=25.0,
        max_results=10,
        include_ytdlp_search=bool(body.get("includeYtdlp", True)),
    )
    return 200, {"candidates": candidates}


def handle_enqueue_job(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    try:
        custom_audio = str(body.get("customAudioUrl") or "").strip()
        if custom_audio:
            validate_external_media_url(custom_audio)
        raw_url = str(body.get("tracklistUrl") or "").strip()
        raw_tid = str(body.get("tracklistId") or "").strip()
        m_tid = re.search(r"/tracklist/([a-z0-9]+)/", raw_url, re.I)
        cid = raw_tid or (m_tid.group(1) if m_tid else "")
        has_cache = bool(
            cid and state.store.get_cached_tracklist_details(cid) is not None
        )
        init_status = "ready" if (custom_audio or has_cache) else "discovered"
        job = state.runner.enqueue_publish_job(
            tracklist_url=raw_url,
            tracklist_id=raw_tid,
            title=str(body.get("title") or "").strip(),
            performer=str(body.get("performer") or "").strip(),
            artwork_url=str(body.get("artworkUrl") or "").strip(),
            audio_format=str(body.get("format") or "").strip(),
            publish_mode=str(body.get("publishMode") or "").strip(),
            send_to_telegram=bool(body.get("sendToTelegram", True)),
            custom_audio_url=custom_audio,
            custom_artwork_url=str(body.get("customArtworkUrl") or "").strip(),
            initial_status=init_status,
        )
        state.wake_event.set()
        return 200, {"job": job.to_dict(), "queueStats": state.store.queue_stats()}
    except Exception as exc:
        return 400, {"error": str(exc)}


def handle_submit_job_details(
    state: SetCastServerState,
    job_id: str,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Save manually imported tracklist details on an existing job without changing queue_order."""
    job = state.store.get_job(job_id)
    if not job:
        return 404, {"error": "Задача не найдена"}
    raw_details = body.get("details")
    if not isinstance(raw_details, dict):
        return 400, {"error": "Поле details должно быть объектом."}
    try:
        details = _sanitize_details_payload(
            raw_details, job.tracklist_id, job.tracklist_url
        )
    except ValueError as exc:
        return 400, {"error": str(exc)}
    if details.id != job.tracklist_id:
        return 400, {
            "error": (
                f"HTML относится к другому треклисту: получен {details.id}, "
                f"ожидался {job.tracklist_id}."
            )
        }
    updated = state.runner.apply_enrich_result(job_id, details=details, source="manual")
    if not updated:
        return 404, {"error": "Задача не найдена"}
    state.wake_event.set()
    return 200, {
        "job": updated.to_dict(),
        "queueStats": state.store.queue_stats(),
        "trackCount": len(details.tracks),
        "mediaSourceCount": len(details.media_sources),
    }


def handle_poll_now(state: SetCastServerState) -> tuple[int, dict[str, Any]]:
    state.wake_event.set()
    eff_mode = state.effective_enrich_mode()

    def _run_poll_bg() -> None:
        try:
            res = state.runner.dispatch_collector_poll(
                effective_mode=eff_mode,
                fallback_max_per_run=state.max_per_run,
            )
            logger.info("manual poll finished: %s", res)
            state.wake_event.set()
        except Exception as exc:
            logger.warning("manual poll error: %s", exc)

    threading.Thread(target=_run_poll_bg, daemon=True).start()
    return 200, {
        "ok": True,
        "started": True,
        "mode": eff_mode,
        "lastPollAt": utc_now_iso(),
        "lastPollResult": {"scanned": 0, "enqueued": 0},
    }
