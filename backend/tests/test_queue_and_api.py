"""Unit tests for :mod:`backend.modules.pipeline` and :mod:`backend.api`."""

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

from backend.api import (
    BaseApiHandler,
    SetCastHandler,
    SetCastServerState,
    create_http_server,
)
from backend.core import (
    AppSettings,
    MediaSource,
    TrackItem,
    TracklistDetails,
    verify_telegram_init_data,
)
from backend.modules.catalog import RateLimitError, ScraperClient
from backend.modules.pipeline import JobRunner
from backend.storage import LocalStore


class QueueAndCacheTests(unittest.TestCase):
    """Verify failure isolation, rate-limit pause, poll dispatch, and scrape-once cache."""

    def test_dispatch_collector_poll_respects_mode_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                store.save_settings(AppSettings(collector_max_enqueue=42))
                scraper = ScraperClient()
                runner = JobRunner(store=store, scraper=scraper)

                with (
                    patch(
                        "backend.modules.pipeline.get_gha_dispatch_config",
                        return_value=None,
                    ),
                    patch.object(
                        runner,
                        "run_auto_poll_once",
                        return_value={"scanned": 10, "enqueued": 2},
                    ) as m_local,
                ):
                    res_ext = runner.dispatch_collector_poll(
                        effective_mode="external", fallback_max_per_run=8
                    )
                    self.assertEqual(res_ext["mode"], "skipped_external")
                    self.assertEqual(res_ext["maxEnqueue"], 42)
                    self.assertEqual(m_local.call_count, 0)

                    res_loc = runner.dispatch_collector_poll(
                        effective_mode="local", fallback_max_per_run=8
                    )
                    self.assertEqual(res_loc["mode"], "local")
                    m_local.assert_called_once_with(max_enqueue=42)

                with (
                    patch(
                        "backend.modules.pipeline.get_gha_dispatch_config",
                        return_value={
                            "token": "t",
                            "repo": "o/r",
                            "workflow_file": "w.yml",
                            "branch": "main",
                        },
                    ),
                    patch(
                        "backend.modules.pipeline.trigger_gha_collector",
                        return_value=True,
                    ) as m_gha,
                ):
                    res_gha = runner.dispatch_collector_poll(
                        effective_mode="hybrid", fallback_max_per_run=8
                    )
                    self.assertEqual(res_gha["mode"], "gha")
                    m_gha.assert_called_once_with(max_enqueue=42)
            finally:
                store.close()

    def test_rate_limit_pause_and_scrape_once_cache(self) -> None:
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
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=120,
                            cue_formatted="02:00",
                            title="Intro",
                        )
                    ],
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

                class _FakePrep:
                    audio_paths: list[str] = []
                    total_size_bytes = 2048
                    bitrate_kbps = 320
                    duration_seconds = 3600
                    source_platform = "mixcloud"
                    cover_hq_path = None
                    thumb_path = None

                with (
                    patch.object(
                        scraper, "fetch_tracklist_details", return_value=details
                    ) as m_fetch,
                    patch.object(
                        runner,
                        "_download_with_expanded_search",
                        side_effect=RuntimeError("temp audio err"),
                    ),
                ):
                    self.assertFalse(runner.run_next_job())
                    self.assertEqual(m_fetch.call_count, 1)
                    self.assertIsNotNone(store.get_job(job.id).next_retry_at)

                # Even during active anti-bot cooldown, cached job completes without re-scraping
                j_retry = store.get_job(job.id)
                j_retry.next_retry_at = None
                store.save_job(j_retry)
                scraper._record_subpage_rate_limit()

                with (
                    patch.object(
                        scraper,
                        "fetch_tracklist_details",
                        side_effect=RateLimitError("must not scrape"),
                    ) as m_fetch2,
                    patch.object(
                        runner,
                        "_download_with_expanded_search",
                        return_value=_FakePrep(),
                    ),
                ):
                    self.assertTrue(runner.run_next_job())
                    self.assertEqual(m_fetch2.call_count, 0)
                    self.assertEqual(store.get_job(job.id).status, "completed")
            finally:
                store.close()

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

                def fake_details(
                    url: str, force_refresh: bool = False
                ) -> TracklistDetails:
                    if "tl_fail" in url:
                        raise RuntimeError("boom on first set")
                    return TracklistDetails(
                        id="tl_ok",
                        url=url,
                        title="DJ - Good Set",
                        performer="DJ",
                        set_title="Good Set",
                    )

                class _FakePrep:
                    audio_paths: list[str] = []
                    total_size_bytes = 1024
                    bitrate_kbps = 320
                    duration_seconds = 3600
                    source_platform = "hearthis"
                    cover_hq_path = None
                    thumb_path = None

                with (
                    patch.object(
                        scraper, "fetch_tracklist_details", side_effect=fake_details
                    ),
                    patch.object(
                        runner,
                        "_download_with_expanded_search",
                        return_value=_FakePrep(),
                    ),
                ):
                    self.assertTrue(runner.run_next_job())
                    self.assertEqual(store.get_job(j1.id).status, "failed")
                    self.assertEqual(store.get_job(j2.id).status, "queued")

                    self.assertTrue(runner.run_next_job())
                    self.assertEqual(store.get_job(j2.id).status, "completed")
                    self.assertFalse(runner.run_next_job())
            finally:
                store.close()

    def test_rate_limit_pauses_queue_without_burning_retries(self) -> None:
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
                    scraper,
                    "fetch_tracklist_details",
                    side_effect=RateLimitError("anti-bot"),
                ):
                    self.assertFalse(runner.run_next_job())
                    saved1 = store.get_job(j1.id)
                    saved2 = store.get_job(j2.id)
                    self.assertEqual(saved1.status, "queued")
                    self.assertEqual(saved1.retry_count, 0)
                    self.assertIsNotNone(saved1.next_retry_at)
                    self.assertEqual(saved2.status, "queued")
                    self.assertEqual(saved2.retry_count, 0)
            finally:
                store.close()


class HttpApiTests(unittest.TestCase):
    """Verify SetCastHandler inheritance, auth flow, cue points, webhook, and path traversal."""

    def test_handler_inherits_reusable_base(self) -> None:
        self.assertTrue(issubclass(SetCastHandler, BaseApiHandler))

    def test_auth_cue_points_webhook_and_static_security(self) -> None:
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
                webhook_secret="wh_secret_123",
            )
            server = create_http_server("127.0.0.1", 0, state)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"

            def req(
                method: str,
                path: str,
                body: dict | None = None,
                headers: dict | None = None,
            ) -> tuple[int, dict]:
                raw = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                if headers:
                    hdrs.update(headers)
                r = urllib.request.Request(
                    f"{base}{path}", data=raw, headers=hdrs, method=method
                )
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                self.assertEqual(req("GET", "/api/health")[0], 200)
                metrics_req = urllib.request.Request(f"{base}/metrics", method="GET")
                with urllib.request.urlopen(metrics_req, timeout=5) as m_resp:
                    self.assertEqual(m_resp.status, 200)
                    metrics_body = m_resp.read().decode("utf-8")
                    self.assertIn("setcast_queue_jobs", metrics_body)
                    self.assertIn("setcast_up 1", metrics_body)
                    self.assertIn("setcast_process_resident_memory_bytes", metrics_body)
                    self.assertIn("setcast_storage_bytes", metrics_body)
                    self.assertIn("setcast_tracked_missing_audio", metrics_body)
                    self.assertIn("setcast_tracked_missing_timecodes", metrics_body)
                    self.assertIn("setcast_history_cue_status", metrics_body)
                    self.assertIn("setcast_scraper_requests_total", metrics_body)
                    self.assertIn("setcast_camoufox_total", metrics_body)
                self.assertEqual(
                    req("GET", "/metrics", headers={"X-Forwarded-For": "203.0.113.10"})[
                        0
                    ],
                    403,
                )
                self.assertEqual(
                    req(
                        "POST",
                        "/api/internal/alerts/grafana",
                        {"status": "firing", "alerts": []},
                        headers={"X-Forwarded-For": "203.0.113.10"},
                    )[0],
                    403,
                )
                with (
                    patch(
                        "backend.observability.alerts.notify_telegram_chat"
                    ) as m_notify,
                    patch.dict(
                        os.environ,
                        {
                            "TELEGRAM_BOT_TOKEN": "bot123:ABC",
                            "TELEGRAM_ADMIN_CHAT_ID": "111,222",
                        },
                    ),
                ):
                    code_alert, res_alert = req(
                        "POST",
                        "/api/internal/alerts/grafana",
                        {
                            "status": "firing",
                            "alerts": [
                                {
                                    "status": "firing",
                                    "labels": {"alertname": "DiskLow"},
                                    "annotations": {"summary": "Disk > 85%"},
                                }
                            ],
                        },
                    )
                    self.assertEqual(code_alert, 200)
                    self.assertEqual(res_alert.get("delivered"), 2)
                    self.assertEqual(m_notify.call_count, 2)
                    self.assertIn("DiskLow", m_notify.call_args_list[0].args[2])
                self.assertEqual(req("GET", "/api/bootstrap")[0], 401)
                code, setup = req(
                    "POST", "/api/auth/setup", {"password": "strongpassword123"}
                )
                self.assertEqual(code, 200)
                tok = setup["token"]
                self.assertEqual(
                    req("POST", "/api/auth/setup", {"password": "anotherpassword"})[0],
                    409,
                )
                self.assertEqual(
                    req(
                        "GET",
                        "/api/bootstrap",
                        headers={"Authorization": f"Bearer {tok}"},
                    )[0],
                    200,
                )

                code, _ = req(
                    "PUT",
                    "/api/cue-points/tl_abc",
                    {
                        "tracks": [
                            {
                                "position": "01",
                                "cueSeconds": 90,
                                "cueFormatted": "01:30",
                                "title": "Track 1",
                            }
                        ]
                    },
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertEqual(code, 200)

                bot_tok = "123456:TEST_BOT_TOKEN_FOR_UNIT_TEST"
                with (
                    patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": bot_tok}),
                    patch.object(state, "admin_chat_id", "111"),
                ):
                    pairs = {
                        "auth_date": str(int(time.time())),
                        "user": json.dumps({"id": 111, "username": "dj"}),
                    }
                    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
                    sk = hmac.new(
                        b"WebAppData", bot_tok.encode(), hashlib.sha256
                    ).digest()
                    h = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()
                    init_data = urllib.parse.urlencode({**pairs, "hash": h})
                    self.assertIsNotNone(verify_telegram_init_data(init_data, bot_tok))
                    code, cues = req(
                        "GET",
                        "/api/cue-points/tl_abc",
                        headers={"X-Telegram-Init-Data": init_data},
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(
                        cues["cuePoints"]["tracks"][0]["cueFormatted"], "01:30"
                    )

                # Manual HTML import endpoint: rejects mismatched ID, accepts matching job and wakes queue
                stuck_job = runner.enqueue_publish_job(
                    tracklist_id="tl_manual",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_manual/test-set.html",
                    title="Manual Set",
                    send_to_telegram=False,
                    queue_order=198,
                    initial_status="discovered",
                )
                stuck_job.enrich_rate_limit_hits = 5
                stuck_job.next_retry_at = "2099-01-01T00:00:00+00:00"
                store.save_job(stuck_job)

                code, _ = req(
                    "POST",
                    f"/api/jobs/{stuck_job.id}/details",
                    {
                        "details": {
                            "id": "tl_other",
                            "url": "https://www.1001tracklists.com/tracklist/tl_other/other.html",
                            "title": "Other Set",
                        }
                    },
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertEqual(code, 400)

                code, saved_resp = req(
                    "POST",
                    f"/api/jobs/{stuck_job.id}/details",
                    {
                        "details": {
                            "id": "tl_manual",
                            "url": stuck_job.tracklist_url,
                            "title": "DJ - Manual Set",
                            "performer": "DJ",
                            "tracks": [
                                {
                                    "position": "01",
                                    "cueSeconds": 0,
                                    "cueFormatted": "00:00",
                                    "title": "Intro",
                                }
                            ],
                            "mediaSources": [
                                {
                                    "platform": "soundcloud",
                                    "url": "https://soundcloud.com/dj/manual-set",
                                    "label": "SoundCloud",
                                    "downloadable": True,
                                }
                            ],
                        }
                    },
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(saved_resp["job"]["status"], "ready")
                self.assertEqual(saved_resp["job"]["queueOrder"], 198)
                self.assertIsNone(saved_resp["job"].get("nextRetryAt"))
                self.assertIsNone(saved_resp["job"].get("enrichRateLimitHits"))
                self.assertEqual(saved_resp["trackCount"], 1)
                self.assertIsNotNone(store.get_cached_tracklist_details("tl_manual"))

                self.assertEqual(
                    req("POST", "/webhook/telegram", {"update_id": 1})[0], 401
                )
                self.assertIn(req("GET", "/../../etc/passwd")[0], (403, 404))
            finally:
                server.shutdown()
                server.server_close()
                store.close()


if __name__ == "__main__":
    unittest.main()
