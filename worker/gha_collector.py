"""Stateless GitHub Actions Collector & Enricher (Workers 1 & 2).

Uses zero local database and zero Cloudflare D1 — the VPS SQLite database is the
single source of truth. Communicates exclusively over HTTPS with ``INGEST_SECRET``.

Steps:
    1. Fetch 1001Tracklists homepage (``Last Added`` only, no RSS mixing) and push
       to ``POST /api/internal/feed/ingest``.
    2. Lease up to ``MAX_ENRICH`` earliest ``discovered`` jobs from
       ``GET /api/internal/enrich/next``.
    3. Scrape each tracklist page with calm jitter and push parsed details (or
       ``rateLimited=true`` on anti-bot) to ``POST /api/internal/enrich/result``.
"""

from __future__ import annotations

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


def main() -> int:
    base_url = (os.environ.get("VPS_BASE_URL") or "").strip().rstrip("/")
    token = (os.environ.get("INGEST_SECRET") or "").strip()
    if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
        print("[ghaCollector] VPS_BASE_URL must be an HTTPS URL.", file=sys.stderr)
        return 1
    if not token:
        print("[ghaCollector] INGEST_SECRET is required.", file=sys.stderr)
        return 1

    try:
        max_enqueue = max(1, min(30, int(os.environ.get("MAX_ENQUEUE") or "8")))
    except ValueError:
        max_enqueue = 8
    try:
        max_enrich = max(1, min(20, int(os.environ.get("MAX_ENRICH") or "8")))
    except ValueError:
        max_enrich = 8

    proxy_url = (os.environ.get("TRACKLISTS_PROXY_URL") or "").strip()
    scraper = ScraperClient(proxy_url=proxy_url)

    # 1) Collect Last Added homepage (no RSS mixing) and push to VPS SQLite
    try:
        items = scraper.fetch_latest_tracklists(genre_slug="", include_rss=False)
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
            f"[ghaCollector] Feed ingest OK: scanned={res.get('scanned')}, "
            f"enqueued={res.get('enqueued')}, cursor={res.get('cursorCount')}"
        )
    except RateLimitError as exc:
        print(f"[ghaCollector] Homepage rate-limited (order untouched): {exc}")
    except Exception as exc:
        print(f"[ghaCollector] Feed ingest warning: {exc}", file=sys.stderr)

    # 2) Lease earliest discovered jobs and enrich each page calmly
    leased_res = _api_request(base_url, token, "GET", f"/api/internal/enrich/next?limit={max_enrich}")
    jobs = leased_res.get("jobs") if isinstance(leased_res.get("jobs"), list) else []
    print(f"[ghaCollector] Leased {len(jobs)} job(s) for enrichment")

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
                f"[ghaCollector] Enriched #{job.get('queueOrder')} {job.get('tracklistId')}: "
                f"{len(details.tracks)} tracks, {len(details.media_sources)} media source(s)"
            )
        except RateLimitError as exc:
            _api_request(
                base_url,
                token,
                "POST",
                "/api/internal/enrich/result",
                {
                    "jobId": job_id,
                    "rateLimited": True,
                    "cooldownSeconds": 900,
                    "error": str(exc),
                },
            )
            print(f"[ghaCollector] Rate-limited on #{job.get('queueOrder')}; stopping run calmly")
            # Release remaining leased jobs back to discovered without burning retries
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
                                "rateLimited": True,
                                "cooldownSeconds": 900,
                                "error": "Paused after earlier rate limit",
                            },
                        )
                    except Exception:
                        pass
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
                print(f"[ghaCollector] Failed to report error for {job_id}: {post_exc}", file=sys.stderr)
            print(f"[ghaCollector] Failed #{job.get('queueOrder')} {job.get('tracklistId')}: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
