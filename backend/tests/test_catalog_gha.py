"""Unit tests for stateless GitHub Actions workers and VPS workflow_dispatch trigger."""

from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from backend.core import TrackItem, TracklistDetails, TracklistSummary
from backend.modules.catalog.gha import client as gha_client
from backend.modules.catalog.gha import collect as gha_collect
from backend.modules.catalog.gha import enrich as gha_enrich
from backend.modules.catalog.gha import main as gha_main
from backend.modules.catalog.parsing import RateLimitError
from backend.modules.pipeline import gha_trigger


def _fake_http_response(payload: dict | None, status: int = 200) -> MagicMock:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _sample_details(tid: str = "tl1") -> TracklistDetails:
    return TracklistDetails(
        id=tid,
        url=f"https://www.1001tracklists.com/tracklist/{tid}/test.html",
        title="DJ - Test Set",
        performer="DJ",
        set_title="Test Set",
        date="2026-01-01",
        duration="01:00:00",
        genres="House",
        artwork_url="",
        tracks=[
            TrackItem(
                position="01", cue_seconds=0, cue_formatted="00:00", title="Intro"
            )
        ],
        media_sources=[],
    )


class GhaClientTests(unittest.TestCase):
    def test_api_request_success_empty_and_http_error(self) -> None:
        with patch(
            "urllib.request.urlopen", return_value=_fake_http_response({"ok": True})
        ) as mock_open:
            res = gha_client.api_request(
                "https://setcast.example.com/",
                "secret-tok",
                "POST",
                "/api/internal/feed/ingest",
                {"items": []},
            )
            self.assertEqual(res, {"ok": True})
            req = mock_open.call_args.args[0]
            self.assertEqual(
                req.full_url, "https://setcast.example.com/api/internal/feed/ingest"
            )
            self.assertEqual(req.get_header("Authorization"), "Bearer secret-tok")
            self.assertEqual(req.get_header("Content-type"), "application/json")

        with patch("urllib.request.urlopen", return_value=_fake_http_response(None)):
            self.assertEqual(
                gha_client.api_request(
                    "https://setcast.example.com", "tok", "GET", "/api/internal/config"
                ),
                {},
            )

        err = urllib.error.HTTPError(
            "https://setcast.example.com/api/internal/config",
            403,
            "Forbidden",
            {},
            io.BytesIO(b"bad token"),
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                gha_client.api_request(
                    "https://setcast.example.com", "tok", "GET", "/api/internal/config"
                )


class GhaCollectTests(unittest.TestCase):
    def test_run_collector_success_rate_limit_and_error(self) -> None:
        scraper = MagicMock()
        scraper.fetch_latest_tracklists.return_value = [
            TracklistSummary(
                id="s1",
                url="https://www.1001tracklists.com/tracklist/s1/set.html",
                title="DJ - Set",
                date="2026-01-01",
                genres="Techno",
            )
        ]
        with patch.object(
            gha_collect,
            "api_request",
            return_value={"scanned": 1, "enqueued": 1, "cursorCount": 5},
        ) as mock_api:
            gha_collect.run_collector(
                scraper, "https://vps.example", "tok", max_enqueue=40
            )
            scraper.fetch_latest_tracklists.assert_called_once_with(
                genre_slug="",
                include_rss=False,
                include_ajax_enrichment=True,
                max_ajax_items=40,
            )
            self.assertEqual(mock_api.call_args.args[3], "/api/internal/feed/ingest")
            self.assertEqual(mock_api.call_args.args[4]["source"], "gha")

        scraper.fetch_latest_tracklists.side_effect = RateLimitError("overuse")
        with patch.object(gha_collect, "api_request") as mock_api:
            gha_collect.run_collector(
                scraper, "https://vps.example", "tok", max_enqueue=10
            )
            mock_api.assert_not_called()

        scraper.fetch_latest_tracklists.side_effect = RuntimeError("network boom")
        with patch.object(gha_collect, "api_request") as mock_api:
            gha_collect.run_collector(
                scraper, "https://vps.example", "tok", max_enqueue=10
            )
            mock_api.assert_not_called()


class GhaEnrichTests(unittest.TestCase):
    def test_run_enricher_cooldown_stops_immediately(self) -> None:
        scraper = MagicMock()
        with patch.object(
            gha_enrich,
            "api_request",
            return_value={
                "cooldownActive": True,
                "cooldownRemainingSeconds": 120,
                "cooldownReason": "overuse",
            },
        ) as mock_api:
            gha_enrich.run_enricher(
                scraper, "https://vps.example", "tok", max_enrich=5, max_tracked=2
            )
            self.assertEqual(mock_api.call_count, 1)
            scraper.fetch_tracklist_details.assert_not_called()

    def test_run_enricher_enriches_jobs_and_refreshes_tracked(self) -> None:
        scraper = MagicMock()
        scraper.fetch_tracklist_details.side_effect = [
            _sample_details("j1"),
            _sample_details("t1"),
        ]
        responses = [
            {
                "jobs": [
                    {
                        "id": "job1",
                        "tracklistId": "j1",
                        "queueOrder": 1,
                        "tracklistUrl": "https://www.1001tracklists.com/tracklist/j1/a.html",
                    },
                    {"id": "", "tracklistUrl": ""},
                ]
            },
            {"ok": True},
            {
                "releases": [
                    {
                        "tracklistId": "t1",
                        "url": "https://www.1001tracklists.com/tracklist/t1/b.html",
                    },
                    {"tracklistId": "", "url": ""},
                ]
            },
            {"ok": True},
        ]
        with (
            patch.object(gha_enrich, "api_request", side_effect=responses) as mock_api,
            patch("time.sleep"),
        ):
            gha_enrich.run_enricher(
                scraper,
                "https://vps.example",
                "tok",
                max_enrich=5,
                max_tracked=2,
                cooldown_seconds=600,
            )
            self.assertEqual(mock_api.call_count, 4)
            self.assertEqual(
                mock_api.call_args_list[1].args[3], "/api/internal/enrich/result"
            )
            self.assertEqual(
                mock_api.call_args_list[3].args[3], "/api/internal/tracked/result"
            )

    def test_run_enricher_rate_limit_releases_remaining_jobs(self) -> None:
        scraper = MagicMock()
        scraper.fetch_tracklist_details.side_effect = RateLimitError("HTTP 403 overuse")
        jobs = [
            {
                "id": "job1",
                "tracklistId": "j1",
                "queueOrder": 1,
                "tracklistUrl": "https://www.1001tracklists.com/tracklist/j1/a.html",
            },
            {
                "id": "job2",
                "tracklistId": "j2",
                "queueOrder": 2,
                "tracklistUrl": "https://www.1001tracklists.com/tracklist/j2/b.html",
            },
            {"id": ""},
        ]
        responses = [
            {"jobs": jobs},
            {"enrichRateLimitHits": 2, "handedOffToLocal": True},
            {"ok": True},
        ]
        with patch.object(gha_enrich, "api_request", side_effect=responses) as mock_api:
            gha_enrich.run_enricher(
                scraper, "https://vps.example", "tok", max_enrich=5, max_tracked=0
            )
            self.assertEqual(mock_api.call_count, 3)
            self.assertTrue(mock_api.call_args_list[1].args[4]["rateLimited"])
            self.assertEqual(
                mock_api.call_args_list[2].args[4],
                {"jobId": "job2", "releaseOnly": True},
            )

    def test_run_enricher_job_error_continues_to_tracked_cooldown_and_errors(
        self,
    ) -> None:
        scraper = MagicMock()
        scraper.fetch_tracklist_details.side_effect = [
            RuntimeError("parse fail"),
            _sample_details("t1"),
        ]
        responses = [
            {
                "jobs": [
                    {
                        "id": "job1",
                        "tracklistId": "j1",
                        "queueOrder": 1,
                        "tracklistUrl": "https://www.1001tracklists.com/tracklist/j1/a.html",
                    },
                    {
                        "id": "job2",
                        "tracklistId": "j2",
                        "queueOrder": 2,
                        "tracklistUrl": "https://www.1001tracklists.com/tracklist/j2/b.html",
                    },
                ]
            },
            {"ok": True},
            {"ok": True},
            {
                "cooldownActive": True,
                "cooldownRemainingSeconds": 60,
                "cooldownReason": "cap",
            },
        ]
        with (
            patch.object(gha_enrich, "api_request", side_effect=responses) as mock_api,
            patch("time.sleep"),
        ):
            gha_enrich.run_enricher(
                scraper, "https://vps.example", "tok", max_enrich=2, max_tracked=2
            )
        self.assertEqual(mock_api.call_count, 4)
        self.assertEqual(scraper.fetch_tracklist_details.call_count, 2)
        first_job_payload = mock_api.call_args_list[1].args[4]
        self.assertEqual(first_job_payload["jobId"], "job1")
        self.assertIn("parse fail", first_job_payload["error"])
        second_job_payload = mock_api.call_args_list[2].args[4]
        self.assertEqual(second_job_payload["jobId"], "job2")
        self.assertIn("details", second_job_payload)
        self.assertEqual(mock_api.call_args_list[3].args[2], "GET")
        self.assertEqual(
            mock_api.call_args_list[3].args[3], "/api/internal/tracked/next?limit=2"
        )

    def test_tracked_rate_limit_and_error_helpers(self) -> None:
        scraper = MagicMock()
        scraper.fetch_tracklist_details.side_effect = [
            RuntimeError("temporary fail"),
            RateLimitError("blocked"),
        ]
        with patch.object(
            gha_enrich,
            "api_request",
            side_effect=[{"ok": True}, RuntimeError("post fail")],
        ):
            self.assertTrue(
                gha_enrich._refresh_single_tracked(
                    scraper, "https://vps.example", "tok", "t1", "https://u1", 300
                )
            )
            self.assertFalse(
                gha_enrich._refresh_single_tracked(
                    scraper, "https://vps.example", "tok", "t2", "https://u2", 300
                )
            )

        with patch.object(gha_enrich, "api_request", side_effect=RuntimeError("boom")):
            self.assertEqual(
                gha_enrich._release_remaining_jobs(
                    "https://vps.example", "tok", [{"id": "x"}]
                ),
                0,
            )
            gha_enrich._report_job_error(
                "https://vps.example", "tok", "x", RuntimeError("err")
            )

    def test_refresh_tracked_multiple_stops_on_rate_limit(self) -> None:
        scraper = MagicMock()
        scraper.fetch_tracklist_details.side_effect = [
            RateLimitError("stop"),
            _sample_details("t2"),
        ]
        with (
            patch.object(
                gha_enrich,
                "api_request",
                side_effect=[
                    {
                        "releases": [
                            {"tracklistId": "t1", "url": "https://u1"},
                            {"tracklistId": "t2", "url": "https://u2"},
                        ]
                    },
                    {"ok": True},
                ],
            ),
            patch("time.sleep") as mock_sleep,
        ):
            gha_enrich._refresh_tracked_releases(
                scraper, "https://vps.example", "tok", 2, 300, delay_first=False
            )
            mock_sleep.assert_not_called()
            self.assertEqual(scraper.fetch_tracklist_details.call_count, 1)


class GhaMainTests(unittest.TestCase):
    def test_resolve_int_setting_precedence_and_clamping(self) -> None:
        with patch.dict(os.environ, {"TEST_K": "999"}, clear=False):
            self.assertEqual(
                gha_main._resolve_int_setting({"cfg": 10}, "TEST_K", "cfg", 5, 1, 50),
                50,
            )
        with patch.dict(os.environ, {"TEST_K": "bad"}, clear=False):
            self.assertEqual(
                gha_main._resolve_int_setting({"cfg": 0}, "TEST_K", "cfg", 5, 1, 50), 1
            )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                gha_main._resolve_int_setting({"cfg": "oops"}, "", "cfg", 7, 1, 50), 7
            )

    def test_main_validates_env_and_dispatches_modes(self) -> None:
        with patch.object(gha_main, "configure_logging"):
            with patch.dict(
                os.environ,
                {"VPS_BASE_URL": "http://insecure.example.com", "INGEST_SECRET": "s"},
                clear=True,
            ):
                self.assertEqual(gha_main.main(["--mode", "collect"]), 1)
            with patch.dict(
                os.environ,
                {"VPS_BASE_URL": "https://vps.example.com", "INGEST_SECRET": ""},
                clear=True,
            ):
                self.assertEqual(gha_main.main(["--mode", "collect"]), 1)

            with (
                patch.dict(
                    os.environ,
                    {"VPS_BASE_URL": "https://vps.example.com", "INGEST_SECRET": "sec"},
                    clear=True,
                ),
                patch.object(
                    gha_main,
                    "api_request",
                    return_value={
                        "collectorMaxEnqueue": 30,
                        "enrichMaxPerRun": 4,
                        "trackedEnabled": False,
                        "enrichRateLimitCooldownMinutes": 20,
                    },
                ),
                patch.object(gha_main, "run_collector") as mock_collect,
                patch.object(gha_main, "run_enricher") as mock_enrich,
                patch.object(gha_main, "ScraperClient"),
            ):
                self.assertEqual(gha_main.main(["--mode", "all"]), 0)
                mock_collect.assert_called_once()
                mock_enrich.assert_called_once()
                self.assertEqual(mock_enrich.call_args.kwargs["max_tracked"], 0)
                self.assertEqual(mock_enrich.call_args.kwargs["cooldown_seconds"], 1200)

            with (
                patch.dict(
                    os.environ,
                    {"VPS_BASE_URL": "http://127.0.0.1:8000", "INGEST_SECRET": "sec"},
                    clear=True,
                ),
                patch.object(
                    gha_main, "api_request", side_effect=RuntimeError("offline")
                ),
                patch.object(gha_main, "run_collector") as mock_collect,
                patch.object(gha_main, "run_enricher") as mock_enrich,
                patch.object(gha_main, "ScraperClient"),
            ):
                self.assertEqual(gha_main.main(["--mode", "enrich"]), 0)
                mock_collect.assert_not_called()
                mock_enrich.assert_called_once()


class GhaTriggerTests(unittest.TestCase):
    def test_trigger_config_and_dispatch_outcomes(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(gha_trigger.get_gha_dispatch_config())
            self.assertFalse(gha_trigger.trigger_gha_collector())
            self.assertFalse(gha_trigger.trigger_gha_enricher())

        env = {
            "GITHUB_TOKEN": "ghp_test",
            "GITHUB_REPO": "owner/repo",
            "GITHUB_BRANCH": "main",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch(
                "urllib.request.urlopen",
                return_value=_fake_http_response({}, status=204),
            ) as mock_open,
        ):
            self.assertTrue(gha_trigger.trigger_gha_collector(max_enqueue=500))
            body = json.loads(mock_open.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(body["inputs"]["max_enqueue"], "100")

            self.assertTrue(
                gha_trigger.trigger_gha_enricher(max_enrich=0, max_tracked=99)
            )
            body2 = json.loads(mock_open.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(body2["inputs"], {"max_enrich": "1", "max_tracked": "10"})

        err = urllib.error.HTTPError(
            "https://api.github.com", 422, "Unprocessable", {}, io.BytesIO(b"")
        )
        with (
            patch.dict(os.environ, env, clear=True),
            patch("urllib.request.urlopen", side_effect=err),
        ):
            self.assertFalse(gha_trigger.trigger_gha_collector())

        with (
            patch.dict(os.environ, env, clear=True),
            patch("urllib.request.urlopen", side_effect=OSError("timeout")),
        ):
            self.assertFalse(gha_trigger.trigger_gha_enricher())


if __name__ == "__main__":
    unittest.main()
