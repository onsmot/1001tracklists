"""Comprehensive tests for pipeline.intake and pipeline.runner."""

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.core import (
    MediaSource,
    TrackItem,
    TracklistDetails,
    TracklistSummary,
)
from backend.modules.catalog import RateLimitError
from backend.modules.pipeline import JobRunner
from backend.modules.pipeline import runner as runner_mod
from backend.storage import LocalStore


def _details(tid: str = "tl1", with_media: bool = True) -> TracklistDetails:
    return TracklistDetails(
        id=tid,
        url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title=f"DJ - Set {tid}",
        performer="DJ",
        set_title=f"Set {tid}",
        date="2026-12-20",
        genres="House",
        tracks=[
            TrackItem(position="1", cue_seconds=0, cue_formatted="00:00", title="A - B")
        ],
        media_sources=(
            [
                MediaSource(
                    platform="soundcloud",
                    url=f"https://soundcloud.com/dj/{tid}",
                    label="SC",
                    downloadable=True,
                )
            ]
            if with_media
            else []
        ),
    )


class IntakeFullTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(data_dir=self._tmp.name)
        self.scraper = MagicMock()
        self.scraper.proxy_url = ""
        self.scraper.rate_limit_remaining_seconds.return_value = 0
        self.scraper.route_label.return_value = "direct"
        self.runner = JobRunner(store=self.store, scraper=self.scraper)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_job_crud_and_apply_enrich_result_branches(self) -> None:
        self.assertIsNone(self.runner.get_job("missing"))
        self.assertIsNone(self.runner._update_job("missing", title="x"))
        self.assertIsNone(self.runner.retry_job("missing"))
        self.assertIsNone(self.runner.apply_enrich_result("missing"))

        job = self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/ab1/set.html",
            initial_status="discovered",
            max_retries=1,
        )
        self.assertEqual(self.runner.get_job(job.id).id, job.id)
        self.assertEqual(len(self.runner.all_jobs()), 1)

        # Dedup returns existing active job
        dup = self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/ab1/set.html"
        )
        self.assertEqual(dup.id, job.id)

        # Retryable error increments retry_count
        after_retry_err = self.runner.apply_enrich_result(
            job.id, error="temp fail", source="local"
        )
        self.assertEqual(after_retry_err.retry_count, 1)

        # Second error exhausts max_retries=1 -> permanent fail
        failed = self.runner.apply_enrich_result(
            job.id, error="fatal parse", source="local"
        )
        self.assertEqual(failed.status, "failed")

        # retry_job resets state; remove_job deletes
        requeued = self.runner.retry_job(job.id)
        self.assertEqual(requeued.status, "queued")
        self.runner.remove_job(job.id)
        self.assertIsNone(self.runner.get_job(job.id))

        # initial_status='ready'
        j_ready = self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/cd2/set.html",
            initial_status="ready",
        )
        self.assertEqual(j_ready.status, "ready")

    def test_ingest_feed_items_uses_cached_details_and_enrich_next_paths(self) -> None:
        cached = _details("cached1")
        self.store.save_tracklist_details(cached)
        items = [
            TracklistSummary(
                id="",
                url="https://www.1001tracklists.com/tracklist/bad/x.html",
                title="Skip",
            ),
            TracklistSummary(id="cached1", url=cached.url, title="Cached"),
            TracklistSummary(id="cached1", url=cached.url, title="Dup"),
            TracklistSummary(
                id="fresh1",
                url="https://www.1001tracklists.com/tracklist/fresh1/x.html",
                title="Fresh",
            ),
        ]
        res = self.runner.ingest_feed_items(items, source="vps", max_enqueue=5)
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["enqueued"], 2)

        # Cooldown blocks local enrich
        self.scraper.rate_limit_remaining_seconds.return_value = 60
        self.assertFalse(self.runner.enrich_next_discovered_job())
        self.scraper.rate_limit_remaining_seconds.return_value = 0

        # Enrich fresh1 -> RateLimitError -> returns False
        self.scraper.fetch_tracklist_details.side_effect = RateLimitError("blocked")
        self.assertFalse(self.runner.enrich_next_discovered_job())

        # Reset next_retry_at so job is immediately leasable again
        fresh_job = next(
            j for j in self.runner.all_jobs() if j.tracklist_id == "fresh1"
        )
        self.runner._update_job(fresh_job.id, next_retry_at=None)

        # Enrich fresh1 -> generic Exception -> records error, returns True
        self.scraper.fetch_tracklist_details.side_effect = RuntimeError("parse boom")
        self.assertTrue(self.runner.enrich_next_discovered_job())

        # Simulate cache entry appearing between lease and read (race guard)
        self.store.save_tracklist_details(_details("fresh1"))
        with patch.object(
            self.store, "lease_jobs_for_enrich", return_value=[fresh_job]
        ):
            self.assertTrue(self.runner.enrich_next_discovered_job())
        self.assertEqual(self.runner.get_job(fresh_job.id).status, "ready")

        # Empty queue returns False
        self.assertFalse(self.runner.enrich_next_discovered_job())

        # Enrich via live scraper success
        j_live = self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/live1/x.html",
            initial_status="discovered",
        )
        self.scraper.fetch_tracklist_details.side_effect = None
        self.scraper.fetch_tracklist_details.return_value = _details("live1")
        self.assertTrue(self.runner.enrich_next_discovered_job())
        self.assertEqual(self.runner.get_job(j_live.id).status, "ready")

    def test_auto_poll_and_dispatch_collector_modes(self) -> None:
        # Missing telegram creds -> empty result
        with patch.object(
            self.store, "get_telegram_credentials", return_value=("", "")
        ):
            self.assertEqual(self.runner.run_auto_poll_once()["scanned"], 0)

        # Multi-genre partial failure and all-failure
        s = self.store.get_settings()
        s.auto_publish_genres = ["house", "techno"]
        self.store.save_settings(s)
        item = TracklistSummary(
            id="h1",
            url="https://www.1001tracklists.com/tracklist/h1/x.html",
            title="H1",
        )
        with patch.object(
            self.store, "get_telegram_credentials", return_value=("tok", "@c")
        ):
            self.scraper.fetch_latest_tracklists.side_effect = [
                [item],
                RuntimeError("techno fail"),
            ]
            res = self.runner.run_auto_poll_once(max_enqueue=5)
            self.assertEqual(res["scanned"], 1)

            self.scraper.fetch_latest_tracklists.side_effect = [
                RuntimeError("h fail"),
                RuntimeError("t fail"),
            ]
            with self.assertRaisesRegex(RuntimeError, "t fail"):
                self.runner.run_auto_poll_once(max_enqueue=5)

        # dispatch_collector_poll branches: gha success, external skipped, no config skipped, hybrid fallback to local
        with (
            patch(
                "backend.modules.pipeline.get_gha_dispatch_config",
                return_value={"token": "t"},
            ),
            patch("backend.modules.pipeline.trigger_gha_collector", return_value=True),
        ):
            self.assertEqual(
                self.runner.dispatch_collector_poll(effective_mode="external")["mode"],
                "gha",
            )

        with (
            patch(
                "backend.modules.pipeline.get_gha_dispatch_config",
                return_value={"token": "t"},
            ),
            patch("backend.modules.pipeline.trigger_gha_collector", return_value=False),
        ):
            self.assertEqual(
                self.runner.dispatch_collector_poll(effective_mode="external")["mode"],
                "skipped_external",
            )

        with patch(
            "backend.modules.pipeline.get_gha_dispatch_config", return_value=None
        ):
            self.assertEqual(
                self.runner.dispatch_collector_poll(effective_mode="external")["mode"],
                "skipped_external",
            )

        with (
            patch(
                "backend.modules.pipeline.get_gha_dispatch_config", return_value=None
            ),
            patch.object(
                self.runner,
                "run_auto_poll_once",
                return_value={"scanned": 3, "enqueued": 1, "feed_items": []},
            ),
        ):
            res = self.runner.dispatch_collector_poll(effective_mode="hybrid")
        self.assertEqual(
            (res["mode"], res["scanned"], res["enqueued"]), ("local", 3, 1)
        )


class RunnerFullTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(data_dir=self._tmp.name)
        self.scraper = MagicMock()
        self.scraper.proxy_url = ""
        self.scraper.rate_limit_remaining_seconds.return_value = 0
        self.scraper.route_label.return_value = "direct"
        self.runner = JobRunner(store=self.store, scraper=self.scraper)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_download_with_expanded_search_paths(self) -> None:
        det = _details("dl1", with_media=True)
        extra = [
            MediaSource(
                platform="hearthis",
                url="https://hearthis.at/dj/mix/",
                label="HT",
                downloadable=True,
            )
        ]
        fake_prep = SimpleNamespace(
            audio_paths=[],
            total_size_bytes=0,
            bitrate_kbps=192,
            duration_seconds=100,
            source_platform="hearthis",
            cover_hq_path=None,
            thumb_path=None,
        )

        # Primary fails -> expanded search succeeds
        with (
            patch.object(
                runner_mod,
                "download_and_prepare_audio",
                side_effect=[RuntimeError("primary fail"), fake_prep],
            ),
            patch.object(
                runner_mod, "search_external_media_sources", return_value=extra
            ),
        ):
            res = self.runner._download_with_expanded_search(
                job_id="j1",
                details=det,
                media_sources=det.media_sources,
                audio_format="mp3",
                artwork_url="",
                use_mtproto=False,
                custom_audio_url=None,
            )
        self.assertIs(res, fake_prep)

        # Primary fails and no extra sources -> re-raises first_err
        with (
            patch.object(
                runner_mod,
                "download_and_prepare_audio",
                side_effect=RuntimeError("primary fail"),
            ),
            patch.object(runner_mod, "search_external_media_sources", return_value=[]),
        ):
            with self.assertRaisesRegex(RuntimeError, "primary fail"):
                self.runner._download_with_expanded_search(
                    job_id="j1",
                    details=det,
                    media_sources=det.media_sources,
                    audio_format="mp3",
                    artwork_url="",
                    use_mtproto=False,
                    custom_audio_url=None,
                )

        # No downloadable sources and no extra sources -> raises not found
        with patch.object(runner_mod, "search_external_media_sources", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "Аудиопоток не найден"):
                self.runner._download_with_expanded_search(
                    job_id="j1",
                    details=_details("dl2", with_media=False),
                    media_sources=[],
                    audio_format="mp3",
                    artwork_url="",
                    use_mtproto=False,
                    custom_audio_url=None,
                )

    def test_resolve_custom_audio_ratelimit_manual_cues_and_publish_without_audio(
        self,
    ) -> None:
        job = self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/ca1/set.html",
            title="DJ - Custom",
            custom_audio_url="https://soundcloud.com/dj/custom",
            artwork_url="https://example.com/art.jpg",
            send_to_telegram=True,
        )
        self.store.save_cue_points(
            "ca1",
            [
                TrackItem(
                    position="1", cue_seconds=0, cue_formatted="00:00", title="Manual"
                )
            ],
            cue_status="manual",
        )
        # RateLimitError with custom_audio_url builds fallback details
        self.scraper.fetch_tracklist_details.side_effect = RateLimitError("limited")
        with (
            patch.object(
                self.store, "get_telegram_credentials", return_value=("tok", "@ch")
            ),
            patch.object(
                self.runner,
                "_download_with_expanded_search",
                side_effect=RuntimeError("no audio"),
            ),
            patch.object(
                runner_mod, "prepare_artwork_files", return_value=(None, None)
            ),
            patch.object(
                runner_mod,
                "publish_to_telegram",
                return_value={
                    "messageId": 50,
                    "messageUrl": "https://t.me/ch/50",
                    "channelId": "-1001",
                    "tracklistTarget": None,
                },
            ),
        ):
            self.assertTrue(self.runner.run_next_job())
        done = self.runner.get_job(job.id)
        self.assertEqual(done.status, "completed")
        self.assertIn("доотслеживание", done.progress_text)
        self.assertTrue(
            any(r.tracklist_id == "ca1" for r in self.store.get_tracked_releases())
        )

        # Missing telegram creds raises in _publish_and_record
        with patch.object(
            self.store, "get_telegram_credentials", return_value=("", "")
        ):
            with self.assertRaisesRegex(RuntimeError, "Telegram Bot Token"):
                self.runner._publish_and_record(
                    job=job,
                    details=_details("ca1"),
                    media={
                        "audio_paths": [],
                        "total_size_bytes": 0,
                        "bitrate_kbps": 192,
                        "duration_seconds": 100,
                        "source_platform": "direct",
                        "cover_hq_path": None,
                        "thumb_path": None,
                    },
                    eff_art="",
                    cue_status="none",
                    settings=self.store.get_settings(),
                    mt_creds=None,
                )

    def test_run_next_job_skips_during_global_cooldown(self) -> None:
        self.runner.enqueue_publish_job(
            tracklist_url="https://www.1001tracklists.com/tracklist/cd1/set.html",
            initial_status="queued",
        )
        self.scraper.rate_limit_remaining_seconds.return_value = 300
        self.assertFalse(self.runner.run_next_job())


if __name__ == "__main__":
    unittest.main()
