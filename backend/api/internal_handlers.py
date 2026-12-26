"""Secure internal REST handlers for stateless GitHub Actions collector/enricher workers.

All routes require ``Authorization: Bearer <INGEST_SECRET>`` and strictly validate
every tracklist URL and external media URL before persisting into SQLite (the single
source of truth on the VPS).
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from backend.core import MediaSource, TracklistDetails, TracklistSummary
from backend.modules.audio import validate_external_media_url
from backend.modules.catalog import assert_safe_tracklist_url, sanitize_tracklist_cues

from .state import SetCastServerState, parse_tracks_from_payload

logger = logging.getLogger("internal")

_MAX_INGEST_ITEMS = 100
_MAX_MEDIA_SOURCES = 25
_MAX_TRACKS = 300
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{2,80}$")


def _sanitize_summary_item(raw: Any) -> TracklistSummary | None:
    if not isinstance(raw, dict):
        return None
    raw_url = str(raw.get("url") or "").strip()
    if not raw_url:
        return None
    safe_url = assert_safe_tracklist_url(raw_url)
    tid = str(raw.get("id") or "").strip()
    if not tid:
        m = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I)
        tid = m.group(1) if m else ""
    if not tid or not _SAFE_ID_RE.match(tid):
        return None
    item = TracklistSummary.from_dict({**raw, "id": tid, "url": safe_url})
    if not item.title:
        return None
    if item.artwork_url and not item.artwork_url.startswith(("https://", "http://")):
        item.artwork_url = ""
    return item


def _sanitize_details_payload(
    raw: dict[str, Any], fallback_id: str, fallback_url: str
) -> TracklistDetails:
    raw_url = str(raw.get("url") or fallback_url or "").strip()
    safe_url = assert_safe_tracklist_url(raw_url)
    tid = str(raw.get("id") or fallback_id or "").strip()
    if not tid or not _SAFE_ID_RE.match(tid):
        raise ValueError("Invalid tracklist ID in details.")

    tracks_raw = raw.get("tracks")
    tracks = sanitize_tracklist_cues(
        parse_tracks_from_payload(
            tracks_raw[:_MAX_TRACKS] if isinstance(tracks_raw, list) else []
        )
    )

    media_sources: list[MediaSource] = []
    raw_sources = raw.get("mediaSources")
    if isinstance(raw_sources, list):
        for entry in raw_sources[:_MAX_MEDIA_SOURCES]:
            if not isinstance(entry, dict):
                continue
            src_url = str(entry.get("url") or "").strip()
            if not src_url:
                continue
            try:
                safe_src = validate_external_media_url(src_url)
            except ValueError as exc:
                logger.debug(
                    "Skipping invalid media source url=%s tid=%s: %s",
                    src_url,
                    tid,
                    exc,
                )
                continue
            media_sources.append(
                MediaSource(
                    platform=str(entry.get("platform") or "direct")[:32],
                    url=safe_src,
                    label=str(entry.get("label") or entry.get("platform") or "Audio")[
                        :80
                    ],
                    downloadable=bool(entry.get("downloadable", True)),
                )
            )

    art = str(raw.get("artworkUrl") or "").strip()
    if art and not art.startswith(("https://", "http://")):
        art = ""

    return TracklistDetails(
        id=tid,
        url=safe_url,
        title=str(raw.get("title") or tid)[:300],
        performer=str(raw.get("performer") or "")[:200],
        set_title=str(raw.get("setTitle") or raw.get("title") or tid)[:300],
        date=str(raw.get("date") or "")[:40],
        duration=str(raw.get("duration") or "")[:40],
        genres=str(raw.get("genres") or "")[:200],
        artwork_url=art,
        tracks=tracks,
        media_sources=media_sources,
        partial_reason=str(raw["partialReason"])[:200]
        if raw.get("partialReason")
        else None,
    )


def handle_internal_config(state: SetCastServerState) -> tuple[int, dict[str, Any]]:
    """Return non-secret live pipeline settings so GHA follows VPS SQLite as single source of truth."""
    settings = state.store.get_settings()
    return 200, {
        "ok": True,
        "enrichMode": state.effective_enrich_mode(),
        "autoPollEnabled": bool(settings.auto_poll_enabled),
        "autoPollIntervalMinutes": int(settings.auto_poll_interval_minutes),
        "collectorMaxEnqueue": int(settings.collector_max_enqueue),
        "enrichIntervalMinutes": int(settings.enrich_interval_minutes),
        "enrichMaxPerRun": int(settings.enrich_max_per_run),
        "enrichMaxAhead": int(settings.enrich_max_ahead),
        "enrichRateLimitCooldownMinutes": int(
            settings.enrich_rate_limit_cooldown_minutes
        ),
        "trackedEnabled": bool(settings.tracked_enabled),
        "trackedIntervalMinutes": int(settings.tracked_interval_minutes),
        "trackedMinAgeHours": int(settings.tracked_min_age_hours),
        "trackedMaxPerRun": int(settings.tracked_max_per_run),
    }


def handle_internal_status(state: SetCastServerState) -> tuple[int, dict[str, Any]]:
    """Return compact pipeline counters for internal worker monitoring."""
    head = state.store.get_head_unfinished_job()
    cd_rem = state.store.get_enrich_cooldown_remaining_seconds(source="gha")
    cd_state = state.store.get_enrich_cooldown_state() if cd_rem > 0 else {}
    return 200, {
        "ok": True,
        "enrichMode": state.effective_enrich_mode(),
        "queueStats": state.store.queue_stats(),
        "cursorCount": len(state.store.get_feed_cursor()),
        "cooldownActive": cd_rem > 0,
        "cooldownRemainingSeconds": cd_rem,
        "cooldownReason": str(cd_state.get("reason") or "") if cd_rem > 0 else "",
        "headJob": (
            {
                "id": head.id,
                "tracklistId": head.tracklist_id,
                "queueOrder": head.queue_order,
                "status": head.status,
            }
            if head
            else None
        ),
    }


def handle_internal_feed_ingest(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Accept a ``Last Added`` list from a stateless collector and enqueue unseen sets."""
    raw_items = body.get("items")
    if not isinstance(raw_items, list):
        return 400, {"error": "Field items must be a list."}
    if len(raw_items) > _MAX_INGEST_ITEMS:
        raw_items = raw_items[:_MAX_INGEST_ITEMS]

    items: list[TracklistSummary] = []
    skipped = 0
    for entry in raw_items:
        try:
            parsed = _sanitize_summary_item(entry)
        except ValueError as exc:
            skipped += 1
            logger.debug("Skipping invalid ingest item: %s", exc)
            continue
        if parsed is None:
            skipped += 1
            continue
        items.append(parsed)
    if skipped > 0:
        logger.warning(
            "Internal feed ingest skipped %d/%d invalid item(s)",
            skipped,
            len(raw_items),
        )

    raw_source = str(body.get("source") or "gha").strip().lower()
    source = raw_source if raw_source in ("gha", "cf", "vps", "external") else "gha"
    settings = state.store.get_settings()
    try:
        max_enq = int(
            body.get("maxEnqueue")
            or settings.collector_max_enqueue
            or state.max_per_run
        )
    except (TypeError, ValueError):
        max_enq = settings.collector_max_enqueue or state.max_per_run
    update_cursor = bool(body.get("updateCursor", True))

    res = state.runner.ingest_feed_items(
        items,
        source=source,
        max_enqueue=max_enq,
        update_cursor=update_cursor,
    )
    if res["enqueued"] > 0:
        state.wake_event.set()
    return 200, {
        "ok": True,
        "scanned": res["scanned"],
        "skipped": skipped,
        "enqueued": res["enqueued"],
        "jobIds": res["job_ids"],
        "cursorCount": res["cursor_count"],
        "queueStats": state.store.queue_stats(),
    }


def handle_internal_enrich_next(
    state: SetCastServerState, limit: int = 8
) -> tuple[int, dict[str, Any]]:
    """Atomically lease the earliest ``discovered`` jobs within the head-of-line window."""
    cd_rem = state.store.get_enrich_cooldown_remaining_seconds(source="gha")
    if cd_rem > 0:
        cd_state = state.store.get_enrich_cooldown_state()
        return 200, {
            "ok": True,
            "jobs": [],
            "cooldownActive": True,
            "cooldownRemainingSeconds": cd_rem,
            "cooldownReason": str(cd_state.get("reason") or ""),
        }
    settings = state.store.get_settings()
    try:
        safe_limit = int(limit)
        # Budget ~2 min per leased job so large batches do not expire mid-run.
        lease_s = max(120, min(1800, safe_limit * 120))
    except (TypeError, ValueError):
        safe_limit = 8
        lease_s = 900
    # Exclude jobs handed off to the local VPS enricher so GHA does not keep hitting blocks.
    leased = state.store.lease_jobs_for_enrich(
        limit=safe_limit,
        lease_seconds=max(600, lease_s),
        include_local_preferred=False,
        max_ahead=settings.enrich_max_ahead,
    )
    return 200, {
        "ok": True,
        "cooldownActive": False,
        "jobs": [
            {
                "id": j.id,
                "tracklistId": j.tracklist_id,
                "tracklistUrl": j.tracklist_url,
                "title": j.title,
                "queueOrder": j.queue_order,
                "leaseUntil": j.lease_until,
                "enrichRateLimitHits": int(j.enrich_rate_limit_hits or 0),
            }
            for j in leased
        ],
    }


def handle_internal_enrich_result(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Accept enriched details (or rate-limit/release/error feedback) for a leased job."""
    job_id = str(body.get("jobId") or "").strip()
    if not job_id or not _SAFE_ID_RE.match(job_id):
        return 400, {"error": "Invalid jobId."}
    job = state.store.get_job(job_id)
    if not job:
        return 404, {"error": "Job not found."}

    release_only = bool(body.get("releaseOnly", False))
    rate_limited = bool(body.get("rateLimited", False))
    set_global_cd = bool(body.get("setGlobalCooldown", False))
    error_text = str(body.get("error") or "").strip()[:400] or None
    raw_details = body.get("details")

    if isinstance(raw_details, dict):
        try:
            details = _sanitize_details_payload(
                raw_details, job.tracklist_id, job.tracklist_url
            )
        except ValueError as exc:
            return 400, {"error": str(exc)}
        updated = state.runner.apply_enrich_result(
            job_id, details=details, source="gha"
        )
        state.wake_event.set()
        return 200, {
            "ok": True,
            "job": updated.to_dict() if updated else None,
            "trackCount": len(details.tracks),
            "mediaSourceCount": len(details.media_sources),
        }

    if release_only:
        updated = state.runner.apply_enrich_result(
            job_id, release_only=True, source="gha"
        )
        return 200, {
            "ok": True,
            "released": True,
            "job": updated.to_dict() if updated else None,
        }

    if rate_limited:
        default_cd = state.store.get_settings().enrich_rate_limit_cooldown_minutes * 60
        try:
            cooldown_s = int(body.get("cooldownSeconds") or default_cd)
        except (TypeError, ValueError):
            cooldown_s = default_cd
        eff_mode = state.effective_enrich_mode()
        # In hybrid mode, hand off to the local VPS after the first GHA block;
        # in external mode, retry on GHA up to 3 times before giving up.
        updated = state.runner.apply_enrich_result(
            job_id,
            rate_limited=True,
            error=error_text,
            cooldown_seconds=max(60, min(7200, cooldown_s)),
            source="gha",
            set_global_cooldown=set_global_cd,
            allow_local_handoff=(eff_mode == "hybrid"),
            max_rate_limit_hits=1 if eff_mode == "hybrid" else 3,
        )
        if updated and updated.enrich_prefer_local:
            state.wake_event.set()
        return 200, {
            "ok": True,
            "job": updated.to_dict() if updated else None,
            "handedOffToLocal": bool(updated and updated.enrich_prefer_local),
            "enrichRateLimitHits": int(updated.enrich_rate_limit_hits or 0)
            if updated
            else 0,
        }

    updated = state.runner.apply_enrich_result(
        job_id, error=error_text or "Parsing error", source="gha"
    )
    return 200, {"ok": True, "job": updated.to_dict() if updated else None}


def handle_internal_tracked_next(
    state: SetCastServerState, limit: int | None = None
) -> tuple[int, dict[str, Any]]:
    """Return up to *limit* tracked releases older than configured min age for GHA refresh."""
    cd_rem = state.store.get_enrich_cooldown_remaining_seconds(source="gha")
    if cd_rem > 0:
        cd_state = state.store.get_enrich_cooldown_state()
        return 200, {
            "ok": True,
            "releases": [],
            "cooldownActive": True,
            "cooldownRemainingSeconds": cd_rem,
            "cooldownReason": str(cd_state.get("reason") or ""),
        }
    settings = state.store.get_settings()
    if not settings.tracked_enabled:
        return 200, {"ok": True, "releases": []}
    eff_limit = settings.tracked_max_per_run if limit is None else int(limit)
    if eff_limit <= 0:
        return 200, {"ok": True, "releases": []}
    cap = max(1, min(10, eff_limit))
    min_age_s = max(1, int(settings.tracked_min_age_hours)) * 3600
    due = state.runner.get_due_tracked_releases(
        limit=cap, min_age_seconds=min_age_s, touch_updated_at=True
    )
    return 200, {
        "ok": True,
        "cooldownActive": False,
        "releases": [
            {
                "tracklistId": rel.tracklist_id,
                "url": rel.url,
                "title": rel.title,
                "hasAudio": bool(rel.has_audio),
                "hasTimecodes": bool(rel.has_timecodes),
            }
            for rel in due
        ],
    }


def handle_internal_tracked_result(
    state: SetCastServerState, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Accept refreshed tracklist details for a tracked release and process it on the VPS."""
    tid = str(body.get("tracklistId") or "").strip()
    if not tid or not _SAFE_ID_RE.match(tid):
        return 400, {"error": "Invalid tracklistId."}

    tracked_list = state.store.get_tracked_releases()
    rel = next((r for r in tracked_list if r.tracklist_id == tid), None)
    if rel is None:
        return 404, {"error": "Tracked release not found."}

    if bool(body.get("rateLimited", False)):
        if bool(body.get("setGlobalCooldown", False)):
            default_cd = (
                state.store.get_settings().enrich_rate_limit_cooldown_minutes * 60
            )
            try:
                cooldown_s = int(body.get("cooldownSeconds") or default_cd)
            except (TypeError, ValueError):
                cooldown_s = default_cd
            state.store.set_enrich_cooldown(
                max(60, min(7200, cooldown_s)),
                reason=str(body.get("error") or f"tracked {tid} anti-bot"),
                source="gha",
            )
        return 200, {"ok": True, "status": "rate_limited"}

    raw_details = body.get("details")
    if not isinstance(raw_details, dict):
        return 400, {"error": "Field details must be an object."}
    try:
        details = _sanitize_details_payload(raw_details, rel.tracklist_id, rel.url)
    except ValueError as exc:
        return 400, {"error": str(exc)}

    state.store.save_tracklist_details(details)
    sync_exec = bool(body.get("sync", False))
    # Never scrape 1001Tracklists from the VPS here; GHA already fetched these details.
    if sync_exec:
        outcome = state.runner.process_tracked_release(
            rel, details_override=details, allow_remote_scrape=False
        )
        return 200, {
            "ok": True,
            "status": outcome,
            "trackCount": len(details.tracks),
            "mediaSourceCount": len(details.media_sources),
        }

    # Run audio/Telegram updates off the HTTP thread so the GHA callback returns promptly.
    def _run_bg() -> None:
        try:
            outcome = state.runner.process_tracked_release(
                rel, details_override=details, allow_remote_scrape=False
            )
            logger.info("Processed tracked release %s: %s", rel.tracklist_id, outcome)
        except Exception as exc:
            logger.warning("Tracked release %s error: %s", rel.tracklist_id, exc)

    threading.Thread(target=_run_bg, daemon=True).start()
    return 200, {
        "ok": True,
        "status": "scheduled",
        "trackCount": len(details.tracks),
        "mediaSourceCount": len(details.media_sources),
    }
