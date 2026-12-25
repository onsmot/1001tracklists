"""Unit tests for logging safety, silent-skip fixes, and observability metrics."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.api.post_handlers import (
    handle_delete_post,
    handle_save_settings,
    handle_update_post,
)
from backend.api.responses import BaseApiHandler
from backend.core import (
    AppSettings,
    configure_logging,
    inc_audio_download,
    inc_audio_fallback_no_audio,
    inc_telegram_forward_saved,
    inc_tracked_check,
    record_publish_success,
    redact_secrets,
    set_telegram_webhook_health,
)
from backend.modules.audio.download.ffmpeg_tools import probe_duration_seconds, run_cmd
from backend.modules.catalog.parsing.listing_parser import parse_rss_tracklists_xml
from backend.modules.delivery.bot_api import (
    delete_telegram_messages,
    notify_telegram_chat,
    telegram_multipart_upload,
)
from backend.modules.delivery.publisher import _classify_comment_error, _try_send_comment
from backend.modules.delivery.webhook import handle_telegram_update
from backend.observability import alerts, metrics
from backend.storage import LocalStore


class ObservabilityAuditTests(unittest.TestCase):
    def test_configure_logging_silences_noisy_clients(self) -> None:
        configure_logging("INFO")
        for name in (
            "httpx",
            "httpcore",
            "telethon.client.uploads",
            "telethon.client.users",
        ):
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)

    def test_multipart_upload_redacts_token_on_api_and_network_error(self) -> None:
        token = "123456:SECRETTOKENVALUE"
        with tempfile.NamedTemporaryFile(suffix=".mp3") as tmp:
            tmp.write(b"abc")
            tmp.flush()

            fake_resp = MagicMock()
            fake_resp.status_code = 400
            fake_resp.json.return_value = {
                "ok": False,
                "error_code": 400,
                "description": f"Bad request for bot{token} ({token})",
            }
            fake_client = MagicMock()
            fake_client.__enter__.return_value = fake_client
            fake_client.post.return_value = fake_resp

            with patch("backend.modules.delivery.bot_api.httpx") as mock_httpx:
                mock_httpx.Timeout.return_value = None
                mock_httpx.Client.return_value = fake_client
                with self.assertRaises(RuntimeError) as ctx:
                    telegram_multipart_upload(
                        token,
                        "sendAudio",
                        {"chat_id": "1"},
                        {"audio": ("a.mp3", tmp.name, "audio/mpeg")},
                    )
            self.assertNotIn(token, str(ctx.exception))
            self.assertIn("<token>", str(ctx.exception))

            fake_client.post.side_effect = RuntimeError(
                f"Connect failed https://api.telegram.org/bot{token}/sendAudio"
            )
            with patch("backend.modules.delivery.bot_api.httpx") as mock_httpx:
                mock_httpx.Timeout.return_value = None
                mock_httpx.Client.return_value = fake_client
                with self.assertRaises(RuntimeError) as ctx2:
                    telegram_multipart_upload(
                        token,
                        "sendAudio",
                        {"chat_id": "1"},
                        {"audio": ("a.mp3", tmp.name, "audio/mpeg")},
                    )
            self.assertNotIn(token, str(ctx2.exception))

    def test_notify_telegram_chat_returns_bool_and_alerts_report_partial_failure(
        self,
    ) -> None:
        with patch(
            "backend.modules.delivery.bot_api.telegram_request",
            return_value={"message_id": 1},
        ):
            self.assertTrue(notify_telegram_chat("tok", "111", "<b>hi</b>"))
        with patch(
            "backend.modules.delivery.bot_api.telegram_request",
            side_effect=RuntimeError("boom"),
        ):
            self.assertFalse(notify_telegram_chat("tok", "111", "<b>hi</b>"))

        fake_state = SimpleNamespace(
            store=SimpleNamespace(get_telegram_credentials=lambda: ("tok", "-1001")),
            admin_chat_id="1,2",
        )
        with patch.object(
            alerts, "notify_telegram_chat", side_effect=[True, False]
        ), self.assertLogs("alerts", level="WARNING") as cm:
            code, payload = alerts.handle_grafana_alert(
                fake_state, {"status": "firing", "title": "Test"}
            )
        self.assertEqual(code, 502)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["delivered"], 1)
        self.assertEqual(payload["failed"], 1)
        self.assertTrue(any("incomplete" in line for line in cm.output))

    def test_delete_telegram_messages_warns_except_not_found(self) -> None:
        with patch(
            "backend.modules.delivery.bot_api.telegram_request",
            side_effect=RuntimeError("Bad Request: message to delete not found"),
        ):
            self.assertEqual(delete_telegram_messages("tok", "-1001", [10]), 0)

        with patch(
            "backend.modules.delivery.bot_api.telegram_request",
            side_effect=RuntimeError("Forbidden: not enough rights"),
        ), self.assertLogs("telegram", level="WARNING") as cm:
            self.assertEqual(delete_telegram_messages("tok", "-1001", [10]), 0)
        self.assertTrue(any("deleteMessage" in line for line in cm.output))

    def test_base_api_handler_logs_status_and_severity(self) -> None:
        handler = BaseApiHandler.__new__(BaseApiHandler)
        handler.command = "POST"
        handler.path = "/webhook/telegram?foo=bar"
        with self.assertLogs("api", level="WARNING") as cm:
            handler.log_message('"%s" %s %s', "POST /webhook/telegram HTTP/1.1", "401", "-")
        self.assertTrue(any("status=401" in line for line in cm.output))

        handler.path = "/api/health"
        with patch("backend.api.responses.logger") as mock_logger:
            handler.log_message('"%s" %s %s', "GET /api/health HTTP/1.1", "200", "-")
            mock_logger.info.assert_not_called()
            mock_logger.warning.assert_not_called()

    def test_webhook_logs_incomplete_forward_and_unauthorized_command(self) -> None:
        store = MagicMock()
        store.get_telegram_credentials.return_value = ("tok", "-1001")
        runner = MagicMock()
        ev = MagicMock()

        with self.assertLogs("telegram.webhook", level="WARNING") as cm:
            handle_telegram_update(
                {
                    "update_id": 42,
                    "message": {
                        "is_automatic_forward": True,
                        "chat": {"id": -1002},
                    },
                },
                store=store,
                runner=runner,
                wake_event=ev,
                max_per_run=5,
                is_authorized_chat=lambda c, u: False,
            )
        self.assertTrue(any("incomplete automatic forward" in line for line in cm.output))
        store.save_telegram_forward.assert_not_called()

        with self.assertLogs("telegram.webhook", level="WARNING") as cm2:
            handle_telegram_update(
                {
                    "update_id": 43,
                    "message": {
                        "text": "/poll",
                        "chat": {"id": 999},
                        "from": {"id": 888},
                    },
                },
                store=store,
                runner=runner,
                wake_event=ev,
                max_per_run=5,
                is_authorized_chat=lambda c, u: False,
            )
        self.assertTrue(any("unauthorized bot command" in line for line in cm2.output))

    def test_post_handlers_log_exceptions(self) -> None:
        record = SimpleNamespace(
            tracklist_id="abc123",
            tracklist_url="https://www.1001tracklists.com/tracklist/abc123/test.html",
            title="Test",
            genres="",
            date="",
            tracks=[],
            telegram_channel_id="-1001",
            telegram_photo_message_id=10,
            telegram_audio_message_id=11,
            telegram_message_id=10,
            telegram_tracklist_target=None,
        )
        state = SimpleNamespace(
            store=SimpleNamespace(
                get_history_record=lambda _tid: record,
                get_telegram_credentials=lambda: ("tok", "-1001"),
                get_settings=lambda: AppSettings(),
                delete_history_record=lambda _tid: None,
            )
        )
        with patch(
            "backend.api.post_handlers.update_published_telegram_post",
            side_effect=RuntimeError("boom"),
        ), self.assertLogs("api.posts", level="ERROR") as cm:
            code, _ = handle_update_post(state, {"tracklistId": "abc123"})
        self.assertEqual(code, 500)
        self.assertTrue(any("handle_update_post failed" in line for line in cm.output))

        with patch(
            "backend.api.post_handlers.delete_telegram_messages",
            side_effect=RuntimeError("denied"),
        ), self.assertLogs("api.posts", level="WARNING") as cm2:
            code, payload = handle_delete_post(
                state, {"tracklistId": "abc123", "deleteFromTelegram": True}
            )
        self.assertEqual(code, 200)
        self.assertEqual(payload["telegramWarning"], "denied")
        self.assertTrue(any("cleanup failed" in line for line in cm2.output))

        with self.assertLogs("api.posts", level="WARNING") as cm3:
            code, _ = handle_save_settings(
                state, {"key": "app_settings", "value": {"scraperProxyUrl": "ftp://bad"}}
            )
        self.assertEqual(code, 400)
        self.assertTrue(any("handle_save_settings failed" in line for line in cm3.output))

    def test_storage_warns_on_corrupt_json(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(Path(tmpdir))
            with sqlite3.connect(Path(tmpdir) / "setcast.db") as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    ("app_settings", "{not-json"),
                )
                conn.execute(
                    """
                    INSERT INTO cue_points (tracklist_id, tracks_json, cue_status, source, updated_at)
                    VALUES ('t1', '{bad', 'partial', 'manual', '2026-01-01T00:00:00Z')
                    """
                )
                conn.commit()
            with self.assertLogs("store", level="WARNING") as cm:
                s = store.get_settings()
            self.assertIsNotNone(s)
            self.assertTrue(any("Corrupt JSON" in line for line in cm.output))

            with self.assertLogs("store", level="WARNING") as cm2:
                cp = store.get_cue_points("t1")
            self.assertEqual(cp["tracks"], [])
            self.assertTrue(any("Corrupt cue_points" in line for line in cm2.output))

    def test_ffmpeg_and_rss_warn_on_fallback(self) -> None:
        with patch(
            "backend.modules.audio.download.ffmpeg_tools.subprocess.run",
            side_effect=OSError("ffprobe missing"),
        ), self.assertLogs("ffmpeg", level="WARNING") as cm:
            self.assertEqual(probe_duration_seconds(Path("/tmp/nonexistent.mp3")), 3600)
        self.assertTrue(any("ffprobe failed" in line for line in cm.output))

        with self.assertLogs("catalog.parser", level="WARNING") as cm2:
            self.assertEqual(parse_rss_tracklists_xml("<rss><broken"), [])
        self.assertTrue(any("RSS" in line for line in cm2.output))

    def test_comment_error_classification_and_new_metrics_exposed(self) -> None:
        self.assertEqual(
            _classify_comment_error(RuntimeError("can't parse entities")), "html_parse"
        )
        self.assertEqual(
            _classify_comment_error(RuntimeError("Forbidden: bot was kicked")),
            "forbidden",
        )
        self.assertEqual(
            _classify_comment_error(RuntimeError("Too Many Requests: retry after 5")),
            "rate_limited",
        )
        self.assertIsNone(
            _try_send_comment(
                token="tok",
                linked_chat_id=None,
                anchor_id=123,
                tracklist_html="<b>x</b>",
                wait_for_forward=lambda _m: None,
            )
        )
        set_telegram_webhook_health(True, 3)
        inc_telegram_forward_saved()
        inc_tracked_check("skipped")
        inc_audio_download("mixcloud", "http_403")
        inc_audio_fallback_no_audio()
        record_publish_success(1700000000.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(Path(tmpdir))
            fake_state = SimpleNamespace(
                store=store,
                scraper=SimpleNamespace(
                    rate_limit_remaining_seconds=lambda: 0,
                    proxy_url="",
                    metrics_snapshot=lambda: {"requests": {}, "camoufox": {}},
                ),
                worker_running=True,
            )
            text = metrics.render_prometheus_metrics(fake_state)

        for expected in (
            "setcast_telegram_webhook_ok 1",
            "setcast_telegram_webhook_pending_updates 3",
            "setcast_telegram_forward_saved_total",
            "setcast_telegram_comment_dropped_total",
            "setcast_telegram_requests_total",
            "setcast_history_missing_target 0",
            "setcast_audio_download_total",
            "setcast_audio_fallback_no_audio_total",
            "setcast_tracked_check_total",
            "setcast_http_requests_total",
            "setcast_alerts_delivery_failed_total",
            "setcast_job_head_age_seconds",
            "setcast_last_publish_timestamp_seconds",
        ):
            self.assertIn(expected, text)

    def test_alerts_truncation_and_unconfigured_skip_no_counter_loop(self) -> None:
        many = [
            {
                "status": "firing",
                "labels": {"alertname": f"Alert{i}"},
                "annotations": {"summary": "test"},
            }
            for i in range(9)
        ]
        rendered = alerts.format_grafana_alert_telegram_html({"alerts": many})
        self.assertIn("и ещё 3 алерт(ов)", rendered)

        fake_state = SimpleNamespace(
            store=SimpleNamespace(get_telegram_credentials=lambda: ("", "")),
            admin_chat_id="",
        )
        with patch.object(alerts, "inc_alerts_delivery_failed") as mock_inc:
            code, payload = alerts.handle_grafana_alert(fake_state, {"alerts": []})
        self.assertEqual(code, 200)
        self.assertEqual(payload.get("skipped"), "telegram_admin_unconfigured")
        mock_inc.assert_not_called()

    def test_redact_secrets_and_cookies_metric_filenames(self) -> None:
        raw = "GET https://api.telegram.org/bot123456:ABC_def-99/getMe via http://user:secret@proxy:8080"
        cleaned = redact_secrets(raw)
        self.assertNotIn("123456:ABC_def-99", cleaned)
        self.assertNotIn("user:secret", cleaned)
        self.assertIn("bot<token>", cleaned)
        self.assertIn("://<redacted>@proxy:8080", cleaned)

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            (data_dir / "youtube-cookies.txt").write_text("yt-cookie", encoding="utf-8")
            (data_dir / "mixcloud-cookies.txt").write_text("mc-cookie-data", encoding="utf-8")
            sizes = metrics._measure_storage_bytes(data_dir)
            self.assertEqual(
                sizes["cookies"], len("yt-cookie") + len("mc-cookie-data")
            )

    def test_run_cmd_drains_large_stderr_and_redacts_proxy_creds(self) -> None:
        import sys

        run_cmd(
            [sys.executable, "-c", "import sys; sys.stderr.write('x' * 131072)"],
            timeout_s=10,
            on_stdout_line=None,
        )
        with self.assertRaises(RuntimeError) as ctx:
            run_cmd(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stderr.write('http://alice:pw123@p:8080'); sys.exit(1)",
                ],
                timeout_s=10,
                on_stdout_line=None,
            )
        self.assertNotIn("alice:pw123", str(ctx.exception))
        self.assertIn("://<redacted>@p:8080", str(ctx.exception))

    def test_grafana_logs_component_variable_covers_real_loggers(self) -> None:
        import json
        import re

        root = Path(__file__).resolve().parent.parent.parent
        backend_loggers = set()
        for py_file in (root / "backend").rglob("*.py"):
            if "tests" in py_file.parts:
                continue
            for m in re.finditer(
                r'getLogger\(["\']([^"\']+)["\']\)',
                py_file.read_text(encoding="utf-8", errors="ignore"),
            ):
                backend_loggers.add(m.group(1))
        dashboard = json.loads(
            (
                root
                / "services/monitoring/grafana/provisioning/dashboards/json/setcast-logs.json"
            ).read_text(encoding="utf-8")
        )
        comp_var = next(
            v for v in dashboard["templating"]["list"] if v["name"] == "component"
        )
        listed = {c.strip() for c in comp_var["query"].split(",") if c.strip()}
        self.assertEqual(sorted(backend_loggers - listed), [])

    def test_tracked_preserves_manual_cue_points_and_retry_external_mode(self) -> None:
        from backend.core import PublishedRecord, TrackItem, TrackedRelease, TracklistDetails
        from backend.modules.pipeline import JobRunner

        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(Path(tmpdir))
            try:
                scraper = MagicMock()
                runner = JobRunner(store=store, scraper=scraper)
                rec = PublishedRecord(
                    id="job_1",
                    tracklist_id="tl_man",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_man/set.html",
                    title="Manual Set",
                    performer="DJ",
                    genres="House",
                    artwork_url="",
                    format="mp3",
                    bitrate_kbps=192,
                    file_size_bytes=100,
                    duration_seconds=3600,
                    track_count=1,
                    source_platform="soundcloud",
                    published_at="2026-01-01T00:00:00Z",
                    cue_status="manual",
                    telegram_channel_id="-1001",
                    telegram_audio_message_id=10,
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=60,
                            cue_formatted="01:00",
                            title="Manual Track",
                        )
                    ],
                )
                store.save_history_record(rec)
                store.save_cue_points(
                    "tl_man",
                    tracks=rec.tracks,
                    cue_status="manual",
                    source="admin",
                )
                rel = TrackedRelease(
                    tracklist_id="tl_man",
                    url=rec.tracklist_url,
                    title=rec.title,
                    performer=rec.performer,
                    artwork_url="",
                    has_audio=True,
                    has_timecodes=False,
                    updated_at="2026-01-01T00:00:00Z",
                )
                store.save_tracked_release(rel)
                scraped_details = TracklistDetails(
                    id="tl_man",
                    url=rec.tracklist_url,
                    title="Manual Set",
                    performer="DJ",
                    set_title="Manual Set",
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=120,
                            cue_formatted="02:00",
                            title="Scraped Track",
                        )
                    ],
                )
                with patch.object(
                    store, "get_telegram_credentials", return_value=("tok", "-1001")
                ):
                    outcome = runner.process_tracked_release(
                        rel, details_override=scraped_details, allow_remote_scrape=False
                    )
                self.assertEqual(outcome, "resolved")
                updated = store.get_history_record("tl_man")
                self.assertIsNotNone(updated)
                assert updated is not None
                self.assertEqual(updated.tracks[0].title, "Manual Track")
                self.assertEqual(updated.cue_status, "manual")

                job = runner.enqueue_publish_job(
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_ext/set.html",
                    initial_status="failed",
                )
                retried = runner.retry_job(job.id, external_mode=True)
                self.assertIsNotNone(retried)
                assert retried is not None
                self.assertEqual(retried.status, "discovered")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
