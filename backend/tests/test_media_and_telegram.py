"""Unit tests for :mod:`backend.modules.audio` and :mod:`backend.modules.delivery`."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.core import (
    AppSettings,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
)
from backend.modules.audio import (
    build_download_strategies,
    normalize_bbc_url,
    resolve_bbc_audio_stream,
    resolve_safe_download_path,
    select_bitrate_kbps,
    validate_external_media_url,
)
from backend.modules.delivery import (
    attach_audio_to_published_post,
    build_telegram_message_url,
    build_telegram_post_texts,
    compact_tracks_text,
    format_network_error,
    publish_to_telegram,
    split_telegram_chunks,
)


class MediaTests(unittest.TestCase):
    """Verify media URL validation, BBC resolver, download strategies, and bitrate sizing."""

    def test_bbc_url_and_stream_resolution(self) -> None:
        url, pid = normalize_bbc_url(
            "https://www.bbc.co.uk/sounds/play/m0035frv?partner=1001"
        )
        self.assertEqual(url, "https://www.bbc.co.uk/programmes/m0035frv")
        self.assertEqual(pid, "m0035frv")
        self.assertEqual(validate_external_media_url(url), url)

        def fake_fetch(
            target: str, proxy_url: str = "", timeout_s: float = 20.0
        ) -> dict:
            if target.endswith("/playlist.json"):
                return {"defaultAvailableVersion": {"pid": "v0001234"}}
            if "/audio-nondrm-download/" in target:
                return {
                    "media": [
                        {
                            "kind": "audio",
                            "type": "audio/mpeg",
                            "bitrate": "320",
                            "connection": [
                                {
                                    "href": "https://cdn.bbc.co.uk/high.mp3",
                                    "transferFormat": "plain",
                                }
                            ],
                        }
                    ]
                }
            return {"media": []}

        with patch(
            "backend.modules.audio.download.bbc.bbc_fetch_json", side_effect=fake_fetch
        ):
            resolved = resolve_bbc_audio_stream("m0035frv")
        self.assertEqual(resolved["kind"], "direct")
        self.assertEqual(resolved["bitrate"], 320)

    def test_strategies_no_cookies_first_and_bitrate_ladder(self) -> None:
        yt_strats = build_download_strategies(
            "youtube", yt_ck="/tmp/yt.txt", eff_proxy="http://p.example:8080"
        )
        first_ck = next(i for i, s in enumerate(yt_strats) if s["cookies"] is not None)
        self.assertGreaterEqual(first_ck, 4)
        self.assertGreaterEqual(
            select_bitrate_kbps(3600, allow_large_mtproto=True), 256
        )
        self.assertLessEqual(select_bitrate_kbps(3600, allow_large_mtproto=False), 128)

    def test_safe_download_path_strips_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dl_dir = Path(tmpdir)
            resolved = resolve_safe_download_path(dl_dir, "../../etc/passwd")
            self.assertEqual(resolved.parent, dl_dir.resolve())
            self.assertEqual(resolved.name, "passwd")


class TelegramFormattingTests(unittest.TestCase):
    """Verify clickable plain-text timecodes, chunk splitting, and error formatting."""

    def test_plain_text_timecodes_and_compacting(self) -> None:
        tracks = [
            TrackItem(
                position="01",
                cue_seconds=0,
                cue_formatted="00:00",
                title="Intro - Original Mix",
            ),
            TrackItem(
                position="02",
                cue_seconds=255,
                cue_formatted="04:15",
                title="Artist - Track & Bass",
            ),
            TrackItem(
                position="03", cue_seconds=3750, cue_formatted="1:02:30", title="Closer"
            ),
        ]
        header, tl_html, full = build_telegram_post_texts(
            url="https://www.1001tracklists.com/tracklist/test/mix.html",
            date="2026-12-15",
            genres="Melodic House & Techno, Trance",
            tracks=tracks,
            settings=AppSettings(),
        )
        self.assertIn("#MelodicHouseTechno #Trance", header)
        self.assertIn("04:15 Artist - Track &amp; Bass", tl_html)
        self.assertNotIn("<code>", tl_html)
        self.assertNotIn("<code>", full)
        compacted, _ = compact_tracks_text(tl_html, max_html_len=1010)
        self.assertNotIn("<code>", compacted)

    def test_chunk_splitting_and_network_error_formatting(self) -> None:
        big = "\n".join(f"00:{i:02d} Track Name {i}" for i in range(60))
        chunks = split_telegram_chunks(big, max_len=250)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 250 for c in chunks))

        err = RuntimeError("timeout")
        formatted = format_network_error(
            err, "https://api.telegram.org/bot<token>/sendMessage"
        )
        self.assertIn("RuntimeError: timeout", formatted)
        self.assertIn("sendMessage", formatted)

    def test_message_url_and_cover_comment_layout(self) -> None:
        self.assertEqual(
            build_telegram_message_url("@my_channel", 42),
            "https://t.me/my_channel/42",
        )
        self.assertEqual(
            build_telegram_message_url("-1001234567890", 99),
            "https://t.me/c/1234567890/99",
        )
        self.assertIsNone(build_telegram_message_url("", 42))
        self.assertIsNone(build_telegram_message_url("-1001234567890", 0))

        tracks = [
            TrackItem(
                position="1",
                cue_seconds=0,
                cue_formatted="00:00",
                title="Manoo & Akpossoul - Force",
            ),
            TrackItem(
                position="2",
                cue_seconds=464,
                cue_formatted="07:44",
                title="Prospa - Don't Stop",
            ),
        ]
        url = "https://www.1001tracklists.com/tracklist/abc/halo.html"
        settings = AppSettings(include_source_link=True, include_genres_hashtags=True)

        header, tl_html, _ = build_telegram_post_texts(
            url=url,
            date="2026-10-30",
            genres="Progressive House, Mainstage",
            tracks=tracks,
            settings=settings,
            title="HALŌ @ Marquee, Singapore 2026-10-30",
            audio_missing=True,
        )
        self.assertEqual(
            header,
            "<b>HALŌ @ Marquee, Singapore</b>\n"
            "#ProgressiveHouse #Mainstage · 2026-10-30\n\n"
            "Аудио пока нет — добавим, как появится.",
        )
        self.assertNotIn("1001Tracklists", header)
        self.assertIn(f'<a href="{url}">1001Tracklists</a>', tl_html)

        updated_header, _, _ = build_telegram_post_texts(
            url=url,
            date="2026-10-30",
            genres="Progressive House, Mainstage",
            tracks=tracks,
            settings=settings,
            title="HALŌ @ Marquee, Singapore",
            audio_message_url="https://t.me/my_channel/123",
        )
        self.assertNotIn("Аудио пока нет", updated_header)
        self.assertIn(
            '<a href="https://t.me/my_channel/123">Аудио добавлено ↓</a>',
            updated_header,
        )


class TelegramPublisherTests(unittest.TestCase):
    """Verify photo_then_audio publishing and late-audio attachment workflows."""

    def _sample_details(self, *, with_timecodes: bool = True) -> TracklistDetails:
        tracks = [
            TrackItem(
                position="1",
                cue_seconds=0 if with_timecodes else None,
                cue_formatted="00:00" if with_timecodes else "",
                title="Manoo & Akpossoul - Force",
            ),
            TrackItem(
                position="2",
                cue_seconds=464 if with_timecodes else None,
                cue_formatted="07:44" if with_timecodes else "",
                title="Prospa - Don't Stop",
            ),
        ]
        return TracklistDetails(
            id="tl_halo",
            url="https://www.1001tracklists.com/tracklist/abc/halo.html",
            title="HALŌ @ Marquee, Singapore 2026-10-30",
            performer="HALŌ",
            set_title="Marquee, Singapore",
            date="2026-10-30",
            genres="Progressive House, Mainstage",
            artwork_url="",
            tracks=tracks,
            media_sources=[],
        )

    def test_publish_photo_then_audio_with_audio_posts_comment_on_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cover = Path(tmpdir) / "cover.jpg"
            audio = Path(tmpdir) / "set.mp3"
            cover.write_bytes(b"img")
            audio.write_bytes(b"mp3")

            uploads: list[tuple[str, dict]] = []
            requests: list[tuple[str, dict]] = []
            resolved_anchors: list[int] = []

            def fake_upload(token, method, fields, files):
                uploads.append((method, dict(fields)))
                return {"message_id": 10 if method == "sendPhoto" else 20}

            def fake_request(token, method, payload):
                requests.append((method, dict(payload)))
                return {"message_id": 300}

            def fake_resolver(ch_id: str, msg_id: int) -> tuple[int, int]:
                resolved_anchors.append(msg_id)
                return (-100999, 500 + msg_id)

            with (
                patch(
                    "backend.modules.delivery.publisher.fetch_channel_chat_info",
                    return_value=("-100111222333", "-100999"),
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_multipart_upload",
                    side_effect=fake_upload,
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_request",
                    side_effect=fake_request,
                ),
            ):
                result = publish_to_telegram(
                    token="tok",
                    channel_id="@setcast_test",
                    details=self._sample_details(with_timecodes=True),
                    audio_paths=[str(audio)],
                    cover_hq_path=str(cover),
                    thumb_path=None,
                    duration_seconds=3600,
                    publish_mode="photo_then_audio",
                    settings=AppSettings(
                        include_source_link=True, include_genres_hashtags=True
                    ),
                    forward_resolver=fake_resolver,
                )

            self.assertEqual(uploads[0][0], "sendPhoto")
            self.assertIn("<b>HALŌ @ Marquee, Singapore</b>", uploads[0][1]["caption"])
            self.assertNotIn("1001Tracklists", uploads[0][1]["caption"])
            self.assertNotIn("Аудио пока нет", uploads[0][1]["caption"])
            self.assertEqual(uploads[1][0], "sendAudio")
            self.assertNotIn("caption", uploads[1][1])
            self.assertEqual(resolved_anchors, [20])
            self.assertEqual(requests[0][0], "sendMessage")
            self.assertEqual(requests[0][1]["reply_to_message_id"], 520)
            self.assertIn("1001Tracklists", requests[0][1]["text"])
            self.assertIn("07:44 Prospa - Don't Stop", requests[0][1]["text"])
            self.assertEqual(result["photoMessageId"], 10)
            self.assertEqual(result["audioMessageId"], 20)
            self.assertEqual(result["tracklistTarget"].placement, "messages")

    def test_publish_photo_then_audio_without_audio_comments_on_cover(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cover = Path(tmpdir) / "cover.jpg"
            cover.write_bytes(b"img")

            uploads: list[tuple[str, dict]] = []
            requests: list[tuple[str, dict]] = []
            resolved_anchors: list[int] = []

            def fake_upload(token, method, fields, files):
                uploads.append((method, dict(fields)))
                return {"message_id": 10}

            def fake_request(token, method, payload):
                requests.append((method, dict(payload)))
                return {"message_id": 200}

            def fake_resolver(ch_id: str, msg_id: int) -> tuple[int, int]:
                resolved_anchors.append(msg_id)
                return (-100999, 500 + msg_id)

            with (
                patch(
                    "backend.modules.delivery.publisher.fetch_channel_chat_info",
                    return_value=("-100111222333", "-100999"),
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_multipart_upload",
                    side_effect=fake_upload,
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_request",
                    side_effect=fake_request,
                ),
            ):
                result = publish_to_telegram(
                    token="tok",
                    channel_id="@setcast_test",
                    details=self._sample_details(with_timecodes=False),
                    audio_paths=[],
                    cover_hq_path=str(cover),
                    thumb_path=None,
                    duration_seconds=0,
                    publish_mode="photo_then_audio",
                    settings=AppSettings(
                        include_source_link=True, include_genres_hashtags=True
                    ),
                    forward_resolver=fake_resolver,
                )

            self.assertEqual(len(uploads), 1)
            self.assertIn(
                "Аудио пока нет — добавим, как появится.", uploads[0][1]["caption"]
            )
            self.assertNotIn("1001Tracklists", uploads[0][1]["caption"])
            self.assertEqual(resolved_anchors, [10])
            self.assertEqual(requests[0][1]["reply_to_message_id"], 510)
            self.assertIn("1. Manoo &amp; Akpossoul - Force", requests[0][1]["text"])
            self.assertIn("1001Tracklists", requests[0][1]["text"])
            self.assertIsNone(result["audioMessageId"])
            self.assertEqual(result["tracklistTarget"].reply_to_message_id, 510)

    def test_attach_late_audio_edits_cover_and_duplicates_comment_without_delete(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            audio = Path(tmpdir) / "set.mp3"
            audio.write_bytes(b"mp3")

            record = PublishedRecord(
                id="pub_halo",
                tracklist_id="tl_halo",
                tracklist_url="https://www.1001tracklists.com/tracklist/abc/halo.html",
                title="HALŌ @ Marquee, Singapore",
                performer="HALŌ",
                date="2026-10-30",
                genres="Progressive House, Mainstage",
                artwork_url="",
                format="mp3",
                bitrate_kbps=0,
                file_size_bytes=0,
                duration_seconds=0,
                track_count=2,
                source_platform="soundcloud",
                published_at="2026-12-01T10:00:00Z",
                publish_mode="photo_then_audio",
                telegram_channel_id="-100111222333",
                telegram_photo_message_id=10,
                telegram_audio_message_id=None,
                telegram_tracklist_target=TelegramTracklistTarget(
                    chat_id="-100999",
                    placement="messages",
                    message_ids=[200],
                    reply_to_message_id=510,
                ),
            )

            uploads: list[tuple[str, dict]] = []
            requests: list[tuple[str, dict]] = []
            edited_captions: list[tuple[str, int, str]] = []

            def fake_upload(token, method, fields, files):
                uploads.append((method, dict(fields)))
                return {"message_id": 55}

            def fake_request(token, method, payload):
                requests.append((method, dict(payload)))
                return {"message_id": 301}

            def fake_edit_caption(token, chat_id, message_id, html_text):
                edited_captions.append((str(chat_id), int(message_id), html_text))

            with (
                patch(
                    "backend.modules.delivery.publisher.fetch_channel_chat_info",
                    return_value=("-100111222333", "-100999"),
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_multipart_upload",
                    side_effect=fake_upload,
                ),
                patch(
                    "backend.modules.delivery.publisher.telegram_request",
                    side_effect=fake_request,
                ),
                patch(
                    "backend.modules.delivery.publisher.safe_edit_caption",
                    side_effect=fake_edit_caption,
                ),
                patch(
                    "backend.modules.delivery.publisher.delete_telegram_messages"
                ) as mock_delete,
            ):
                res = attach_audio_to_published_post(
                    token="tok",
                    channel_id="@setcast_test",
                    record=record,
                    details=self._sample_details(with_timecodes=True),
                    audio_paths=[str(audio)],
                    thumb_path=None,
                    duration_seconds=3600,
                    settings=AppSettings(
                        include_source_link=True, include_genres_hashtags=True
                    ),
                    forward_resolver=lambda ch, msg_id: (-100999, 600 + msg_id),
                )

            self.assertEqual(uploads[0][0], "sendAudio")
            self.assertEqual(uploads[0][1]["reply_to_message_id"], "10")
            self.assertNotIn("caption", uploads[0][1])
            self.assertEqual(len(edited_captions), 1)
            self.assertEqual(edited_captions[0][0], "-100111222333")
            self.assertEqual(edited_captions[0][1], 10)
            self.assertIn(
                '<a href="https://t.me/setcast_test/55">Аудио добавлено ↓</a>',
                edited_captions[0][2],
            )
            mock_delete.assert_not_called()
            self.assertEqual(requests[0][0], "sendMessage")
            self.assertEqual(requests[0][1]["reply_to_message_id"], 655)
            self.assertIn("1001Tracklists", requests[0][1]["text"])
            self.assertEqual(res["audioMessageId"], 55)
            self.assertEqual(res["tracklistTarget"].message_ids, [301])
            self.assertEqual(res["tracklistTarget"].reply_to_message_id, 655)


if __name__ == "__main__":
    unittest.main()
