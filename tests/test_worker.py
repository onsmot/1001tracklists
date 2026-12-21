"""Unit tests for the self-hosted VPS SetCast Python worker package."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

from worker.api_server import (
    SetCastServerState,
    create_http_server,
    hash_password,
    verify_password,
    verify_telegram_init_data,
)
from worker.audio_pipeline import (
    build_download_strategies,
    normalize_bbc_url,
    resolve_bbc_audio_stream,
    validate_external_media_url,
)
from worker.audio_search import build_search_query, score_audio_candidate
from worker.job_runner import JobRunner, build_direct_order_batch
from worker.local_store import LocalStore
from worker.models import (
    AppSettings,
    PublishJob,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
    TracklistSummary,
)
from worker.scraper import (
    BeautifulSoup,
    ScraperClient,
    parse_rss_tracklists_xml,
    parse_tracklist_details_html,
    sanitize_tracklist_cues,
    validate_proxy_url,
)
from worker.telegram_client import build_telegram_post_texts, compact_tracks_text


class ModelsTests(unittest.TestCase):
    def test_publish_job_roundtrip_with_queue_fields(self) -> None:
        job = PublishJob(
            id="job_1",
            tracklist_id="abc123",
            tracklist_url="https://www.1001tracklists.com/tracklist/abc123/test.html",
            title="Artist - Live Set 2026-01-01",
            performer="Artist",
            format="mp3",
            publish_mode="photo_then_audio",
            send_to_telegram=True,
            status="completed",
            progress_text="Готово",
            file_size_bytes=52_428_800,
            bitrate_kbps=320,
            duration_seconds=3600,
            telegram_message_id=42,
            track_count=12,
            queue_order=7,
            batch_id="batch_1",
            retry_count=1,
            max_retries=2,
            created_at="2026-01-01T00:00:00.000Z",
            updated_at="2026-01-01T00:01:00.000Z",
        )
        raw = job.to_dict()
        self.assertEqual(raw["tracklistId"], "abc123")
        self.assertEqual(raw["queueOrder"], 7)
        self.assertEqual(raw["retryCount"], 1)
        restored = PublishJob.from_dict(raw)
        self.assertEqual(restored, job)

    def test_published_record_and_summary_roundtrip(self) -> None:
        rec = PublishedRecord(
            id="job_2",
            tracklist_id="xyz999",
            tracklist_url="https://www.1001tracklists.com/tracklist/xyz999/mix.html",
            title="DJ - Radio Show",
            performer="DJ",
            genres="Techno",
            artwork_url="https://example.com/cover.jpg",
            format="m4a",
            bitrate_kbps=256,
            file_size_bytes=40_000_000,
            duration_seconds=3500,
            track_count=1,
            source_platform="soundcloud",
            published_at="2026-01-02T00:00:00.000Z",
            cue_status="complete",
            telegram_tracklist_target=TelegramTracklistTarget(
                chat_id="-100123",
                placement="messages",
                message_ids=[101, 102],
                reply_to_message_id=99,
            ),
            tracks=[
                TrackItem(position="01", cue_seconds=255, cue_formatted="04:15", title="ID - Track")
            ],
        )
        restored = PublishedRecord.from_dict(rec.to_dict())
        self.assertEqual(restored.tracklist_id, "xyz999")
        self.assertEqual(restored.cue_status, "complete")
        self.assertEqual(restored.telegram_tracklist_target.message_ids, [101, 102])
        self.assertEqual(restored.tracks[0].cue_formatted, "04:15")


class LocalStoreTests(unittest.TestCase):
    def test_sqlite_wal_forwards_cues_and_requeue(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                # Settings default to vps
                self.assertEqual(store.get_settings().execution_backend, "vps")
                store.save_settings(AppSettings(audio_format="m4a", auto_poll_interval_minutes=15))
                self.assertEqual(store.get_settings().audio_format, "m4a")

                # Admin password hash
                hashed = hash_password("super-secret-pass")
                store.set_admin_password_hash(hashed)
                self.assertTrue(verify_password("super-secret-pass", store.get_admin_password_hash()))
                self.assertFalse(verify_password("wrong-pass", store.get_admin_password_hash()))

                # Telegram automatic forwards table (replaces Cloudflare D1)
                store.save_telegram_forward("-100123456", 55, -100999888, 777)
                self.assertEqual(store.get_telegram_forward("-100123456", 55), (-100999888, 777))
                self.assertEqual(store.get_telegram_forward("123456", 55), (-100999888, 777))

                # Cue points table (for Telegram Mini App)
                saved = store.save_cue_points(
                    tracklist_id="tl_cue_1",
                    tracks=[TrackItem(position="01", cue_seconds=125, cue_formatted="02:05", title="Artist - ID")],
                    cue_status="manual",
                    source="telegram_webapp",
                    updated_by="@dj_admin",
                )
                self.assertEqual(saved["cueStatus"], "manual")
                loaded = store.get_cue_points("tl_cue_1")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["tracks"][0]["cueFormatted"], "02:05")

                # Feed cache
                store.save_feed_cache(
                    [TracklistSummary(id="f1", url="https://www.1001tracklists.com/tracklist/f1/s.html", title="Mix 1")]
                )
                fc = store.get_feed_cache()
                self.assertIsNotNone(fc)
                self.assertEqual(fc["items"][0]["id"], "f1")

                # Interrupted job requeue
                store.save_job(
                    PublishJob(
                        id="job_mid",
                        tracklist_id="tl_mid",
                        tracklist_url="https://www.1001tracklists.com/tracklist/tl_mid/s.html",
                        title="Interrupted",
                        status="downloading",
                        queue_order=1,
                        created_at="2026-01-01T00:00:00.000Z",
                        updated_at="2026-01-01T00:00:00.000Z",
                    )
                )
                self.assertEqual(store.requeue_interrupted_jobs(), 1)
                self.assertEqual(store.get_job("job_mid").status, "ready")
            finally:
                store.close()


class JobRunnerTests(unittest.TestCase):
    def test_direct_order_batching_preserves_site_order(self) -> None:
        items = [
            TracklistSummary(id="first", url="u1", title="First on site"),
            TracklistSummary(id="second", url="u2", title="Second on site", kicker="EXCLUSIVE"),
            TracklistSummary(id="seen1", url="u3", title="Already Seen"),
            TracklistSummary(id="third", url="u4", title="Third on site"),
            TracklistSummary(id="fourth", url="u5", title="Fourth on site"),
        ]
        batch = build_direct_order_batch(items, lambda it: it.id == "seen1", max_enqueue=3)
        self.assertEqual([it.id for it in batch], ["first", "second", "third"])

    def test_failure_isolation_continues_to_next_job(self) -> None:
        """If job #1 fails permanently, job #2 MUST stay queued and succeed next."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                scraper = ScraperClient()
                runner = JobRunner(store=store, scraper=scraper)

                j1 = runner.enqueue_publish_job(
                    tracklist_id="tl_fail",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_fail/a.html",
                    title="Broken Set",
                    send_to_telegram=False,
                    queue_order=1,
                    max_retries=0,
                )
                j2 = runner.enqueue_publish_job(
                    tracklist_id="tl_ok",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_ok/b.html",
                    title="Good Set",
                    send_to_telegram=False,
                    queue_order=2,
                    max_retries=0,
                )

                def fake_details(url: str, force_refresh: bool = False) -> TracklistDetails:
                    if "tl_fail" in url:
                        raise RuntimeError("boom on first set")
                    return TracklistDetails(
                        id="tl_ok",
                        url=url,
                        title="DJ - Good Set",
                        performer="DJ",
                        set_title="Good Set",
                    )

                class FakePrep:
                    audio_paths: list[str] = []
                    total_size_bytes = 1024
                    bitrate_kbps = 320
                    duration_seconds = 3600
                    source_platform = "hearthis"
                    cover_hq_path = None
                    thumb_path = None

                with patch.object(scraper, "fetch_tracklist_details", side_effect=fake_details), patch.object(
                    runner, "_download_with_expanded_search", return_value=FakePrep()
                ):
                    self.assertTrue(runner.run_next_job())  # processes j1 (fails)
                    self.assertEqual(store.get_job(j1.id).status, "failed")
                    self.assertEqual(store.get_job(j2.id).status, "queued")  # NOT cancelled!

                    self.assertTrue(runner.run_next_job())  # processes j2 (succeeds)
                    self.assertEqual(store.get_job(j2.id).status, "completed")
                    self.assertFalse(runner.run_next_job())  # queue empty
            finally:
                store.close()

    def test_rate_limit_pauses_queue_without_burning_retries(self) -> None:
        from worker.scraper import RateLimitError

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                scraper = ScraperClient()
                runner = JobRunner(store=store, scraper=scraper)
                j1 = runner.enqueue_publish_job(
                    tracklist_id="tl_rl1",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_rl1/a.html",
                    title="Set 1",
                    send_to_telegram=False,
                    queue_order=1,
                    max_retries=2,
                )
                j2 = runner.enqueue_publish_job(
                    tracklist_id="tl_rl2",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_rl2/b.html",
                    title="Set 2",
                    send_to_telegram=False,
                    queue_order=2,
                    max_retries=2,
                )
                with patch.object(
                    scraper, "fetch_tracklist_details", side_effect=RateLimitError("anti-bot")
                ):
                    self.assertEqual(runner.run_queue(pace_seconds=0), 0)
                    saved1 = store.get_job(j1.id)
                    saved2 = store.get_job(j2.id)
                    self.assertEqual(saved1.status, "queued")
                    self.assertEqual(saved1.retry_count, 0)
                    self.assertIsNotNone(saved1.next_retry_at)
                    self.assertEqual(saved2.status, "queued")
                    self.assertEqual(saved2.retry_count, 0)
            finally:
                store.close()

    def test_tracklist_scraped_once_and_reused_from_sqlite_cache(self) -> None:
        from worker.models import MediaSource
        from worker.scraper import RateLimitError

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                scraper = ScraperClient()
                runner = JobRunner(store=store, scraper=scraper)
                details = TracklistDetails(
                    id="tl_once",
                    url="https://www.1001tracklists.com/tracklist/tl_once/set.html",
                    title="DJ - Cached Set",
                    performer="DJ",
                    set_title="Cached Set",
                    tracks=[TrackItem(position="01", cue_seconds=120, cue_formatted="02:00", title="Intro")],
                    media_sources=[
                        MediaSource(
                            platform="mixcloud",
                            url="https://www.mixcloud.com/dj/cached-set/",
                            label="Mixcloud",
                            downloadable=True,
                        )
                    ],
                )
                job = runner.enqueue_publish_job(
                    tracklist_id="tl_once",
                    tracklist_url=details.url,
                    title=details.title,
                    send_to_telegram=False,
                    queue_order=1,
                    max_retries=1,
                )

                class FakePrep:
                    audio_paths: list[str] = []
                    total_size_bytes = 2048
                    bitrate_kbps = 320
                    duration_seconds = 3600
                    source_platform = "mixcloud"
                    cover_hq_path = None
                    thumb_path = None

                # Attempt 1: scrapes once, saves to SQLite, then audio download fails transiently
                with patch.object(
                    scraper, "fetch_tracklist_details", return_value=details
                ) as mock_fetch, patch.object(
                    runner, "_download_with_expanded_search", side_effect=RuntimeError("temp audio err")
                ):
                    self.assertFalse(runner.run_next_job())
                    self.assertEqual(mock_fetch.call_count, 1)
                    self.assertIsNotNone(store.get_job(job.id).next_retry_at)

                cached = store.get_cached_tracklist_details("tl_once")
                self.assertIsNotNone(cached)
                self.assertEqual(cached.media_sources[0].url, "https://www.mixcloud.com/dj/cached-set/")
                self.assertEqual(cached.tracks[0].cue_formatted, "02:00")

                # Reset retry timer so attempt 2 runs immediately during an active anti-bot cooldown
                j_retry = store.get_job(job.id)
                j_retry.next_retry_at = None
                store.save_job(j_retry)
                scraper._record_subpage_rate_limit()

                # Attempt 2: MUST NOT touch 1001Tracklists even if it would throw RateLimitError
                with patch.object(
                    scraper, "fetch_tracklist_details", side_effect=RateLimitError("should not be called")
                ) as mock_fetch2, patch.object(
                    runner, "_download_with_expanded_search", return_value=FakePrep()
                ):
                    self.assertTrue(runner.run_next_job())
                    self.assertEqual(mock_fetch2.call_count, 0)
                    self.assertEqual(store.get_job(job.id).status, "completed")
            finally:
                store.close()


class AudioSearchTests(unittest.TestCase):
    def test_build_query_and_scoring(self) -> None:
        q = build_search_query("Solomun", "Live @ Pacha Ibiza", "2026-08-10")
        self.assertIn("Solomun", q)
        self.assertIn("2026", q)
        high = score_audio_candidate(
            q,
            "Solomun - Live Pacha Ibiza 2026 Full Set",
            performer="Solomun",
            candidate_duration_s=7100,
            target_duration_s=7200,
            target_date="2026-08-10",
        )
        low = score_audio_candidate(
            q,
            "Random Artist - Short Track",
            performer="Solomun",
            candidate_duration_s=180,
            target_duration_s=7200,
            target_date="2026-08-10",
        )
        self.assertGreater(high, 75.0)
        self.assertLess(low, 10.0)

    def test_mixcloud_query_variants_and_dedupe(self) -> None:
        from worker.audio_search import build_mixcloud_query_variants

        variants = build_mixcloud_query_variants(
            "ADDICTIVE SOUNDS",
            "ADDICTIVE SOUNDS - Addictive Sounds Podcast (Best of 2026, Part 1) 856 2026-12-18",
            "2026-12-18",
        )
        self.assertGreaterEqual(len(variants), 2)
        self.assertNotIn("2026-12-18", variants[0])
        self.assertNotIn("ADDICTIVE SOUNDS ADDICTIVE SOUNDS", variants[0])
        self.assertIn("856", variants[-1])
        self.assertTrue(any("Best of 2026" not in v and "856" in v for v in variants))



class ApiServerTests(unittest.TestCase):
    def test_auth_cue_points_webhook_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            dist_dir = Path(tmpdir) / "dist"
            dist_dir.mkdir(parents=True)
            (dist_dir / "index.html").write_text("<html>SetCast SPA</html>", encoding="utf-8")

            store = LocalStore(data_dir=data_dir)
            scraper = ScraperClient()
            runner = JobRunner(store=store, scraper=scraper)
            wake = threading.Event()
            state = SetCastServerState(
                store=store,
                scraper=scraper,
                runner=runner,
                dist_dir=dist_dir,
                wake_event=wake,
                webhook_secret="wh_secret_123",
            )
            server = create_http_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            def req(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                if headers:
                    hdrs.update(headers)
                r = urllib.request.Request(f"{base}{path}", data=raw, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            try:
                # Health public
                code, data = req("GET", "/api/health")
                self.assertEqual(code, 200)
                self.assertTrue(data["ok"])
                self.assertEqual(data["mode"], "vps")

                # Auth starts in setup mode
                code, st = req("GET", "/api/auth/status")
                self.assertEqual(code, 200)
                self.assertTrue(st["needsSetup"])

                # Protected endpoint rejects anonymous access
                code, _ = req("GET", "/api/bootstrap")
                self.assertEqual(code, 401)

                # One-time setup creates password & returns Bearer token
                code, setup_res = req("POST", "/api/auth/setup", {"password": "strongpassword123"})
                self.assertEqual(code, 200)
                token = setup_res["token"]

                # Second setup rejected
                code, _ = req("POST", "/api/auth/setup", {"password": "otherpassword123"})
                self.assertEqual(code, 409)

                # Authenticated bootstrap succeeds
                code, boot = req("GET", "/api/bootstrap", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(code, 200)
                self.assertIn("queueStats", boot)

                # Cue points PUT/GET via Bearer
                code, saved = req(
                    "PUT",
                    "/api/cue-points/tl_abc",
                    {"tracks": [{"position": "01", "cueSeconds": 90, "cueFormatted": "01:30", "title": "Track 1"}]},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(saved["cuePoints"]["tracklistId"], "tl_abc")

                # Cue points GET via verified Telegram WebApp initData
                bot_tok = "123456:TEST_BOT_TOKEN_FOR_UNIT_TEST"
                with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": bot_tok}):
                    auth_date = str(int(time.time()))
                    user_json = json.dumps({"id": 42, "username": "dj_test"})
                    pairs = {"auth_date": auth_date, "user": user_json}
                    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
                    sk = hmac.new(b"WebAppData", bot_tok.encode(), hashlib.sha256).digest()
                    h = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()
                    init_data = urllib.parse.urlencode({**pairs, "hash": h})
                    self.assertIsNotNone(verify_telegram_init_data(init_data, bot_tok))
                    code, got_cues = req(
                        "GET", "/api/cue-points/tl_abc", headers={"X-Telegram-Init-Data": init_data}
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(got_cues["cuePoints"]["tracks"][0]["cueFormatted"], "01:30")

                # Telegram webhook secret check & automatic forward persistence
                code, _ = req("POST", "/webhook/telegram", {"update_id": 1})
                self.assertEqual(code, 401)
                code, _ = req(
                    "POST",
                    "/webhook/telegram",
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 500,
                            "is_automatic_forward": True,
                            "chat": {"id": -100777},
                            "forward_from_chat": {"id": -100555},
                            "forward_from_message_id": 12,
                        },
                    },
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wh_secret_123"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(store.get_telegram_forward(-100555, 12), (-100777, 500))

                # Path traversal blocked
                code, _ = req("GET", "/../../etc/passwd")
                self.assertIn(code, (403, 404))
            finally:
                server.shutdown()
                server.server_close()
                store.close()


class TelegramFormattingTests(unittest.TestCase):
    def test_timecodes_are_plain_text_never_wrapped_in_code(self) -> None:
        tracks = [
            TrackItem(position="01", cue_seconds=0, cue_formatted="00:00", title="Intro - Original Mix"),
            TrackItem(position="02", cue_seconds=255, cue_formatted="04:15", title="Artist - Track & Bass"),
            TrackItem(position="03", cue_seconds=3750, cue_formatted="1:02:30", title="Closer"),
        ]
        header, tracklist_html, full_caption = build_telegram_post_texts(
            url="https://www.1001tracklists.com/tracklist/test/mix.html",
            date="2026-12-15",
            genres="Melodic House & Techno, Trance",
            tracks=tracks,
            settings=AppSettings(),
        )
        self.assertIn("#MelodicHouseTechno #Trance", header)
        self.assertIn("04:15 Artist - Track &amp; Bass", tracklist_html)
        self.assertIn("1:02:30 Closer", tracklist_html)
        self.assertNotIn("<code>", tracklist_html)
        self.assertNotIn("<code>", full_caption)

        compacted, _ = compact_tracks_text(tracklist_html, max_html_len=1010)
        self.assertNotIn("<code>", compacted)
        self.assertIn("04:15", compacted)


class ScraperTests(unittest.TestCase):
    def test_rss_parser_and_cue_sanitization(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Solomun - Live @ Ibiza 2026-08-10</title>
            <link>https://www.1001tracklists.com/tracklist/sol123/solomun-live.html</link>
            <description>20 Tracks, 3 ID's, 1:58:20, Melodic House &amp; Techno</description>
          </item>
        </channel></rss>
        """
        items = parse_rss_tracklists_xml(xml)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "sol123")
        cleaned = sanitize_tracklist_cues(
            [
                TrackItem(position="01", cue_seconds=0, cue_formatted="00:00", title="T1"),
                TrackItem(position="02", cue_seconds=0, cue_formatted="00:00", title="T2"),
                TrackItem(position="03", cue_seconds=310, cue_formatted="", title="T3"),
            ]
        )
        self.assertEqual(cleaned[0].cue_formatted, "00:00")
        self.assertEqual(cleaned[1].cue_formatted, "")
        self.assertEqual(cleaned[2].cue_formatted, "05:10")

    def test_validate_proxy_url(self) -> None:
        self.assertEqual(
            validate_proxy_url("http://user:pass@100.88.12.4:8888"),
            "http://user:pass@100.88.12.4:8888",
        )
        with self.assertRaises(ValueError):
            validate_proxy_url("http://127.0.0.1:8080")

    def test_normalize_mixcloud_url(self) -> None:
        from worker.scraper import _normalize_mixcloud_url

        self.assertEqual(
            _normalize_mixcloud_url(
                "https://www.mixcloud.com/widget/iframe/?hide_cover=1&amp;feed=%2FAddictiveSounds%2Faddictive-sounds-podcast-856%2F"
            ),
            "https://www.mixcloud.com/AddictiveSounds/addictive-sounds-podcast-856/",
        )
        self.assertEqual(
            _normalize_mixcloud_url(
                r"https:\/\/player-widget.mixcloud.com\/widget\/iframe\/?feed=https%3A%2F%2Fwww.mixcloud.com%2FAddictiveSounds%2Fep-856%2F"
            ),
            "https://www.mixcloud.com/AddictiveSounds/ep-856/",
        )
        self.assertIsNone(_normalize_mixcloud_url("https://www.mixcloud.com/discover/trance/"))
        self.assertIsNone(_normalize_mixcloud_url("https://www.mixcloud.com/AddictiveSounds/"))
        self.assertIsNone(_normalize_mixcloud_url("https://www.mixcloud.com/AddictiveSounds/uploads/"))

    @unittest.skipIf(BeautifulSoup is None, "beautifulsoup4 not installed in container")
    def test_parse_tracklist_details_html(self) -> None:
        html = """
        <html><head>
          <meta property="og:title" content="Test Artist - Test Set 2026-12-15" />
          <link rel="canonical" href="https://www.1001tracklists.com/tracklist/t123/test-set.html" />
        </head><body>
          <div class="tlpItem" id="tlp0">
            <span id="tlp0_tracknumber_value">01</span>
            <span class="cueValueField">04:15</span>
            <meta itemprop="name" content="Artist - Sample Track" />
          </div>
          <iframe src="https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/tracks/12345"></iframe>
        </body></html>
        """
        details = parse_tracklist_details_html(
            html, "https://www.1001tracklists.com/tracklist/t123/test-set.html"
        )
        self.assertEqual(details.id, "t123")
        self.assertEqual(details.tracks[0].cue_formatted, "04:15")


class AudioPipelineTests(unittest.TestCase):
    def test_normalize_and_validate_bbc_urls(self) -> None:
        url, pid = normalize_bbc_url("https://www.bbc.co.uk/sounds/play/m0035frv?partner=1001")
        self.assertEqual(url, "https://www.bbc.co.uk/programmes/m0035frv")
        self.assertEqual(pid, "m0035frv")
        self.assertEqual(
            validate_external_media_url("https://www.bbc.co.uk/programmes/m0035frv"),
            "https://www.bbc.co.uk/programmes/m0035frv",
        )

    def test_build_download_strategies_no_cookies_first(self) -> None:
        yt_strats = build_download_strategies(
            "youtube",
            yt_ck="/tmp/yt.txt",
            eff_proxy="http://proxy.example:8080",
        )
        first_yt_cookie_idx = next(i for i, s in enumerate(yt_strats) if s["cookies"] is not None)
        self.assertGreaterEqual(first_yt_cookie_idx, 4)
        self.assertTrue(all(s["cookies"] is None for s in yt_strats[:first_yt_cookie_idx]))

        mc_strats = build_download_strategies(
            "mixcloud",
            mc_ck="/tmp/mc.txt",
            eff_proxy="http://proxy.example:8080",
        )
        self.assertIsNone(mc_strats[0]["cookies"])
        self.assertEqual(mc_strats[2]["cookies"], "/tmp/mc.txt")

    def test_resolve_bbc_audio_stream_prefers_direct_and_reports_geo(self) -> None:
        def fake_fetch(url: str, proxy_url: str = "", timeout_s: float = 20.0) -> dict:
            if url.endswith("/playlist.json"):
                return {"defaultAvailableVersion": {"pid": "v0001234"}}
            if "/audio-nondrm-download/" in url:
                return {
                    "media": [
                        {
                            "kind": "audio",
                            "type": "audio/mpeg",
                            "bitrate": "320",
                            "connection": [{"href": "https://cdn.bbc.co.uk/high.mp3", "transferFormat": "plain"}],
                        }
                    ]
                }
            return {"media": []}

        with patch("worker.media.bbc.bbc_fetch_json", side_effect=fake_fetch):
            resolved = resolve_bbc_audio_stream("m0035frv")
        self.assertEqual(resolved["kind"], "direct")
        self.assertEqual(resolved["bitrate"], 320)


if __name__ == "__main__":
    unittest.main()
