"""Unit tests for the 3-stage Last Added pipeline and stateless internal GHA API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from backend.api import SetCastServerState, create_http_server
from backend.core import TracklistSummary
from backend.modules.catalog import ScraperClient
from backend.modules.pipeline import JobRunner, build_last_added_chronological_batch
from backend.storage import LocalStore
from datetime import UTC


def _sum(tid: str, title: str | None = None) -> TracklistSummary:
    return TracklistSummary(
        id=tid,
        url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title=title or f"DJ - Set {tid}",
    )


class LastAddedPipelineTests(unittest.TestCase):
    """Verify chronological reversal, cursor cutoff, strict head-of-line, and leasing."""

    def test_last_added_reversal_and_cursor_blocks_old_sets(self) -> None:
        initial = [_sum(str(i)) for i in (10, 9, 8, 7, 6, 5, 4)]
        batch = build_last_added_chronological_batch(
            initial, lambda _it: False, cursor_ids=[], max_enqueue=8
        )
        self.assertEqual([it.id for it in batch], ["4", "5", "6", "7", "8", "9", "10"])

        # Later feed brings 12, 11 above 10; old unseen -5, -4 sit below cursor 10
        later = [
            _sum("12"),
            _sum("11"),
            _sum("10"),
            _sum("9"),
            _sum("neg5"),
            _sum("neg4"),
        ]
        next_batch = build_last_added_chronological_batch(
            later,
            lambda it: it.id in {"9", "10"},
            cursor_ids=["10", "9", "8"],
            max_enqueue=8,
        )
        self.assertEqual([it.id for it in next_batch], ["11", "12"])

    def test_strict_head_of_line_prevents_overtaking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                runner = JobRunner(store=store, scraper=ScraperClient())
                res = runner.ingest_feed_items(
                    [_sum("tl10"), _sum("tl09"), _sum("tl08")],
                    source="gha",
                    max_enqueue=8,
                )
                self.assertEqual(res["enqueued"], 3)
                jobs = sorted(store.load_jobs(10), key=lambda j: j.queue_order)
                self.assertEqual(
                    [j.tracklist_id for j in jobs], ["tl08", "tl09", "tl10"]
                )
                self.assertTrue(all(j.status == "discovered" for j in jobs))

                # Mark #2 (tl09) ready while #1 (tl08) is still discovered -> MUST NOT overtake
                store.mark_job_ready(jobs[1].id, title="Ready Second")
                self.assertIsNone(store.get_next_runnable_job(strict_head_of_line=True))

                # Enrich leasing grabs tl08 first, and a second lease skips already-leased tl08
                leased1 = store.lease_jobs_for_enrich(limit=1, lease_seconds=600)
                self.assertEqual([j.tracklist_id for j in leased1], ["tl08"])
                leased2 = store.lease_jobs_for_enrich(limit=1, lease_seconds=600)
                self.assertEqual([j.tracklist_id for j in leased2], ["tl10"])

                # Rate-limit releases tl08 back to discovered without changing order or burning retries
                runner.apply_enrich_result(
                    leased1[0].id, rate_limited=True, cooldown_seconds=300
                )
                reloaded = store.get_job(leased1[0].id)
                self.assertEqual(reloaded.status, "discovered")
                self.assertEqual(reloaded.queue_order, jobs[0].queue_order)
                self.assertEqual(reloaded.retry_count, 0)
            finally:
                store.close()

    def test_internal_api_auth_ingest_enrich_and_url_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            dist_dir = Path(tmpdir) / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text(
                "<html>SetCast</html>", encoding="utf-8"
            )

            store = LocalStore(data_dir=data_dir)
            scraper = ScraperClient()
            runner = JobRunner(store=store, scraper=scraper)
            state = SetCastServerState(
                store=store,
                scraper=scraper,
                runner=runner,
                dist_dir=dist_dir,
                wake_event=threading.Event(),
                ingest_secret="ing_secret_test_only",
                enrich_mode="external",
            )
            server = create_http_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            def req(
                method: str,
                path: str,
                body: dict | None = None,
                token: str | None = None,
            ) -> tuple[int, dict]:
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                if token is not None:
                    hdrs["Authorization"] = f"Bearer {token}"
                r = urllib.request.Request(
                    f"{base}{path}", data=raw, headers=hdrs, method=method
                )
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                # Auth enforcement
                self.assertEqual(req("GET", "/api/internal/status")[0], 401)
                self.assertEqual(
                    req("GET", "/api/internal/status", token="wrong")[0], 401
                )
                code, st = req(
                    "GET", "/api/internal/status", token="ing_secret_test_only"
                )
                self.assertEqual(code, 200)
                self.assertEqual(st["enrichMode"], "external")

                # Unconfigured secret returns 503
                state.ingest_secret = ""
                self.assertEqual(
                    req("GET", "/api/internal/status", token="ing_secret_test_only")[0],
                    503,
                )
                state.ingest_secret = "ing_secret_test_only"

                # Feed ingest reverses Last Added and ignores unsafe URLs
                code, ing = req(
                    "POST",
                    "/api/internal/feed/ingest",
                    {
                        "source": "gha",
                        "items": [
                            {
                                "id": "bad1",
                                "url": "http://127.0.0.1/evil",
                                "title": "Bad",
                            },
                            {
                                "id": "aa11",
                                "url": "https://www.1001tracklists.com/tracklist/aa11/newest.html",
                                "title": "DJ - Newest",
                            },
                            {
                                "id": "bb22",
                                "url": "https://www.1001tracklists.com/tracklist/bb22/older.html",
                                "title": "DJ - Older",
                            },
                        ],
                    },
                    token="ing_secret_test_only",
                )
                self.assertEqual(code, 200)
                self.assertEqual(ing["enqueued"], 2)
                self.assertEqual(ing["skipped"], 1)

                # Lease returns older (bb22) first!
                code, leased = req(
                    "GET",
                    "/api/internal/enrich/next?limit=2",
                    token="ing_secret_test_only",
                )
                self.assertEqual(code, 200)
                self.assertEqual(
                    [j["tracklistId"] for j in leased["jobs"]], ["bb22", "aa11"]
                )

                # Enrich result filters unsafe private media URL while saving valid source
                first_job = leased["jobs"][0]
                code, saved = req(
                    "POST",
                    "/api/internal/enrich/result",
                    {
                        "jobId": first_job["id"],
                        "details": {
                            "id": "bb22",
                            "url": first_job["tracklistUrl"],
                            "title": "DJ - Older",
                            "performer": "DJ",
                            "setTitle": "Older",
                            "tracks": [
                                {
                                    "position": "01",
                                    "cueSeconds": 60,
                                    "cueFormatted": "01:00",
                                    "title": "T1",
                                }
                            ],
                            "mediaSources": [
                                {
                                    "platform": "direct",
                                    "url": "http://169.254.169.254/latest",
                                    "downloadable": True,
                                },
                                {
                                    "platform": "soundcloud",
                                    "url": "https://soundcloud.com/dj/older",
                                    "downloadable": True,
                                },
                            ],
                        },
                    },
                    token="ing_secret_test_only",
                )
                self.assertEqual(code, 200)
                self.assertEqual(saved["job"]["status"], "ready")
                self.assertEqual(saved["mediaSourceCount"], 1)
                self.assertEqual(
                    store.get_cached_tracklist_details("bb22")
                    .media_sources[0]
                    .platform,
                    "soundcloud",
                )

                # Publisher head is now ready (bb22)
                head = store.get_next_runnable_job(strict_head_of_line=True)
                self.assertIsNotNone(head)
                self.assertEqual(head.tracklist_id, "bb22")
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_tracked_internal_endpoints_and_no_remote_scrape(self) -> None:
        import os
        from datetime import datetime, timedelta
        from unittest.mock import patch

        from backend.core import PublishedRecord, TrackedRelease

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            dist_dir = Path(tmpdir) / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text(
                "<html>SetCast</html>", encoding="utf-8"
            )

            store = LocalStore(data_dir=data_dir)
            scraper = ScraperClient()
            runner = JobRunner(store=store, scraper=scraper)
            state = SetCastServerState(
                store=store,
                scraper=scraper,
                runner=runner,
                dist_dir=dist_dir,
                wake_event=threading.Event(),
                ingest_secret="ing_secret_tracked",
                enrich_mode="external",
            )
            server = create_http_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            def req(
                method: str,
                path: str,
                body: dict | None = None,
                token: str | None = None,
            ) -> tuple[int, dict]:
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                if token is not None:
                    hdrs["Authorization"] = f"Bearer {token}"
                r = urllib.request.Request(
                    f"{base}{path}", data=raw, headers=hdrs, method=method
                )
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                # Seed a history record + stale tracked release (> 6h old)
                stale_ts = (
                    (datetime.now(UTC) - timedelta(hours=7))
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                )
                tl_url = "https://www.1001tracklists.com/tracklist/tr01/old.html"
                store.save_history_record(
                    PublishedRecord(
                        id="rec1",
                        tracklist_id="tr01",
                        tracklist_url=tl_url,
                        title="DJ - Tracked Set",
                        performer="DJ",
                        genres="",
                        artwork_url="",
                        format="mp3",
                        bitrate_kbps=320,
                        file_size_bytes=0,
                        duration_seconds=3600,
                        track_count=0,
                        source_platform="direct",
                        telegram_channel_id="-100123",
                        telegram_message_id=42,
                        published_at=stale_ts,
                    )
                )
                rel = TrackedRelease(
                    tracklist_id="tr01",
                    url=tl_url,
                    title="DJ - Tracked Set",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    updated_at=stale_ts,
                    created_at=stale_ts,
                )
                store.save_tracked_release(rel)
                # Force updated_at back 7h in SQLite
                with store._lock:
                    store._conn.execute(
                        "UPDATE tracked_releases SET data = ?, updated_at = ? WHERE tracklist_id = ?",
                        (
                            json.dumps({**rel.to_dict(), "updatedAt": stale_ts}),
                            stale_ts,
                            "tr01",
                        ),
                    )
                    store._conn.commit()

                # In external mode, local VPS follow-up check MUST NOT call scraper.fetch_tracklist_details
                with patch.dict(
                    os.environ,
                    {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHANNEL_ID": "-100123"},
                ):
                    with patch.object(
                        scraper,
                        "fetch_tracklist_details",
                        side_effect=AssertionError("must not scrape"),
                    ):
                        runner.run_tracked_releases_check_once(
                            allow_remote_scrape=False
                        )

                # Auth enforced on /api/internal/tracked/*
                self.assertEqual(req("GET", "/api/internal/tracked/next")[0], 401)

                # GHA fetches due tracked release; second immediate call returns empty (updated_at touched)
                code, nxt = req(
                    "GET",
                    "/api/internal/tracked/next?limit=3",
                    token="ing_secret_tracked",
                )
                self.assertEqual(code, 200)
                self.assertEqual([r["tracklistId"] for r in nxt["releases"]], ["tr01"])
                code, nxt2 = req(
                    "GET",
                    "/api/internal/tracked/next?limit=3",
                    token="ing_secret_tracked",
                )
                self.assertEqual(code, 200)
                self.assertEqual(nxt2["releases"], [])

                # GHA posts refreshed details with an unsafe private URL + valid HearThis URL
                with patch.dict(
                    os.environ,
                    {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHANNEL_ID": "-100123"},
                ):
                    with patch.object(
                        runner, "process_tracked_release", return_value="updated"
                    ) as m_proc:
                        code, saved = req(
                            "POST",
                            "/api/internal/tracked/result",
                            {
                                "tracklistId": "tr01",
                                "sync": True,
                                "details": {
                                    "id": "tr01",
                                    "url": tl_url,
                                    "title": "DJ - Tracked Set",
                                    "performer": "DJ",
                                    "setTitle": "Tracked Set",
                                    "tracks": [
                                        {
                                            "position": "01",
                                            "cueSeconds": 30,
                                            "cueFormatted": "00:30",
                                            "title": "Intro",
                                        }
                                    ],
                                    "mediaSources": [
                                        {
                                            "platform": "direct",
                                            "url": "http://127.0.0.1/secret",
                                            "downloadable": True,
                                        },
                                        {
                                            "platform": "hearthis",
                                            "url": "https://hearthis.at/dj/tracked/",
                                            "downloadable": True,
                                        },
                                    ],
                                },
                            },
                            token="ing_secret_tracked",
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(saved["status"], "updated")
                        self.assertEqual(saved["mediaSourceCount"], 1)
                        self.assertEqual(m_proc.call_count, 1)
                        cached = store.get_cached_tracklist_details("tr01")
                        self.assertEqual(cached.media_sources[0].platform, "hearthis")

                # max_enqueue=100 supported cleanly
                many = [_sum(f"m{i:03d}") for i in range(45)]
                ing = runner.ingest_feed_items(
                    many, source="gha", max_enqueue=100, update_cursor=False
                )
                self.assertEqual(ing["enqueued"], 45)
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_unified_settings_and_internal_config(self) -> None:
        from backend.api.post_handlers import handle_save_settings

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            dist_dir = Path(tmpdir) / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text(
                "<html>SetCast</html>", encoding="utf-8"
            )

            store = LocalStore(data_dir=data_dir)
            scraper = ScraperClient(proxy_url="http://100.102.210.104:8080")
            runner = JobRunner(store=store, scraper=scraper)
            state = SetCastServerState(
                store=store,
                scraper=scraper,
                runner=runner,
                dist_dir=dist_dir,
                wake_event=threading.Event(),
                ingest_secret="ing_secret_cfg",
                enrich_mode="external",
                env_proxy_url="http://100.102.210.104:8080",
            )
            server = create_http_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            def req(
                method: str, path: str, token: str | None = None
            ) -> tuple[int, dict]:
                hdrs = {"Authorization": f"Bearer {token}"} if token else {}
                r = urllib.request.Request(f"{base}{path}", headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                # Auth required on /api/internal/config
                self.assertEqual(req("GET", "/api/internal/config")[0], 401)
                code, cfg0 = req("GET", "/api/internal/config", token="ing_secret_cfg")
                self.assertEqual(code, 200)
                self.assertEqual(cfg0["enrichMode"], "external")
                self.assertEqual(cfg0["collectorMaxEnqueue"], 100)
                self.assertEqual(cfg0["enrichMaxPerRun"], 10)
                self.assertNotIn("ing_secret_cfg", json.dumps(cfg0))

                # Invalid local LAN proxy rejected cleanly
                bad_code, _ = handle_save_settings(
                    state,
                    {
                        "key": "app_settings",
                        "value": {"scraperProxyUrl": "http://192.168.1.1:8080"},
                    },
                )
                self.assertEqual(bad_code, 400)

                # UI override wins over .env immediately without restart
                ok_code, saved = handle_save_settings(
                    state,
                    {
                        "key": "app_settings",
                        "value": {
                            "enrichMode": "hybrid",
                            "collectorMaxEnqueue": 55,
                            "enrichMaxPerRun": 6,
                            "enrichRateLimitCooldownMinutes": 25,
                            "trackedEnabled": False,
                            "trackedMaxPerRun": 4,
                            "trackedMinAgeHours": 12,
                            "scraperProxyUrl": "http://100.102.210.104:8888",
                        },
                    },
                )
                self.assertEqual(ok_code, 200)
                self.assertEqual(
                    saved["pipelineRuntime"]["effectiveEnrichMode"], "hybrid"
                )
                self.assertEqual(saved["pipelineRuntime"]["activeSource"], "ui")
                self.assertEqual(state.scraper.proxy_url, "http://100.102.210.104:8888")

                code, cfg1 = req("GET", "/api/internal/config", token="ing_secret_cfg")
                self.assertEqual(code, 200)
                self.assertEqual(cfg1["enrichMode"], "hybrid")
                self.assertEqual(cfg1["collectorMaxEnqueue"], 55)
                self.assertEqual(cfg1["enrichMaxPerRun"], 6)
                self.assertEqual(cfg1["enrichRateLimitCooldownMinutes"], 25)
                self.assertFalse(cfg1["trackedEnabled"])

                # Clearing UI proxy falls back cleanly to .env proxy
                handle_save_settings(
                    state, {"key": "app_settings", "value": {"scraperProxyUrl": ""}}
                )
                self.assertEqual(state.scraper.proxy_url, "http://100.102.210.104:8080")
            finally:
                server.shutdown()
                server.server_close()
                store.close()

    def test_antibot_cooldown_release_only_handoff_and_head_window(self) -> None:
        from backend.api.internal_handlers import (
            handle_internal_config,
            handle_internal_enrich_next,
            handle_internal_enrich_result,
            handle_internal_tracked_next,
        )
        from backend.modules.catalog import describe_anti_bot_reason

        # 1) Exact anti-bot reason diagnostics (case-insensitive)
        self.assertIn(
            "Turnstile",
            describe_anti_bot_reason(403, "<div class='turnstile-container'></div>")
            or "",
        )
        self.assertIn(
            "overuse",
            describe_anti_bot_reason(200, "Access LIMITED DUE TO OVERUSE") or "",
        )
        self.assertIn("429", describe_anti_bot_reason(429, "rate limited") or "")
        self.assertIn("403", describe_anti_bot_reason(403, "denied") or "")
        self.assertIn("206", describe_anti_bot_reason(206, "partial") or "")
        self.assertIsNone(describe_anti_bot_reason(200, "<html>ok</html>"))

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            dist_dir = Path(tmpdir) / "dist"
            dist_dir.mkdir(parents=True)
            store = LocalStore(data_dir=data_dir)
            try:
                runner = JobRunner(store=store, scraper=ScraperClient())
                settings = store.get_settings()
                settings.enrich_max_ahead = 2
                store.save_settings(settings)

                state = SetCastServerState(
                    store=store,
                    scraper=runner.scraper,
                    runner=runner,
                    dist_dir=dist_dir,
                    wake_event=threading.Event(),
                    ingest_secret="ing_secret_rl",
                    enrich_mode="hybrid",
                )

                _, cfg = handle_internal_config(state)
                self.assertEqual(cfg["enrichMaxAhead"], 2)

                # Enqueue 4 sets in chronological order: j1 (head), j2, j3, j4
                runner.ingest_feed_items(
                    [_sum("j4"), _sum("j3"), _sum("j2"), _sum("j1")],
                    source="gha",
                    max_enqueue=10,
                )

                # 2) Head-of-line window (max_ahead=2) returns ONLY j1 and j2, never j3/j4
                code, leased_res = handle_internal_enrich_next(state, limit=10)
                self.assertEqual(code, 200)
                self.assertFalse(leased_res["cooldownActive"])
                self.assertEqual(
                    [j["tracklistId"] for j in leased_res["jobs"]], ["j1", "j2"]
                )

                j1_id = leased_res["jobs"][0]["id"]
                j2_id = leased_res["jobs"][1]["id"]

                # 3) Hit rate-limit on j1 in hybrid mode -> immediate handoff to local VPS proxy
                # with setGlobalCooldown on GHA + releaseOnly on innocent j2
                _, rl1 = handle_internal_enrich_result(
                    state,
                    {
                        "jobId": j1_id,
                        "rateLimited": True,
                        "setGlobalCooldown": True,
                        "cooldownSeconds": 900,
                        "error": "HTTP 403, Cloudflare Turnstile",
                    },
                )
                self.assertEqual(rl1["enrichRateLimitHits"], 1)
                self.assertTrue(rl1["handedOffToLocal"])

                _, rel2 = handle_internal_enrich_result(
                    state, {"jobId": j2_id, "releaseOnly": True}
                )
                self.assertTrue(rel2["released"])

                j1 = store.get_job(j1_id)
                j2 = store.get_job(j2_id)
                self.assertEqual(j1.status, "discovered")
                self.assertEqual(j1.retry_count, 0)
                self.assertEqual(j1.enrich_rate_limit_hits, 1)
                self.assertTrue(j1.enrich_prefer_local)
                self.assertIsNone(j1.next_retry_at)
                # Innocent j2 has NO cooldown and NO error
                self.assertEqual(j2.status, "discovered")
                self.assertIsNone(j2.next_retry_at)
                self.assertIsNone(j2.error)
                self.assertEqual(j2.enrich_rate_limit_hits, 0)

                # 4) Global cooldown blocks subsequent GHA enrich/tracked calls
                _, blocked_enr = handle_internal_enrich_next(state, limit=5)
                self.assertTrue(blocked_enr["cooldownActive"])
                self.assertEqual(blocked_enr["jobs"], [])
                self.assertIn("Turnstile", blocked_enr["cooldownReason"])
                _, blocked_trk = handle_internal_tracked_next(state, limit=3)
                self.assertTrue(blocked_trk["cooldownActive"])
                self.assertEqual(blocked_trk["releases"], [])

                # 5) GHA skips handed-off j1 even after cooldown clears, while local VPS prioritizes j1
                store.clear_enrich_cooldown(source="gha")
                self.assertTrue(store.has_local_preferred_discovered_job())
                self.assertTrue(
                    store.has_eligible_discovered_job(
                        include_local_preferred=False, max_ahead=2
                    )
                )
                _, gha_after = handle_internal_enrich_next(state, limit=5)
                self.assertEqual([j["tracklistId"] for j in gha_after["jobs"]], ["j2"])
                # Once j2 is leased, only local-preferred j1 and out-of-window j3/j4 remain
                self.assertFalse(
                    store.has_eligible_discovered_job(
                        include_local_preferred=False, max_ahead=2
                    )
                )

                # 6) Repeated hits without handoff (external/local) cap backoff at 30 min (~1800s)
                runner.apply_enrich_result(
                    j2_id,
                    rate_limited=True,
                    error="HTTP 429",
                    cooldown_seconds=900,
                    source="gha",
                )
                j2_hit1 = store.get_job(j2_id)
                self.assertIn("~15 мин", j2_hit1.progress_text)
                for _ in range(3):
                    runner.apply_enrich_result(
                        j2_id,
                        rate_limited=True,
                        error="HTTP 206, Cloudflare Turnstile",
                        cooldown_seconds=900,
                        source="gha",
                    )
                j2_capped = store.get_job(j2_id)
                self.assertIn("~30 мин", j2_capped.progress_text)
                self.assertFalse(
                    store.has_eligible_discovered_job(
                        include_local_preferred=False, max_ahead=2
                    )
                )
                local_leased = store.lease_jobs_for_enrich(
                    limit=1, prefer_local_only=True, max_ahead=2
                )
                self.assertEqual([j.tracklist_id for j in local_leased], ["j1"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
