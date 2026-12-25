"""Worker 2 (Enricher & Tracked Refresh): enrich queued jobs and refresh stale releases."""

from __future__ import annotations

import logging
import random
import time
from typing import Any

from ..parsing import RateLimitError
from ..scraping import ScraperClient
from .client import api_request

enricher_log = logging.getLogger("ghaEnricher")


def _release_remaining_jobs(
    base_url: str, token: str, jobs: list[dict[str, Any]]
) -> int:
    released_cnt = 0
    for rem in jobs:
        rem_id = str(rem.get("id") or "")
        if not rem_id:
            continue
        try:
            api_request(
                base_url,
                token,
                "POST",
                "/api/internal/enrich/result",
                {"jobId": rem_id, "releaseOnly": True},
            )
            released_cnt += 1
        except Exception as exc:
            enricher_log.warning("Failed to release leased job %s: %s", rem_id, exc)
    return released_cnt


def _report_job_error(base_url: str, token: str, job_id: str, exc: Exception) -> None:
    try:
        api_request(
            base_url,
            token,
            "POST",
            "/api/internal/enrich/result",
            {"jobId": job_id, "error": str(exc)},
        )
    except Exception as post_exc:
        enricher_log.error("Failed to report error for %s: %s", job_id, post_exc)


def _report_tracked_rate_limit(
    base_url: str,
    token: str,
    tid: str,
    cooldown_seconds: int,
    exc: RateLimitError,
) -> None:
    try:
        api_request(
            base_url,
            token,
            "POST",
            "/api/internal/tracked/result",
            {
                "tracklistId": tid,
                "rateLimited": True,
                "setGlobalCooldown": True,
                "cooldownSeconds": cooldown_seconds,
                "error": str(exc),
            },
        )
    except Exception as post_exc:
        enricher_log.warning(
            "Failed to report tracked rate limit for %s: %s", tid, post_exc
        )


def _refresh_single_tracked(
    scraper: ScraperClient,
    base_url: str,
    token: str,
    tid: str,
    url: str,
    cooldown_seconds: int,
) -> bool:
    """Refresh one tracked release. Return False when rate-limited and caller should stop."""
    try:
        details = scraper.fetch_tracklist_details(url, force_refresh=True)
        api_request(
            base_url,
            token,
            "POST",
            "/api/internal/tracked/result",
            {"tracklistId": tid, "details": details.to_dict()},
        )
        enricher_log.info(
            "Tracked refreshed %s: %s tracks, %s media source(s)",
            tid,
            len(details.tracks),
            len(details.media_sources),
        )
        return True
    except RateLimitError as exc:
        _report_tracked_rate_limit(base_url, token, tid, cooldown_seconds, exc)
        enricher_log.warning(
            "Rate-limited on tracked %s (reason=%s); global cooldown=%ss; stopping calmly",
            tid,
            exc,
            cooldown_seconds,
        )
        return False
    except Exception as exc:
        enricher_log.warning("Failed tracked refresh %s: %s", tid, exc)
        return True


def _refresh_tracked_releases(
    scraper: ScraperClient,
    base_url: str,
    token: str,
    max_tracked: int,
    cooldown_seconds: int,
    *,
    delay_first: bool,
) -> None:
    tracked_res = api_request(
        base_url, token, "GET", f"/api/internal/tracked/next?limit={max_tracked}"
    )
    if tracked_res.get("cooldownActive"):
        rem = int(tracked_res.get("cooldownRemainingSeconds") or 0)
        reason = str(tracked_res.get("cooldownReason") or "anti-bot")
        enricher_log.info(
            "Global cooldown active for tracked refresh (remaining=%ss, reason=%s); stopping calmly",
            rem,
            reason,
        )
        return
    releases = (
        tracked_res.get("releases")
        if isinstance(tracked_res.get("releases"), list)
        else []
    )
    enricher_log.info("Refreshing %s tracked release(s)", len(releases))

    for idx, rel in enumerate(releases):
        tid = str(rel.get("tracklistId") or "")
        url = str(rel.get("url") or "")
        if not tid or not url:
            continue
        # Pace requests with jitter (including after job enrichment when delay_first=True)
        # to avoid triggering 1001Tracklists anti-bot burst detection.
        if delay_first or idx > 0:
            time.sleep(random.uniform(7.0, 12.0))
        if not _refresh_single_tracked(
            scraper, base_url, token, tid, url, cooldown_seconds
        ):
            break


def _enrich_single_job(
    scraper: ScraperClient,
    base_url: str,
    token: str,
    job: dict[str, Any],
    remaining_jobs: list[dict[str, Any]],
    cooldown_seconds: int,
) -> bool:
    """Enrich one leased job. Return False when rate-limited and caller should stop."""
    job_id = str(job.get("id") or "")
    url = str(job.get("tracklistUrl") or "")
    try:
        details = scraper.fetch_tracklist_details(url)
        api_request(
            base_url,
            token,
            "POST",
            "/api/internal/enrich/result",
            {"jobId": job_id, "details": details.to_dict()},
        )
        enricher_log.info(
            "Enriched #%s %s: %s tracks, %s media source(s)",
            job.get("queueOrder"),
            job.get("tracklistId"),
            len(details.tracks),
            len(details.media_sources),
        )
        return True
    except RateLimitError as exc:
        rl_res = api_request(
            base_url,
            token,
            "POST",
            "/api/internal/enrich/result",
            {
                "jobId": job_id,
                "rateLimited": True,
                "setGlobalCooldown": True,
                "cooldownSeconds": cooldown_seconds,
                "error": str(exc),
            },
        )
        hits = rl_res.get("enrichRateLimitHits") or (
            int(job.get("enrichRateLimitHits") or 0) + 1
        )
        handed_off = bool(rl_res.get("handedOffToLocal"))
        # Release unattempted jobs immediately instead of waiting for lease_until to expire.
        released_cnt = _release_remaining_jobs(base_url, token, remaining_jobs)
        handoff_note = "; handed off to VPS local enricher" if handed_off else ""
        enricher_log.warning(
            "Rate-limited on #%s %s (hit=%s, reason=%s%s); global cooldown=%ss; released %s remaining job(s)",
            job.get("queueOrder"),
            job.get("tracklistId"),
            hits,
            exc,
            handoff_note,
            cooldown_seconds,
            released_cnt,
        )
        return False
    except Exception as exc:
        _report_job_error(base_url, token, job_id, exc)
        enricher_log.warning(
            "Failed #%s %s: %s", job.get("queueOrder"), job.get("tracklistId"), exc
        )
        return True


def run_enricher(
    scraper: ScraperClient,
    base_url: str,
    token: str,
    max_enrich: int,
    max_tracked: int,
    cooldown_seconds: int = 900,
) -> None:
    leased_res = api_request(
        base_url, token, "GET", f"/api/internal/enrich/next?limit={max_enrich}"
    )
    if leased_res.get("cooldownActive"):
        rem = int(leased_res.get("cooldownRemainingSeconds") or 0)
        reason = str(leased_res.get("cooldownReason") or "anti-bot")
        enricher_log.info(
            "Global cooldown active (remaining=%ss, reason=%s); stopping calmly",
            rem,
            reason,
        )
        return
    jobs = leased_res.get("jobs") if isinstance(leased_res.get("jobs"), list) else []
    enricher_log.info("Leased %s job(s) for enrichment", len(jobs))

    for idx, job in enumerate(jobs):
        if not job.get("id") or not job.get("tracklistUrl"):
            continue
        if idx > 0:
            # Jittered gap between consecutive tracklist pages reduces anti-bot blocks.
            time.sleep(random.uniform(7.0, 12.0))
        if not _enrich_single_job(
            scraper, base_url, token, job, jobs[idx + 1 :], cooldown_seconds
        ):
            return

    if max_tracked <= 0:
        return
    _refresh_tracked_releases(
        scraper,
        base_url,
        token,
        max_tracked,
        cooldown_seconds,
        delay_first=bool(jobs),
    )
