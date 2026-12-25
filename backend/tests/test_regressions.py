"""Regression tests covering audit fixes across formatting, delivery, retries, and cleanup."""

from __future__ import annotations

import html.parser
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.core import (
    AppSettings,
    MediaSource,
    PublishedRecord,
    PublishJob,
    TelegramTracklistTarget,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
)
from backend.modules.audio.download import downloader, ffmpeg_tools
from backend.modules.delivery import (
    bot_api,
    compact_tracks_text,
    post_manager,
    split_telegram_chunks,
    truncate_telegram_html,
)
from backend.modules.pipeline import runner as runner_mod
from backend.modules.pipeline import tracked as tracked_mod
from backend.storage import LocalStore
from backend.tests.fake_telegram import FakeTelegram


class _TagBalanceChecker(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.mismatches: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.mismatches.append(f"unexpected </{tag}> with stack={self.stack}")
        else:
            self.stack.pop()


def _assert_valid_telegram_html(tc: unittest.TestCase, value: str) -> None:
    checker = _TagBalanceChecker()
    checker.feed(value)
    checker.close()
    tc.assertEqual(checker.mismatches, [], f"Broken HTML in: {value!r}")
    tc.assertEqual(checker.stack, [], f"Unclosed tags {checker.stack} in: {value!r}")


def _sample_record(
    placement: str = "messages",
    message_ids: list[int] | None = None,
    audio_message_id: int | None = 11,
) -> PublishedRecord:
    return PublishedRecord(
        id="rec1",
        tracklist_id="tl1",
        tracklist_url="https://www.1001tracklists.com/tracklist/tl1/set.html",
        title="DJ Example - Live Set",
        performer="DJ Example",
        genres="House",
        artwork_url="",
        format="mp3",
        bitrate_kbps=192,
        file_size_bytes=1024,
        duration_seconds=3600,
        track_count=3,
        source_platform="soundcloud",
        published_at="2026-12-20T00:00:00Z",
        publish_mode="audio_with_tracklist",
        telegram_channel_id="-100123",
        telegram_photo_message_id=10,
        telegram_audio_message_id=audio_message_id,
        telegram_message_id=10,
        telegram_tracklist_target=TelegramTracklistTarget(
            chat_id="-100999" if placement == "messages" else "-100123",
            placement=placement,  # type: ignore[arg-type]
            message_ids=list(message_ids or [20, 21]),
            reply_to_message_id=77,
        ),
    )


class FormattingRegressionTests(unittest.TestCase):
    def test_truncate_telegram_html_preserves_tags_and_entities(self) -> None:
        raw = (
            '<b>Header &amp; Title</b> <a href="https://example.com/a&amp;b">'
            + "VeryLongText " * 100
            + "</a>"
        )
        truncated = truncate_telegram_html(raw, 120)
        self.assertLessEqual(len(truncated), 120)
        _assert_valid_telegram_html(self, truncated)
        self.assertNotIn("&am", truncated.replace("&amp;", ""))

        entity_edge = "<b>" + "a" * 10 + "&amp;" + "b" * 10 + "</b>"
        cut = truncate_telegram_html(entity_edge, 18)
        self.assertLessEqual(len(cut), 18)
        _assert_valid_telegram_html(self, cut)

    def test_compact_tracks_text_preserves_budget_link_and_never_says_zero_omitted(
        self,
    ) -> None:
        track_lines = [
            f"<code>{i:02d}:00</code> Artist {i} &amp; Co - Track Name Extended Mix"
            for i in range(1, 35)
        ]
        html = (
            "<b>Треклист:</b>\n"
            + "\n".join(track_lines)
            + '\n\n<a href="https://www.1001tracklists.com/tracklist/x/y.html">1001Tracklists</a>'
        )
        compacted, omitted = compact_tracks_text(html, 1010)
        self.assertLessEqual(len(compacted), 1010)
        self.assertGreater(omitted, 0)
        self.assertIn("1001Tracklists", compacted)
        self.assertNotIn("ещё 0 ", compacted)
        _assert_valid_telegram_html(self, compacted)

        # Single ultra-long track line must be truncated cleanly, never "...и ещё 0 треков"
        single_long = (
            "<b>Треклист:</b>\n"
            + "<code>00:00</code> "
            + "SuperLongArtistAndTrackTitle " * 60
            + '\n\n<a href="https://www.1001tracklists.com/tracklist/x/y.html">1001Tracklists</a>'
        )
        compacted_single, omitted_single = compact_tracks_text(single_long, 300)
        self.assertLessEqual(len(compacted_single), 300)
        self.assertEqual(omitted_single, 0)
        self.assertNotIn("ещё 0 ", compacted_single)
        _assert_valid_telegram_html(self, compacted_single)

    def test_split_telegram_chunks_splits_ultra_long_line_without_breaking_html(
        self,
    ) -> None:
        long_line = (
            '<b>' + "word &amp; phrase " * 25 + '</b>'
        )
        chunks = split_telegram_chunks(long_line, max_len=120)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 120)
            _assert_valid_telegram_html(self, chunk)


class PostManagerRegressionTests(unittest.TestCase):
    def test_migrate_messages_to_audio_caption_edits_first_and_keeps_comments_on_error(
        self,
    ) -> None:
        fake = FakeTelegram()
        fake.seed_message("-100123", 11, caption="old caption")
        fake.seed_message("-100999", 20, text="chunk 1")
        fake.seed_message("-100999", 21, text="chunk 2")

        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                side_effect=fake.fetch_channel_chat_info,
            ),
            patch.object(post_manager, "telegram_request", side_effect=fake.request),
            patch.object(bot_api, "telegram_request", side_effect=fake.request),
        ):
            # If editMessageCaption fails, old comments MUST remain untouched.
            fake.fail_methods["editMessageCaption"] = RuntimeError("edit failed")
            with self.assertRaisesRegex(RuntimeError, "edit failed"):
                post_manager.update_published_telegram_post(
                    token="tok",
                    channel_id="@c",
                    record=_sample_record("messages", [20, 21]),
                    tracklist_html="<b>new</b>",
                    full_caption_html="<b>new</b>",
                    target_placement="audio_caption",
                )
            self.assertIn(("-100999", 20), fake.messages)
            self.assertIn(("-100999", 21), fake.messages)
            self.assertNotIn("deleteMessage", fake.call_names())
            self.assertNotIn("deleteMessages", fake.call_names())

            # When delete_old_comments=False, caption updates and comments stay.
            fake.fail_methods.clear()
            fake.calls.clear()
            res_keep = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=_sample_record("messages", [20, 21]),
                tracklist_html="<b>kept</b>",
                full_caption_html="<b>kept</b>",
                target_placement="audio_caption",
                delete_old_comments=False,
            )
            self.assertEqual(res_keep["deletedCommentCount"], 0)
            self.assertIn(("-100999", 20), fake.messages)
            self.assertEqual(fake.messages[("-100123", 11)]["caption"], "<b>kept</b>")

            # When delete_old_comments=True, edit happens strictly BEFORE delete.
            fake.calls.clear()
            res_del = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=_sample_record("messages", [20, 21]),
                tracklist_html="<b>moved</b>",
                full_caption_html="<b>moved</b>",
                target_placement="audio_caption",
                delete_old_comments=True,
            )
            names = fake.call_names()
            edit_idx = names.index("editMessageCaption")
            del_idx = next(
                i for i, n in enumerate(names) if n in ("deleteMessage", "deleteMessages")
            )
            self.assertLess(edit_idx, del_idx)
            self.assertEqual(res_del["deletedCommentCount"], 2)
            self.assertNotIn(("-100999", 20), fake.messages)
            self.assertNotIn(("-100999", 21), fake.messages)

    def test_shrinking_comment_chunks_deletes_stale_extra_messages(self) -> None:
        fake = FakeTelegram()
        fake.seed_message("-100999", 20, text="old 1")
        fake.seed_message("-100999", 21, text="old 2")
        fake.seed_message("-100999", 22, text="old 3")
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                side_effect=fake.fetch_channel_chat_info,
            ),
            patch.object(post_manager, "telegram_request", side_effect=fake.request),
            patch.object(bot_api, "telegram_request", side_effect=fake.request),
        ):
            res = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=_sample_record("messages", [20, 21, 22]),
                tracklist_html="<b>single short chunk</b>",
                full_caption_html="<b>single short chunk</b>",
                target_placement="messages",
            )
        self.assertEqual(res["tracklistTarget"].message_ids, [20])
        self.assertEqual(res["deletedCommentCount"], 2)
        self.assertIn(("-100999", 20), fake.messages)
        self.assertNotIn(("-100999", 21), fake.messages)
        self.assertNotIn(("-100999", 22), fake.messages)

    def test_audio_caption_without_audio_message_id_is_rejected(self) -> None:
        fake = FakeTelegram()
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                side_effect=fake.fetch_channel_chat_info,
            ),
            patch.object(post_manager, "telegram_request", side_effect=fake.request),
        ):
            with self.assertRaises(RuntimeError):
                post_manager.update_published_telegram_post(
                    token="tok",
                    channel_id="@c",
                    record=_sample_record("messages", [20], audio_message_id=None),
                    tracklist_html="<b>x</b>",
                    full_caption_html="<b>x</b>",
                    target_placement="audio_caption",
                )


class BotApiRetryAndRedactionTests(unittest.TestCase):
    def test_send_message_never_retries_while_get_chat_retries(self) -> None:
        secret_tok = "12345:SECRET_TOKEN_VALUE"

        class _BoomClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json=None):
                calls.append(url)
                raise TimeoutError(f"failed calling {url}")

        fake_httpx = MagicMock()
        fake_httpx.TransportError = OSError
        fake_httpx.Client = _BoomClient

        calls: list[str] = []
        with (
            patch.object(bot_api, "httpx", fake_httpx),
            patch.object(bot_api.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                bot_api.telegram_request(secret_tok, "sendMessage", {"text": "hi"})
        self.assertEqual(len(calls), 1)
        self.assertNotIn(secret_tok, str(ctx.exception))
        self.assertIn("<token>", str(ctx.exception))

        calls.clear()
        with (
            patch.object(bot_api, "httpx", fake_httpx),
            patch.object(bot_api.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError):
                bot_api.telegram_request(secret_tok, "getChat", {"chat_id": "@c"})
        self.assertEqual(len(calls), 3)

    def test_httpx_non_json_502_raises_http_runtime_error(self) -> None:
        resp = MagicMock()
        resp.status_code = 502
        resp.json.side_effect = ValueError("not json")
        client = MagicMock()
        client.__enter__.return_value = client
        client.post.return_value = resp
        fake_httpx = MagicMock()
        fake_httpx.TransportError = OSError
        fake_httpx.Client.return_value = client

        with patch.object(bot_api, "httpx", fake_httpx):
            with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
                bot_api.telegram_request("tok", "getMe", {})


class CleanupAndRetryRegressionTests(unittest.TestCase):
    def test_prepare_artwork_files_cleans_partial_cover_when_thumb_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            fake_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
            call_num = [0]

            def _fake_run_cmd(cmd, timeout_s=60, **kwargs):
                call_num[0] += 1
                if call_num[0] == 1:
                    Path(cmd[-1]).write_bytes(b"partial-cover")
                else:
                    Path(cmd[-1]).write_bytes(b"partial-thumb")
                    raise RuntimeError("thumb ffmpeg failed")

            with (
                patch.object(
                    ffmpeg_tools, "load_artwork_bytes", return_value=fake_bytes
                ),
                patch.object(ffmpeg_tools, "run_cmd", side_effect=_fake_run_cmd),
            ):
                cover, thumb = ffmpeg_tools.prepare_artwork_files(
                    "https://example.com/a.png", "job1", dl_dir
                )
            self.assertIsNone(cover)
            self.assertIsNone(thumb)
            self.assertEqual(list(dl_dir.iterdir()), [])

    def test_downloader_retries_transient_error_on_second_attempt_and_succeeds(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            raw_file = dl_dir / "j1_src.mp3"
            attempts = [0]

            def _fake_single_source(**kwargs):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise TimeoutError("transient timeout")
                raw_file.write_bytes(b"audio-bytes")
                return raw_file, "soundcloud", ""

            src = MediaSource(
                platform="soundcloud",
                url="https://soundcloud.com/dj/set",
                label="SC",
                downloadable=True,
            )
            fake_result = MagicMock(source_platform="soundcloud")
            with (
                patch.object(
                    downloader,
                    "find_yt_dlp_cmd",
                    return_value=["yt-dlp"],
                ),
                patch.object(
                    downloader,
                    "_download_single_source",
                    side_effect=_fake_single_source,
                ),
                patch.object(
                    downloader,
                    "_transcode_audio",
                    return_value=fake_result,
                ),
            ):
                res = downloader.download_and_prepare_audio(
                    job_id="j1",
                    media_sources=[src],
                    audio_format="mp3",
                    title="DJ Set",
                    performer="DJ",
                    album="Live",
                    genre="House",
                    date="2026-12-20",
                    artwork_url="",
                    data_dir=dl_dir,
                    allow_large_mtproto=False,
                )
            self.assertEqual(attempts[0], 2)
            self.assertEqual(res.source_platform, "soundcloud")

    def test_runner_publish_cleans_temp_files_when_telegram_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            audio = tmp_path / "mix.mp3"
            cover = tmp_path / "cover.jpg"
            thumb = tmp_path / "thumb.jpg"
            for f in (audio, cover, thumb):
                f.write_bytes(b"data")

            store = LocalStore(data_dir=tmp)
            try:
                store.set_telegram_channel_id("-100123")
                runner = runner_mod.JobRunner(store, MagicMock())
                job = PublishJob(
                    id="job_cleanup",
                    tracklist_id="tl_c",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_c/set.html",
                    title="DJ - Cleanup",
                    format="mp3",
                    publish_mode="audio_with_tracklist",
                    send_to_telegram=True,
                )
                store.save_job(job)
                details = TracklistDetails(
                    id="tl_c",
                    url=job.tracklist_url,
                    title="DJ - Cleanup",
                    performer="DJ",
                    set_title="Cleanup",
                    tracks=[TrackItem(position="01", cue_seconds=0, cue_formatted="00:00", title="A")],
                )
                with (
                    patch.object(
                        store, "get_telegram_credentials", return_value=("tok", "-100123")
                    ),
                    patch.object(
                        runner_mod,
                        "publish_to_telegram",
                        side_effect=RuntimeError("tg boom"),
                    ),
                ):
                    with self.assertRaisesRegex(RuntimeError, "tg boom"):
                        runner._publish_and_record(
                            job=job,
                            details=details,
                            media={
                                "audio_paths": [str(audio)],
                                "total_size_bytes": 4,
                                "bitrate_kbps": 192,
                                "duration_seconds": 60,
                                "source_platform": "soundcloud",
                                "cover_hq_path": str(cover),
                                "thumb_path": str(thumb),
                            },
                            eff_art="",
                            cue_status="complete",
                            settings=AppSettings(),
                            mt_creds=None,
                        )
                self.assertFalse(audio.exists())
                self.assertFalse(cover.exists())
                self.assertFalse(thumb.exists())
            finally:
                store.close()

    def test_tracked_release_cleans_temp_files_when_attach_audio_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            audio = tmp_path / "trk.mp3"
            cover = tmp_path / "trk_cover.jpg"
            thumb = tmp_path / "trk_thumb.jpg"
            for f in (audio, cover, thumb):
                f.write_bytes(b"data")

            store = LocalStore(data_dir=tmp)
            try:
                store.set_telegram_channel_id("-100123")
                rec = PublishedRecord(
                    id="tr1",
                    tracklist_id="tr1",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tr1/set.html",
                    title="DJ - Tracked",
                    performer="DJ",
                    genres="House",
                    artwork_url="",
                    format="none",
                    bitrate_kbps=0,
                    file_size_bytes=0,
                    duration_seconds=0,
                    track_count=1,
                    source_platform="",
                    published_at="2026-12-20T00:00:00Z",
                    publish_mode="audio_with_tracklist",
                    telegram_channel_id="-100123",
                    telegram_photo_message_id=10,
                    telegram_message_id=10,
                )
                store.save_history_record(rec)
                rel = TrackedRelease(
                    tracklist_id="tr1",
                    url=rec.tracklist_url,
                    title="DJ - Tracked",
                    performer="DJ",
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    updated_at="2026-12-20T00:00:00Z",
                )
                details = TracklistDetails(
                    id="tr1",
                    url=rec.tracklist_url,
                    title="DJ - Tracked",
                    performer="DJ",
                    set_title="Tracked",
                    media_sources=[
                        MediaSource(
                            platform="soundcloud",
                            url="https://soundcloud.com/dj/trk",
                            label="SC",
                            downloadable=True,
                        )
                    ],
                    tracks=[TrackItem(position="01", cue_seconds=None, cue_formatted="", title="A")],
                )
                fake_prep = MagicMock(
                    audio_paths=[str(audio)],
                    cover_hq_path=str(cover),
                    thumb_path=str(thumb),
                    total_size_bytes=4,
                    bitrate_kbps=192,
                    duration_seconds=60,
                    source_platform="soundcloud",
                )
                runner = runner_mod.JobRunner(store, MagicMock())
                with (
                    patch.object(
                        store, "get_telegram_credentials", return_value=("tok", "-100123")
                    ),
                    patch.object(
                        tracked_mod, "download_and_prepare_audio", return_value=fake_prep
                    ),
                    patch.object(
                        tracked_mod,
                        "attach_audio_to_published_post",
                        side_effect=RuntimeError("attach boom"),
                    ),
                ):
                    runner.process_tracked_release(rel, details_override=details)
                self.assertFalse(audio.exists())
                self.assertFalse(cover.exists())
                self.assertFalse(thumb.exists())
            finally:
                store.close()


class WebhookAndLoggingHardeningTests(unittest.TestCase):
    def test_configure_logging_silences_httpx_and_httpcore(self) -> None:
        import logging
        from backend.core import configure_logging

        root = logging.getLogger()
        orig_level = root.level
        orig_httpx = logging.getLogger("httpx").level
        orig_httpcore = logging.getLogger("httpcore").level
        try:
            configure_logging("INFO")
            self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
            self.assertGreaterEqual(
                logging.getLogger("httpcore").level, logging.WARNING
            )
            configure_logging("DEBUG")
            self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        finally:
            root.setLevel(orig_level)
            logging.getLogger("httpx").setLevel(orig_httpx)
            logging.getLogger("httpcore").setLevel(orig_httpcore)

    def test_ensure_webhook_registered_restores_empty_url_and_skips_valid(self) -> None:
        from backend import main as main_mod

        state = MagicMock()
        state.public_base_url = "https://setcast.example/"
        state.webhook_secret = "sec"
        state.store.get_telegram_credentials.return_value = ("tok", "-100123")

        with (
            patch.object(
                main_mod,
                "telegram_request",
                return_value={"url": "https://setcast.example/webhook/telegram"},
            ),
            patch.object(main_mod, "_auto_register_webhook") as mock_reg,
        ):
            self.assertFalse(main_mod._ensure_webhook_registered(state))
            mock_reg.assert_not_called()

        with (
            patch.object(main_mod, "telegram_request", return_value={"url": ""}),
            patch.object(main_mod, "_auto_register_webhook") as mock_reg,
        ):
            self.assertTrue(main_mod._ensure_webhook_registered(state))
            mock_reg.assert_called_once_with(state)

    def test_audio_with_tracklist_does_not_post_into_channel_when_linked_chat_times_out(
        self,
    ) -> None:
        from backend.modules.delivery import publisher as pub_mod

        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "mix.mp3"
            audio.write_bytes(b"audio")
            details = TracklistDetails(
                id="ov1",
                url="https://www.1001tracklists.com/tracklist/ov1/set.html",
                title="DJ - Overflow",
                performer="DJ",
                set_title="Overflow",
                tracks=[
                    TrackItem(
                        position=f"{i:02d}",
                        cue_seconds=i * 60,
                        cue_formatted=f"{i:02d}:00",
                        title=f"Artist {i} - Very Long Track Title Extended Mix",
                    )
                    for i in range(1, 35)
                ],
            )
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", "-1009")
                ),
                patch.object(
                    pub_mod, "telegram_multipart_upload", return_value={"message_id": 50}
                ),
                patch.object(pub_mod, "telegram_request") as mock_req,
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=details,
                    audio_paths=[str(audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=3600,
                    publish_mode="audio_with_tracklist",
                    settings=AppSettings(),
                    forward_resolver=lambda ch, mid: None,
                )
            self.assertIsNone(res["tracklistTarget"])
            mock_req.assert_not_called()

    def test_attach_audio_warns_when_forward_resolver_returns_none(self) -> None:
        from backend.modules.delivery import publisher as pub_mod

        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "late.mp3"
            audio.write_bytes(b"audio")
            rec = _sample_record("messages", [20], audio_message_id=None)
            rec.publish_mode = "photo_then_audio"
            details = TracklistDetails(
                id="tl1",
                url=rec.tracklist_url,
                title=rec.title,
                performer=rec.performer,
                set_title="Live Set",
                tracks=[
                    TrackItem(
                        position="01",
                        cue_seconds=0,
                        cue_formatted="00:00",
                        title="Track A",
                    )
                ],
            )
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-100123", "-100999")
                ),
                patch.object(
                    pub_mod, "telegram_multipart_upload", return_value={"message_id": 88}
                ),
                patch.object(pub_mod, "safe_edit_caption"),
            ):
                res = pub_mod.attach_audio_to_published_post(
                    token="tok",
                    channel_id="-100123",
                    record=rec,
                    details=details,
                    audio_paths=[str(audio)],
                    thumb_path=None,
                    duration_seconds=300,
                    settings=AppSettings(),
                    forward_resolver=lambda ch, mid: None,
                )
            self.assertTrue(
                any("автопересылки" in w.lower() for w in res["warnings"]),
                f"Expected forward timeout warning, got: {res['warnings']}",
            )


if __name__ == "__main__":
    unittest.main()
