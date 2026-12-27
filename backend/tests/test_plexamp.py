"""Unit tests for Plexamp / TG Drive publisher and SetCast Plexamp pipeline integration."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.core import MediaSource, TrackItem, TrackedRelease, TracklistDetails
from backend.modules.delivery import (
    PlexampConfig,
    build_lrc_content,
    build_set_album_dir,
    build_tracklist_txt_content,
    extract_primary_artist,
    publish_to_plexamp,
    sanitize_fs_component,
    write_set_lrc_to_plexamp,
)
from backend.modules.pipeline import JobRunner
from backend.storage import LocalStore


def _sample_details(*, with_cues: bool = True) -> TracklistDetails:
    tracks = [
        TrackItem(
            position="02",
            cue_seconds=125 if with_cues else None,
            cue_formatted="02:05" if with_cues else "",
            title="Second Track",
        ),
        TrackItem(
            position="01",
            cue_seconds=0 if with_cues else None,
            cue_formatted="00:00" if with_cues else "",
            title="Intro Track",
        ),
        TrackItem(
            position="03",
            cue_seconds=3905 if with_cues else None,
            cue_formatted="65:05" if with_cues else "",
            title="Late Track",
        ),
    ]
    return TracklistDetails(
        id="tl99",
        url="https://www.1001tracklists.com/tracklist/tl99/set.html",
        title="DJ Alpha b2b DJ Beta - Live at Club/X",
        performer="DJ Alpha b2b DJ Beta",
        set_title="Live at Club/X",
        date="2026-12-25",
        genres="House, Techno",
        tracks=tracks,
        media_sources=[
            MediaSource(
                platform="soundcloud",
                url="https://soundcloud.com/dj/live",
                label="SC",
                downloadable=True,
            )
        ],
    )


class PlexampPublisherTests(unittest.TestCase):
    def test_sanitize_primary_artist_and_lrc_formatting(self) -> None:
        self.assertEqual(sanitize_fs_component('../../etc/passwd:?"'), "etc passwd")
        self.assertEqual(sanitize_fs_component("..."), "Unknown")
        self.assertEqual(extract_primary_artist("DJ Alpha b2b DJ Beta"), "DJ Alpha")
        self.assertEqual(extract_primary_artist("Dennett & Phrva"), "Dennett")
        self.assertEqual(extract_primary_artist(""), "Various Artists")

        lrc = build_lrc_content(_sample_details(with_cues=True).tracks)
        lines = lrc.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "[00:00.00] 01. Intro Track",
                "[02:05.00] 02. Second Track",
                "[65:05.00] 03. Late Track",
            ],
        )
        self.assertEqual(build_lrc_content(_sample_details(with_cues=False).tracks), "")
        self.assertEqual(
            build_tracklist_txt_content(_sample_details(with_cues=False).tracks).strip().splitlines(),
            [
                "01. Intro Track",
                "02. Second Track",
                "03. Late Track",
            ],
        )
        self.assertEqual(
            build_tracklist_txt_content(_sample_details(with_cues=True).tracks).strip().splitlines(),
            [
                "00:00 01. Intro Track",
                "02:05 02. Second Track",
                "01:05:05 03. Late Track",
            ],
        )

    def test_publish_to_plexamp_writes_audio_cover_lrc_and_refreshes_plex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "music"
            src_audio = Path(tmp) / "prepared.m4a"
            src_audio.write_bytes(b"fake-audio-data")
            src_cover = Path(tmp) / "cover.jpg"
            src_cover.write_bytes(b"fake-jpeg-data")

            cfg = PlexampConfig(
                music_path=root,
                plex_url="http://127.0.0.1:32400",
                plex_token="secret-plex-tok",
                sets_section_id="2",
            )
            details = _sample_details(with_cues=True)

            mock_resp = MagicMock(status=200)
            mock_cm = MagicMock()
            mock_cm.__enter__.return_value = mock_resp

            with patch(
                "backend.modules.delivery.plexamp.urllib.request.urlopen",
                return_value=mock_cm,
            ) as mock_open:
                res = publish_to_plexamp(
                    details=details,
                    audio_paths=[str(src_audio)],
                    cover_hq_path=str(src_cover),
                    config=cfg,
                )

            self.assertTrue(res["plexRefreshed"])
            album_dir = build_set_album_dir(cfg, details)
            self.assertEqual(album_dir, (root / "sets" / "DJ Alpha" / "2026-12-25 - Live at Club X").resolve())
            self.assertTrue((album_dir / "Live at Club X.m4a").exists())
            self.assertTrue((album_dir / "Live at Club X.lrc").exists())
            self.assertTrue((album_dir / "tracklist.txt").exists())
            self.assertTrue((album_dir / "cover.jpg").exists())
            self.assertEqual(res["tracklistPath"], str(album_dir / "tracklist.txt"))

            mock_open.assert_called_once()
            req = mock_open.call_args.args[0]
            self.assertIn("http://127.0.0.1:32400/library/sections/2/refresh?", req.full_url)
            self.assertIn("X-Plex-Token=secret-plex-tok", req.full_url)
            self.assertIn("path=%2Fmusic%2Fsets%2FDJ+Alpha%2F2026-12-25+-+Live+at+Club+X", req.full_url)

    def test_runner_publishes_to_plexamp_without_telegram_channel_and_updates_lrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            data_dir = Path(tmp) / "data"
            temp_audio = Path(tmp) / "set.m4a"
            temp_audio.write_bytes(b"audio-bytes")
            temp_cover = Path(tmp) / "art.jpg"
            temp_cover.write_bytes(b"cover-bytes")

            store = LocalStore(data_dir=data_dir)
            scraper = MagicMock()
            scraper.proxy_url = ""
            scraper.rate_limit_remaining_seconds.return_value = 0
            scraper.route_label.return_value = "direct"
            runner = JobRunner(store=store, scraper=scraper)

            env_patch = {
                "TGDRIVE_MODE": "rclone_mount",
                "TGDRIVE_MUSIC_PATH": str(music_dir),
                "PLEX_URL": "http://127.0.0.1:32400",
                "PLEX_TOKEN": "tok",
                "PLEX_SETS_SECTION_ID": "2",
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_CHANNEL_ID": "",
            }
            details_no_tc = _sample_details(with_cues=False)
            details_with_tc = _sample_details(with_cues=True)
            fake_prep = SimpleNamespace(
                audio_paths=[str(temp_audio)],
                total_size_bytes=len(b"audio-bytes"),
                bitrate_kbps=320,
                duration_seconds=3600,
                source_platform="soundcloud",
                cover_hq_path=str(temp_cover),
                thumb_path=None,
            )

            try:
                with patch.dict(os.environ, env_patch, clear=False):
                    job = runner.enqueue_publish_job(
                        tracklist_url=details_no_tc.url,
                        title=details_no_tc.title,
                        send_to_telegram=True,
                    )
                    store.save_tracklist_details(details_no_tc)
                    with (
                        patch.object(runner, "_download_with_expanded_search", return_value=fake_prep),
                        patch("backend.modules.delivery.plexamp.refresh_plex_library", return_value=True),
                    ):
                        self.assertTrue(runner.run_next_job())

                    done = runner.get_job(job.id)
                    assert done is not None
                    self.assertEqual(done.status, "completed")
                    self.assertEqual(done.progress_text, "Опубликовано в Plexamp / TG Drive")

                    rec = store.get_history_record("tl99")
                    assert rec is not None
                    self.assertEqual(rec.publish_mode, "plexamp")
                    self.assertIsNone(rec.telegram_message_id)
                    txt_file = (
                        music_dir
                        / "sets"
                        / "DJ Alpha"
                        / "2026-12-25 - Live at Club X"
                        / "tracklist.txt"
                    )
                    self.assertTrue(txt_file.exists())
                    self.assertIn("01. Intro Track", txt_file.read_text(encoding="utf-8"))
                    self.assertNotIn("02:05", txt_file.read_text(encoding="utf-8"))

                    # Late timecodes arrive -> tracked release generates .lrc and resolves
                    tracked = store.get_tracked_releases()
                    self.assertEqual(len(tracked), 1)
                    with patch("backend.modules.delivery.plexamp.refresh_plex_library", return_value=True):
                        outcome = runner.process_tracked_release(
                            tracked[0],
                            details_override=details_with_tc,
                            allow_remote_scrape=False,
                        )
                    self.assertEqual(outcome, "resolved")
                    self.assertEqual(store.get_tracked_releases(), [])
                    lrc_file = (
                        music_dir
                        / "sets"
                        / "DJ Alpha"
                        / "2026-12-25 - Live at Club X"
                        / "Live at Club X.lrc"
                    )
                    self.assertTrue(lrc_file.exists())
                    self.assertIn("[65:05.00] 03. Late Track", lrc_file.read_text(encoding="utf-8"))
                    self.assertIn("01:05:05 03. Late Track", txt_file.read_text(encoding="utf-8"))

                    # Direct helper update check
                    self.assertIsNotNone(
                        write_set_lrc_to_plexamp(
                            details=details_with_tc, tracks=details_with_tc.tracks
                        )
                    )
            finally:
                store.close()

    def test_runner_dual_publishes_to_plexamp_and_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp) / "music"
            data_dir = Path(tmp) / "data"
            temp_audio = Path(tmp) / "set.m4a"
            temp_audio.write_bytes(b"audio-bytes")
            temp_cover = Path(tmp) / "art.jpg"
            temp_cover.write_bytes(b"cover-bytes")

            store = LocalStore(data_dir=data_dir)
            scraper = MagicMock()
            scraper.proxy_url = ""
            scraper.rate_limit_remaining_seconds.return_value = 0
            scraper.route_label.return_value = "direct"
            runner = JobRunner(store=store, scraper=scraper)

            env_patch = {
                "TGDRIVE_MODE": "rclone_mount",
                "TGDRIVE_MUSIC_PATH": str(music_dir),
                "PLEX_URL": "http://127.0.0.1:32400",
                "PLEX_TOKEN": "tok",
                "PLEX_SETS_SECTION_ID": "2",
                "TELEGRAM_BOT_TOKEN": "123:bot-token",
                "TELEGRAM_CHANNEL_ID": "-1001234567890",
            }
            details = _sample_details(with_cues=True)
            fake_prep = SimpleNamespace(
                audio_paths=[str(temp_audio)],
                total_size_bytes=len(b"audio-bytes"),
                bitrate_kbps=320,
                duration_seconds=3600,
                source_platform="soundcloud",
                cover_hq_path=str(temp_cover),
                thumb_path=None,
            )
            fake_tg_res = {
                "channelId": "-1001234567890",
                "messageId": 77,
                "messageUrl": "https://t.me/c/1234567890/77",
                "photoMessageId": 76,
                "audioMessageId": 77,
                "tracklistTarget": None,
            }

            try:
                with patch.dict(os.environ, env_patch, clear=False):
                    job = runner.enqueue_publish_job(
                        tracklist_url=details.url,
                        title=details.title,
                        send_to_telegram=True,
                    )
                    store.save_tracklist_details(details)
                    with (
                        patch.object(runner, "_download_with_expanded_search", return_value=fake_prep),
                        patch("backend.modules.delivery.plexamp.refresh_plex_library", return_value=True),
                        patch("backend.modules.pipeline.runner.publish_to_telegram", return_value=fake_tg_res) as mock_tg,
                    ):
                        self.assertTrue(runner.run_next_job())

                    mock_tg.assert_called_once()
                    done = runner.get_job(job.id)
                    assert done is not None
                    self.assertEqual(done.status, "completed")
                    self.assertEqual(done.progress_text, "Опубликовано в Telegram и Plexamp")
                    self.assertEqual(done.telegram_message_id, 77)
                    self.assertTrue(
                        (
                            music_dir
                            / "sets"
                            / "DJ Alpha"
                            / "2026-12-25 - Live at Club X"
                            / "Live at Club X.m4a"
                        ).exists()
                    )
                    rec = store.get_history_record("tl99")
                    assert rec is not None
                    self.assertEqual(rec.telegram_message_id, 77)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
