"""Unit tests for :mod:`backend.storage` and polymorphic :class:`BaseRepository`."""

from __future__ import annotations

import tempfile
import unittest

from backend.core import (
    AppSettings,
    MediaSource,
    PublishedRecord,
    PublishJob,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
    TracklistSummary,
    hash_password,
    verify_password,
)
from backend.storage import BaseRepository, LocalStore


class StoreRepositoryTests(unittest.TestCase):
    """Tests covering SQLite WAL setup, shared BaseRepository helpers, and all 4 repos."""

    def test_base_repository_inheritance_and_shared_helpers(self) -> None:
        """All concrete repositories inherit from BaseRepository and share DB context."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                for repo in (
                    store.settings_repo,
                    store.jobs_repo,
                    store.history_repo,
                    store.cache_repo,
                ):
                    self.assertIsInstance(repo, BaseRepository)
                store.settings_repo.set_setting_json("custom_key", {"hello": "world"})
                self.assertEqual(
                    store.settings_repo.get_setting_json("custom_key"),
                    {"hello": "world"},
                )
                store.settings_repo.delete_setting("custom_key")
                self.assertIsNone(store.settings_repo.get_setting_json("custom_key"))
            finally:
                store.close()

    def test_settings_passwords_forwards_cues_and_tracklist_cache(self) -> None:
        """Settings, password hash, forwards, cue points, feed cache, and tracklist cache round-trip cleanly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                store.save_settings(
                    AppSettings(audio_format="m4a", auto_poll_interval_minutes=15)
                )
                self.assertEqual(store.get_settings().audio_format, "m4a")

                store.set_admin_password_hash(hash_password("super-secret-pass"))
                self.assertTrue(
                    verify_password(
                        "super-secret-pass", store.get_admin_password_hash()
                    )
                )
                self.assertFalse(
                    verify_password("wrong-pass", store.get_admin_password_hash())
                )

                store.save_telegram_forward("-100123456", 55, -100999888, 777)
                self.assertEqual(
                    store.get_telegram_forward("123456", 55), (-100999888, 777)
                )

                saved_cue = store.save_cue_points(
                    tracklist_id="tl_cue_1",
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=125,
                            cue_formatted="02:05",
                            title="ID - Track",
                        )
                    ],
                    cue_status="manual",
                    source="telegram_webapp",
                    updated_by="@dj_admin",
                )
                self.assertEqual(saved_cue["cueStatus"], "manual")
                self.assertEqual(
                    store.get_cue_points("tl_cue_1")["tracks"][0]["cueFormatted"],
                    "02:05",
                )

                details = TracklistDetails(
                    id="tl_cached_1",
                    url="https://www.1001tracklists.com/tracklist/tl_cached_1/show.html",
                    title="DJ - Show",
                    performer="DJ",
                    set_title="Show",
                    media_sources=[
                        MediaSource(
                            platform="mixcloud",
                            url="https://www.mixcloud.com/dj/show/",
                            label="Mixcloud",
                            downloadable=True,
                        )
                    ],
                )
                store.save_tracklist_details(details)
                restored = store.get_cached_tracklist_details("tl_cached_1")
                self.assertIsNotNone(restored)
                self.assertEqual(
                    restored.media_sources[0].url, "https://www.mixcloud.com/dj/show/"
                )

                store.save_feed_cache(
                    [
                        TracklistSummary(
                            id="f1",
                            url="https://www.1001tracklists.com/tracklist/f1/s.html",
                            title="Mix",
                        )
                    ]
                )
                self.assertEqual(store.get_feed_cache()["items"][0]["id"], "f1")
            finally:
                store.close()

    def test_requeue_interrupted_jobs(self) -> None:
        """Interrupted in-progress jobs return to queued status on worker restart."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = LocalStore(data_dir=tmpdir)
            try:
                store.save_job(
                    PublishJob(
                        id="job_mid",
                        tracklist_id="tl_mid",
                        tracklist_url="https://www.1001tracklists.com/tracklist/tl_mid/s.html",
                        title="Interrupted",
                        status="downloading",
                        queue_order=1,
                        created_at="2026-01-01T00:00:00.000Z",
                        updated_at="2026-01-01T00:01:00.000Z",
                    )
                )
                store.save_job(
                    PublishJob(
                        id="job_scrape",
                        tracklist_id="tl_scrape",
                        tracklist_url="https://www.1001tracklists.com/tracklist/tl_scrape/s.html",
                        title="Interrupted Scrape",
                        status="scraping",
                        queue_order=2,
                        lease_until="2099-01-01T00:00:00.000Z",
                        created_at="2026-01-01T00:00:00.000Z",
                        updated_at="2026-01-01T00:01:00.000Z",
                    )
                )
                self.assertEqual(store.requeue_interrupted_jobs(), 2)
                self.assertEqual(store.get_job("job_mid").status, "ready")
                self.assertEqual(store.get_job("job_scrape").status, "discovered")
                self.assertIsNone(store.get_job("job_scrape").lease_until)
                self.assertEqual(store.queue_stats()["pending"], 2)
            finally:
                store.close()


class ModelsTests(unittest.TestCase):
    """Verify dataclass JSON round-trips for jobs and published records."""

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
                TrackItem(
                    position="01",
                    cue_seconds=255,
                    cue_formatted="04:15",
                    title="ID - Track",
                )
            ],
        )
        restored = PublishedRecord.from_dict(rec.to_dict())
        self.assertEqual(restored.tracklist_id, "xyz999")
        self.assertEqual(restored.cue_status, "complete")
        self.assertEqual(restored.telegram_tracklist_target.message_ids, [101, 102])
        self.assertEqual(restored.tracks[0].cue_formatted, "04:15")


if __name__ == "__main__":
    unittest.main()
