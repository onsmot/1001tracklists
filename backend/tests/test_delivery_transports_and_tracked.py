"""Unit tests for delivery.bot_api, delivery.mtproto_client, and pipeline.tracked."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from backend.core import (
    MediaSource,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
)
from backend.modules.delivery import bot_api, mtproto_client
from backend.modules.pipeline import JobRunner
from backend.modules.pipeline import tracked as tracked_mod
from backend.storage import LocalStore


class BotApiTests(unittest.TestCase):
    def test_telegram_request_urllib_retry_and_errors(self) -> None:
        resp = MagicMock()
        resp.read.return_value = json.dumps({"ok": True, "result": {"id": 1}}).encode(
            "utf-8"
        )
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False

        with (
            patch.object(bot_api, "httpx", None),
            patch(
                "urllib.request.urlopen", side_effect=[ConnectionError("reset"), resp]
            ),
            patch("time.sleep") as mock_sleep,
        ):
            self.assertEqual(bot_api.telegram_request("tok", "getMe", {}), {"id": 1})
            mock_sleep.assert_called_once()

        http_err = urllib.error.HTTPError(
            "https://api.telegram.org",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"ok": false, "description": "bad chat"}'),
        )
        with (
            patch.object(bot_api, "httpx", None),
            patch("urllib.request.urlopen", side_effect=http_err),
        ):
            with self.assertRaisesRegex(RuntimeError, "bad chat"):
                bot_api.telegram_request("tok", "sendMessage", {})

        http_err_raw = urllib.error.HTTPError(
            "https://api.telegram.org",
            502,
            "Bad Gateway",
            {},
            io.BytesIO(b"<html>502</html>"),
        )
        with (
            patch.object(bot_api, "httpx", None),
            patch("urllib.request.urlopen", side_effect=http_err_raw),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
                bot_api.telegram_request("tok", "sendMessage", {})

    def test_telegram_request_and_multipart_with_httpx(self) -> None:
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {"ok": True, "result": {"message_id": 55}}
        fake_client = MagicMock()
        fake_client.post.return_value = fake_resp
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False

        fake_httpx = MagicMock()
        fake_httpx.Client.return_value = fake_client
        fake_httpx.TransportError = OSError

        with patch.object(bot_api, "httpx", fake_httpx):
            self.assertEqual(
                bot_api.telegram_request("tok", "sendMessage", {"text": "hi"}),
                {"message_id": 55},
            )

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.mp3"
            p.write_bytes(b"mp3")
            with patch.object(bot_api, "httpx", None):
                with self.assertRaisesRegex(RuntimeError, "httpx"):
                    bot_api.telegram_multipart_upload(
                        "tok",
                        "sendAudio",
                        {},
                        {"audio": ("a.mp3", str(p), "audio/mpeg")},
                    )

            with patch.object(bot_api, "httpx", fake_httpx):
                res = bot_api.telegram_multipart_upload(
                    "tok",
                    "sendAudio",
                    {"chat_id": "@c"},
                    {"audio": ("a.mp3", str(p), "audio/mpeg")},
                )
                self.assertEqual(res, {"message_id": 55})

            fake_resp.json.return_value = {"ok": False, "description": "too big"}
            with patch.object(bot_api, "httpx", fake_httpx):
                with self.assertRaisesRegex(RuntimeError, "too big"):
                    bot_api.telegram_multipart_upload(
                        "tok",
                        "sendAudio",
                        {},
                        {"audio": ("a.mp3", str(p), "audio/mpeg")},
                    )

    def test_delete_notify_and_fetch_channel_info(self) -> None:
        with patch.object(
            bot_api, "telegram_request", side_effect=[True, RuntimeError("gone")]
        ):
            self.assertEqual(
                bot_api.delete_telegram_messages("tok", "@c", [0, 1, 2]), 1
            )

        with patch.object(bot_api, "telegram_request") as mock_req:
            bot_api.notify_telegram_chat("", "@c", "hi")
            mock_req.assert_not_called()
            bot_api.notify_telegram_chat("tok", "@c", "<b>hi</b>")
            mock_req.assert_called_once()

        with patch.object(
            bot_api, "telegram_request", side_effect=RuntimeError("boom")
        ):
            bot_api.notify_telegram_chat("tok", "@c", "hi")  # swallowed

        with patch.object(
            bot_api,
            "telegram_request",
            return_value={"id": -1001, "linked_chat_id": -1002},
        ):
            self.assertEqual(
                bot_api.fetch_channel_chat_info("tok", "@c"), ("-1001", "-1002")
            )
        with patch.object(bot_api, "telegram_request", side_effect=RuntimeError("err")):
            self.assertEqual(bot_api.fetch_channel_chat_info("tok", "@c"), ("@c", None))


class MtprotoClientTests(unittest.TestCase):
    def test_build_session_and_send_audio(self) -> None:
        with patch.object(mtproto_client, "StringSession", None):
            self.assertIsNone(mtproto_client._build_session("abc"))

        class FakeSession:
            def __init__(self, s: str = "") -> None:
                if s == "legacy":
                    raise ValueError("bad session")
                self.s = s or "fresh-session"

            def save(self) -> str:
                return self.s

        fake_client = MagicMock()
        fake_client.session = FakeSession("")
        fake_client.start = AsyncMock()
        fake_client.send_file = AsyncMock(return_value=SimpleNamespace(id=777))
        fake_client.disconnect = AsyncMock()

        def _fake_ctor(sess, api_id, api_hash, receive_updates=False):
            return fake_client

        with tempfile.TemporaryDirectory() as tmp:
            thumb = Path(tmp) / "t.jpg"
            thumb.write_bytes(b"jpg")
            updated_sessions: list[str] = []
            progress_calls: list[tuple[int, int]] = []

            with (
                patch.object(mtproto_client, "StringSession", FakeSession),
                patch.object(mtproto_client, "DocumentAttributeAudio", lambda **kw: kw),
                patch.object(mtproto_client, "TelegramClient", _fake_ctor),
            ):
                self.assertIsInstance(
                    mtproto_client._build_session("legacy"), FakeSession
                )
                msg_id = mtproto_client.send_audio_via_mtproto(
                    api_id=123,
                    api_hash="hash",
                    bot_token="tok",
                    session_string="old",
                    channel_id="-100123",
                    audio_path=str(thumb),
                    thumb_path=str(thumb),
                    title="Mix",
                    performer="DJ",
                    duration_seconds=3600,
                    caption_html="<b>cap</b>",
                    on_session_updated=updated_sessions.append,
                    on_progress=lambda a, b: progress_calls.append((a, b)),
                )
                self.assertEqual(msg_id, 777)
                self.assertEqual(updated_sessions, ["fresh-session"])
                fake_client.disconnect.assert_awaited_once()

        with patch.object(mtproto_client, "TelegramClient", None):
            with self.assertRaisesRegex(RuntimeError, "telethon"):
                mtproto_client.send_audio_via_mtproto(
                    api_id=1,
                    api_hash="h",
                    bot_token="t",
                    session_string="",
                    channel_id="@c",
                    audio_path="a.mp3",
                )


class TrackedReleasesTests(unittest.TestCase):
    def test_due_filtering_and_process_resolves_audio_and_timecodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                scraper.proxy_url = ""
                scraper.rate_limit_remaining_seconds.return_value = 0
                runner = JobRunner(store=store, scraper=scraper)

                # Stale >7d removed
                old = TrackedRelease(
                    tracklist_id="old1",
                    url="https://www.1001tracklists.com/tracklist/old1/a.html",
                    title="Old",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    created_at="2020-01-01T00:00:00Z",
                    updated_at="2020-01-01T00:00:00Z",
                )
                # Missing history removed
                orphan = TrackedRelease(
                    tracklist_id="orph1",
                    url="https://www.1001tracklists.com/tracklist/orph1/a.html",
                    title="Orphan",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    created_at="2026-12-22T00:00:00Z",
                    updated_at="2026-12-22T00:00:00Z",
                )
                # Valid due release
                rel = TrackedRelease(
                    tracklist_id="tr1",
                    url="https://www.1001tracklists.com/tracklist/tr1/set.html",
                    title="DJ - Tracked",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    created_at="2026-12-22T00:00:00Z",
                    updated_at="2026-12-22T00:00:00Z",
                )
                rec = PublishedRecord(
                    id="r1",
                    tracklist_id="tr1",
                    tracklist_url=rel.url,
                    title="DJ - Tracked",
                    performer="DJ",
                    genres="House",
                    artwork_url="",
                    format="mp3",
                    bitrate_kbps=0,
                    file_size_bytes=0,
                    duration_seconds=0,
                    track_count=0,
                    source_platform="none",
                    published_at="2026-12-22T00:00:00Z",
                    telegram_channel_id="-100123",
                    telegram_photo_message_id=10,
                    telegram_tracklist_target=TelegramTracklistTarget(
                        chat_id="-100999",
                        placement="messages",
                        message_ids=[20],
                    ),
                )
                store.save_history_record(rec)
                store.save_tracked_release(old)
                store.save_tracked_release(orphan)
                store.save_tracked_release(rel)

                due = runner.get_due_tracked_releases(limit=5, min_age_seconds=0)
                self.assertEqual([d.tracklist_id for d in due], ["tr1"])

                details = TracklistDetails(
                    id="tr1",
                    url=rel.url,
                    title="DJ - Tracked",
                    performer="DJ",
                    set_title="Tracked",
                    date="2026-12-22",
                    duration="01:00:00",
                    genres="House",
                    artwork_url="",
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=0,
                            cue_formatted="00:00",
                            title="Intro",
                        ),
                        TrackItem(
                            position="02",
                            cue_seconds=120,
                            cue_formatted="02:00",
                            title="Main",
                        ),
                    ],
                    media_sources=[
                        MediaSource(
                            platform="soundcloud",
                            url="https://soundcloud.com/dj/tracked",
                            label="SoundCloud",
                            downloadable=True,
                        )
                    ],
                )
                fake_audio = Path(tmp) / "tr1.mp3"
                fake_audio.write_bytes(b"mp3")
                fake_prep = SimpleNamespace(
                    audio_paths=[str(fake_audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=3600,
                    bitrate_kbps=192,
                    total_size_bytes=2048,
                    source_platform="soundcloud",
                )
                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("bot-tok", "-100123"),
                    ),
                    patch.object(
                        tracked_mod,
                        "download_and_prepare_audio",
                        return_value=fake_prep,
                    ),
                    patch.object(
                        tracked_mod,
                        "attach_audio_to_published_post",
                        return_value={
                            "channelId": "-100123",
                            "audioMessageId": 33,
                            "tracklistTarget": TelegramTracklistTarget(
                                chat_id="-100123",
                                placement="audio_caption",
                                message_ids=[33],
                            ),
                        },
                    ),
                ):
                    outcome = runner.process_tracked_release(
                        rel, details_override=details
                    )
                    self.assertEqual(outcome, "resolved")
                    self.assertEqual(store.get_tracked_releases(), [])
                    self.assertFalse(fake_audio.exists())
            finally:
                store.close()

    def test_tracked_skip_rate_limit_partial_timecodes_and_loop(self) -> None:
        from backend.modules.catalog import RateLimitError

        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                scraper.proxy_url = ""
                scraper.rate_limit_remaining_seconds.return_value = 0
                runner = JobRunner(store=store, scraper=scraper)

                rel = TrackedRelease(
                    tracklist_id="tr2",
                    url="https://www.1001tracklists.com/tracklist/tr2/set.html",
                    title="DJ - Mix",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    created_at="2026-12-22T00:00:00Z",
                    updated_at="2026-12-22T00:00:00Z",
                )

                # No telegram credentials -> skipped
                with patch.object(
                    store, "get_telegram_credentials", return_value=("", "")
                ):
                    self.assertEqual(runner.process_tracked_release(rel), "skipped")
                    runner.run_tracked_releases_check_once()

                # Orphan without history -> removed & skipped
                store.save_tracked_release(rel)
                with patch.object(
                    store, "get_telegram_credentials", return_value=("tok", "-1001")
                ):
                    self.assertEqual(runner.process_tracked_release(rel), "skipped")
                self.assertEqual(store.get_tracked_releases(), [])

                # Add history record and tracked release
                rec = PublishedRecord(
                    id="r2",
                    tracklist_id="tr2",
                    tracklist_url=rel.url,
                    title="DJ - Mix",
                    performer="DJ",
                    genres="House",
                    artwork_url="",
                    format="mp3",
                    bitrate_kbps=0,
                    file_size_bytes=0,
                    duration_seconds=0,
                    track_count=1,
                    source_platform="none",
                    published_at="2026-12-22T00:00:00Z",
                    publish_mode="photo_then_audio",
                    telegram_channel_id="-1001",
                    telegram_photo_message_id=10,
                )
                store.save_history_record(rec)
                store.save_tracked_release(rel)

                with patch.object(
                    store, "get_telegram_credentials", return_value=("tok", "-1001")
                ):
                    # allow_remote_scrape=False without cache -> skipped
                    self.assertEqual(
                        runner.process_tracked_release(rel, allow_remote_scrape=False),
                        "skipped",
                    )

                    # rate limited without cache -> rate_limited
                    scraper.rate_limit_remaining_seconds.return_value = 120
                    self.assertEqual(
                        runner.process_tracked_release(rel), "rate_limited"
                    )
                    scraper.rate_limit_remaining_seconds.return_value = 0

                    # RateLimitError / generic error from scraper -> rate_limited / skipped
                    scraper.fetch_tracklist_details.side_effect = RateLimitError(
                        "limited"
                    )
                    self.assertEqual(
                        runner.process_tracked_release(rel), "rate_limited"
                    )
                    scraper.fetch_tracklist_details.side_effect = RuntimeError("boom")
                    self.assertEqual(runner.process_tracked_release(rel), "skipped")
                    scraper.fetch_tracklist_details.side_effect = None

                    # Timecodes-only update (photo_then_audio, no audio found) -> updated
                    tc_details = TracklistDetails(
                        id="tr2",
                        url=rel.url,
                        title="DJ - Mix",
                        performer="DJ",
                        set_title="Mix",
                        tracks=[
                            TrackItem(
                                position="1",
                                cue_seconds=0,
                                cue_formatted="00:00",
                                title="A",
                            ),
                            TrackItem(
                                position="2",
                                cue_seconds=120,
                                cue_formatted="02:00",
                                title="B",
                            ),
                        ],
                        media_sources=[],
                    )
                    with (
                        patch.object(
                            tracked_mod,
                            "search_external_media_sources",
                            return_value=[],
                        ),
                        patch.object(
                            tracked_mod,
                            "update_published_telegram_post",
                            return_value={
                                "channelId": "-1001",
                                "photoMessageId": 10,
                                "audioMessageId": None,
                                "tracklistTarget": TelegramTracklistTarget(
                                    chat_id="-1009",
                                    placement="messages",
                                    message_ids=[21],
                                ),
                            },
                        ) as mock_upd,
                    ):
                        outcome = runner.process_tracked_release(
                            rel, details_override=tc_details
                        )
                    self.assertEqual(outcome, "updated")
                    mock_upd.assert_called_once()

                    # Audio mode with long timecodes triggers compaction / messages fallback
                    store.update_history_record(
                        "tr2",
                        publishMode="audio_with_tracklist",
                        telegramAudioMessageId=44,
                        tracks=[],
                    )
                    long_details = TracklistDetails(
                        id="tr2",
                        url=rel.url,
                        title="DJ - Mix",
                        performer="DJ",
                        set_title="Mix",
                        tracks=[
                            TrackItem(
                                position=str(i + 1),
                                cue_seconds=i * 60,
                                cue_formatted=f"{i:02d}:00",
                                title=f"Artist {i} - Track Name Extended Mix",
                            )
                            for i in range(45)
                        ],
                        media_sources=[
                            MediaSource(
                                platform="soundcloud",
                                url="https://soundcloud.com/a/b",
                                label="SC",
                                downloadable=True,
                            )
                        ],
                    )
                    rel_no_tc = TrackedRelease(
                        tracklist_id="tr2",
                        url=rel.url,
                        title="DJ - Mix",
                        performer="DJ",
                        artwork_url="",
                        has_audio=False,
                        has_timecodes=False,
                        created_at="2026-12-22T00:00:00Z",
                        updated_at="2026-12-22T00:00:00Z",
                    )
                    with (
                        patch.object(
                            tracked_mod,
                            "download_and_prepare_audio",
                            side_effect=RuntimeError("dl fail"),
                        ),
                        patch.object(
                            tracked_mod,
                            "update_published_telegram_post",
                            return_value={
                                "channelId": "-1001",
                                "photoMessageId": None,
                                "audioMessageId": 44,
                                "tracklistTarget": None,
                            },
                        ) as mock_upd,
                    ):
                        outcome = runner.process_tracked_release(
                            rel_no_tc, details_override=long_details
                        )
                    self.assertEqual(outcome, "updated")
                    self.assertEqual(
                        mock_upd.call_args.kwargs["target_placement"],
                        "audio_caption",
                    )
                    self.assertLessEqual(
                        len(mock_upd.call_args.kwargs["full_caption_html"]), 1024
                    )

                    # run_tracked_releases_check_once honors should_stop and rate_limited and sleeps between items
                    rel_b = TrackedRelease(
                        tracklist_id="tr3",
                        url="https://www.1001tracklists.com/tracklist/tr3/set.html",
                        title="DJ - B",
                        performer="DJ",
                        artwork_url="",
                        has_audio=False,
                        has_timecodes=False,
                        created_at="2026-12-22T00:00:00Z",
                        updated_at="2026-12-22T00:00:00Z",
                    )
                    runner.run_tracked_releases_check_once(should_stop=lambda: True)
                    with (
                        patch.object(
                            runner,
                            "get_due_tracked_releases",
                            return_value=[rel, rel_b],
                        ),
                        patch.object(
                            runner,
                            "process_tracked_release",
                            side_effect=["updated", "rate_limited"],
                        ) as mock_proc,
                        patch.object(tracked_mod.time, "sleep") as mock_sleep,
                    ):
                        runner.run_tracked_releases_check_once(
                            limit=2, min_age_seconds=3600
                        )
                    self.assertEqual(mock_proc.call_count, 2)
                    mock_sleep.assert_called_once()
                    sleep_s = mock_sleep.call_args.args[0]
                    self.assertGreaterEqual(sleep_s, 60.0)
                    self.assertLessEqual(sleep_s, 120.0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
