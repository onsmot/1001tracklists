"""Stateless GitHub Actions Collector & Enricher (Workers 1 & 2).

Uses zero local database and zero Cloudflare D1 — the VPS SQLite database is the
single source of truth. Communicates exclusively over HTTPS with ``INGEST_SECRET``.

Modes (``--mode``):
    - ``collect`` (Worker 1, hourly): fetch 1001Tracklists homepage (``Last Added``
      with AJAX pagination up to ``MAX_ENQUEUE`` <= 100, no RSS mixing) and push to
      ``POST /api/internal/feed/ingest``.
    - ``enrich`` (Worker 2, every 30 min): lease up to ``MAX_ENRICH`` earliest
      ``discovered`` jobs, enrich each page, AND refresh up to ``MAX_TRACKED`` stale
      ``tracked_releases`` (older than 6h) via ``/api/internal/tracked/*``.
    - ``all`` (default): run both ``collect`` and ``enrich`` sequentially.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from .parsing import RateLimitError
from .scraper import ScraperClient


def _api_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "SetCast-GHA-Collector/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"VPS API {method} {path} returned HTTP {exc.code}: {detail}") from exc


def _run_collector(scraper: ScraperClient, base_url: str, token: str, max_enqueue: int) -> None:
    try:
        items = scraper.fetch_latest_tracklists(
            genre_slug="",
            include_rss=False,
            include_ajax_enrichment=(max_enqueue > 25),
            max_ajax_items=max_enqueue,
        )
        res = _api_request(
            base_url,
            token,
            "POST",
            "/api/internal/feed/ingest",
            {
                "source": "gha",
                "maxEnqueue": max_enqueue,
                "updateCursor": True,
                "items": [it.to_dict() for it in items],
            },
        )
        print(
            f"[ghaCollector] Feed ingest OK: fetched={len(items)}, scanned={res.get('scanned')}, "
            f"enqueued={res.get('enqueued')}, cursor={res.get('cursorCount')}"
        )
    except RateLimitError as exc:
        print(f"[ghaCollector] Homepage rate-limited (order untouched): {exc}")
    except Exception as exc:
        print(f"[ghaCollector] Feed ingest warning: {exc}", file=sys.stderr)


def _run_enricher(
    scraper: ScraperClient,
    base_url: str,
    token: str,
    max_enrich: int,
    max_tracked: int,
    cooldown_seconds: int = 900,
) -> None:
    # 1) Lease earliest discovered jobs within head-of-line window and enrich calmly
    leased_res = _api_request(base_url, token, "GET", f"/api/internal/enrich/next?limit={max_enrich}")
    if leased_res.get("cooldownActive"):
        rem = int(leased_res.get("cooldownRemainingSeconds") or 0)
        reason = str(leased_res.get("cooldownReason") or "anti-bot")
        print(
            f"[ghaEnricher] Global cooldown active (remaining={rem}s, reason={reason}); stopping calmly"
        )
        return
    jobs = leased_res.get("jobs") if isinstance(leased_res.get("jobs"), list) else []
    print(f"[ghaEnricher] Leased {len(jobs)} job(s) for enrichment")
    rate_limited = False

    for idx, job in enumerate(jobs):
        job_id = str(job.get("id") or "")
        url = str(job.get("tracklistUrl") or "")
        if not job_id or not url:
            continue
        if idx > 0:
            time.sleep(random.uniform(7.0, 12.0))
        try:
            details = scraper.fetch_tracklist_details(url)
            _api_request(
                base_url,
                token,
                "POST",
                "/api/internal/enrich/result",
                {"jobId": job_id, "details": details.to_dict()},
            )
            print(
                f"[ghaEnricher] Enriched #{job.get('queueOrder')} {job.get('tracklistId')}: "
                f"{len(details.tracks)} tracks, {len(details.media_sources)} media source(s)"
            )
        except RateLimitError as exc:
            rate_limited = True
            rl_res = _api_request(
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
            hits = rl_res.get("enrichRateLimitHits") or (int(job.get("enrichRateLimitHits") or 0) + 1)
            handed_off = bool(rl_res.get("handedOffToLocal"))
            released_cnt = 0
            for rem in jobs[idx + 1 :]:
                rem_id = str(rem.get("id") or "")
                if rem_id:
                    try:
                        _api_request(
                            base_url,
                            token,
                            "POST",
                            "/api/internal/enrich/result",
                            {
                                "jobId": rem_id,
                                "releaseOnly": True,
                            },
                        )
                        released_cnt += 1
                    except Exception:
                        pass
            handoff_note = "; handed off to VPS local enricher" if handed_off else ""
            print(
                f"[ghaEnricher] Rate-limited on #{job.get('queueOrder')} {job.get('tracklistId')} "
                f"(hit={hits}, reason={exc}{handoff_note}); global cooldown={cooldown_seconds}s; "
                f"released {released_cnt} remaining job(s) without cooldown"
            )
            break
        except Exception as exc:
            try:
                _api_request(
                    base_url,
                    token,
                    "POST",
                    "/api/internal/enrich/result",
                    {"jobId": job_id, "error": str(exc)},
                )
            except Exception as post_exc:
                print(f"[ghaEnricher] Failed to report error for {job_id}: {post_exc}", file=sys.stderr)
            print(f"[ghaEnricher] Failed #{job.get('queueOrder')} {job.get('tracklistId')}: {exc}")

    # 2) Refresh stale tracked releases (missing timecodes or audio, older than 6h)
    if rate_limited or max_tracked <= 0:
        return
    tracked_res = _api_request(base_url, token, "GET", f"/api/internal/tracked/next?limit={max_tracked}")
    if tracked_res.get("cooldownActive"):
        rem = int(tracked_res.get("cooldownRemainingSeconds") or 0)
        reason = str(tracked_res.get("cooldownReason") or "anti-bot")
        print(
            f"[ghaEnricher] Global cooldown active for tracked refresh "
            f"(remaining={rem}s, reason={reason}); stopping calmly"
        )
        return
    releases = tracked_res.get("releases") if isinstance(tracked_res.get("releases"), list) else []
    print(f"[ghaEnricher] Refreshing {len(releases)} tracked release(s)")

    for idx, rel in enumerate(releases):
        tid = str(rel.get("tracklistId") or "")
        url = str(rel.get("url") or "")
        if not tid or not url:
            continue
        if jobs or idx > 0:
            time.sleep(random.uniform(7.0, 12.0))
        try:
            details = scraper.fetch_tracklist_details(url, force_refresh=True)
            _api_request(
                base_url,
                token,
                "POST",
                "/api/internal/tracked/result",
                {"tracklistId": tid, "details": details.to_dict()},
            )
            print(
                f"[ghaEnricher] Tracked refreshed {tid}: "
                f"{len(details.tracks)} tracks, {len(details.media_sources)} media source(s)"
            )
        except RateLimitError as exc:
            try:
                _api_request(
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
            except Exception:
                pass
            print(
                f"[ghaEnricher] Rate-limited on tracked {tid} (reason={exc}); "
                f"global cooldown={cooldown_seconds}s; stopping calmly"
            )
            break
        except Exception as exc:
            print(f"[ghaEnricher] Failed tracked refresh {tid}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stateless SetCast GitHub Actions collector/enricher")
    parser.add_argument(
        "--mode",
        choices=("collect", "enrich", "all"),
        default="all",
        help="Run Worker 1 (collect), Worker 2 (enrich + tracked), or both (all).",
    )
    args = parser.parse_args(argv)

    base_url = (os.environ.get("VPS_BASE_URL") or "").strip().rstrip("/")
    token = (os.environ.get("INGEST_SECRET") or "").strip()
    if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
        print("[ghaCollector] VPS_BASE_URL must be an HTTPS URL.", file=sys.stderr)
        return 1
    if not token:
        print("[ghaCollector] INGEST_SECRET is required.", file=sys.stderr)
        return 1

    # Pull live settings from VPS SQLite (single source of truth).
    remote_cfg: dict[str, Any] = {}
    try:
        remote_cfg = _api_request(base_url, token, "GET", "/api/internal/config", timeout_s=15.0)
        print(
            f"[ghaCollector] Synced live config from VPS: mode={remote_cfg.get('enrichMode')}, "
            f"max_enqueue={remote_cfg.get('collectorMaxEnqueue')}, "
            f"max_enrich={remote_cfg.get('enrichMaxPerRun')}, "
            f"max_ahead={remote_cfg.get('enrichMaxAhead')}, "
            f"tracked={remote_cfg.get('trackedEnabled')}:{remote_cfg.get('trackedMaxPerRun')}, "
            f"cooldown_min={remote_cfg.get('enrichRateLimitCooldownMinutes')}"
        )
    except Exception as exc:
        print(f"[ghaCollector] Could not fetch /api/internal/config, using fallback env/defaults: {exc}")

    def _int_setting(env_key: str, cfg_key: str, default: int, lo: int, hi: int) -> int:
        raw_env = (os.environ.get(env_key) or "").strip()
        if raw_env:
            try:
                return max(lo, min(hi, int(raw_env)))
            except ValueError:
                pass
        if cfg_key in remote_cfg and remote_cfg.get(cfg_key) is not None:
            try:
                return max(lo, min(hi, int(remote_cfg[cfg_key])))
            except (TypeError, ValueError):
                pass
        return default

    max_enqueue = _int_setting("MAX_ENQUEUE", "collectorMaxEnqueue", 100, 1, 100)
    max_enrich = _int_setting("MAX_ENRICH", "enrichMaxPerRun", 10, 1, 20)
    tracked_enabled = bool(remote_cfg.get("trackedEnabled", True)) if remote_cfg else True
    max_tracked = _int_setting("MAX_TRACKED", "trackedMaxPerRun", 3, 0, 10) if tracked_enabled else 0
    cooldown_min = _int_setting("", "enrichRateLimitCooldownMinutes", 15, 5, 120)

    proxy_url = (os.environ.get("TRACKLISTS_PROXY_URL") or "").strip()
    scraper = ScraperClient(proxy_url=proxy_url)

    if args.mode in ("collect", "all"):
        _run_collector(scraper, base_url, token, max_enqueue=max_enqueue)
    if args.mode in ("enrich", "all"):
        _run_enricher(
            scraper,
            base_url,
            token,
            max_enrich=max_enrich,
            max_tracked=max_tracked,
            cooldown_seconds=cooldown_min * 60,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
