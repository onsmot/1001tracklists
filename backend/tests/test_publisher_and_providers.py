"""Unit tests covering remaining branches of delivery.publisher and audio.search.providers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.core import (
    AppSettings,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
)
from backend.modules.audio.search.base import SearchContext
from backend.modules.audio.search.providers import (
    ApplePodcastsProvider,
    HearThisProvider,
    MixcloudProvider,
    YtDlpSearchProvider,
)
from backend.modules.delivery import publisher as pub_mod


def _details(num_tracks: int = 2, *, with_timecodes: bool = True) -> TracklistDetails:
    tracks = [
        TrackItem(
            position=str(i + 1),
            cue_seconds=(i * 180) if with_timecodes else None,
            cue_formatted=f"{i * 3:02d}:00" if with_timecodes else "",
            title=f"Artist {i} - Very Long Track Title Number {i} Extended Mix",
        )
        for i in range(num_tracks)
    ]
    return TracklistDetails(
        id="tl_pub",
        url="https://www.1001tracklists.com/tracklist/pub/mix.html",
        title="DJ - Test Mix",
        performer="DJ",
        set_title="Test Mix",
        date="2026-12-20",
        genres="House",
        tracks=tracks,
    )


def _record(**overrides) -> PublishedRecord:
    base = dict(
        id="rec1",
        tracklist_id="tl_pub",
        tracklist_url="https://www.1001tracklists.com/tracklist/pub/mix.html",
        title="DJ - Test Mix",
        performer="DJ",
        date="2026-12-20",
        genres="House",
        artwork_url="",
        format="mp3",
        bitrate_kbps=0,
        file_size_bytes=0,
        duration_seconds=0,
        track_count=2,
        source_platform="soundcloud",
        published_at="2026-12-20T00:00:00Z",
        publish_mode="audio_with_tracklist",
        telegram_channel_id="-100123",
        telegram_photo_message_id=None,
        telegram_audio_message_id=None,
        telegram_tracklist_target=None,
    )
    base.update(overrides)
    return PublishedRecord(**base)


class PublisherBranchTests(unittest.TestCase):
    def test_send_single_audio_mtproto_and_missing_creds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.mp3"
            big.write_bytes(b"x")
            progress: list[str] = []

            with patch.object(pub_mod, "BOT_API_SAFE_LIMIT_BYTES", 0):
                with self.assertRaisesRegex(RuntimeError, "TELEGRAM_API_ID"):
                    pub_mod._send_single_audio(
                        token="tok",
                        channel_id="@ch",
                        audio_path=str(big),
                        thumb_path=None,
                        title="Mix",
                        performer="DJ",
                        duration_seconds=600,
                        caption="",
                    )

                def _fake_mtproto(**kwargs):
                    cb = kwargs["on_progress"]
                    cb(50, 100)
                    cb(100, 100)
                    return 444

                with patch.object(
                    pub_mod, "send_audio_via_mtproto", side_effect=_fake_mtproto
                ):
                    msg_id = pub_mod._send_single_audio(
                        token="tok",
                        channel_id="@ch",
                        audio_path=str(big),
                        thumb_path=None,
                        title="Mix",
                        performer="DJ",
                        duration_seconds=600,
                        caption="<b>cap</b>",
                        part_index=0,
                        total_parts=2,
                        mtproto={"api_id": 123, "api_hash": "h", "session_string": "s"},
                        on_progress=progress.append,
                    )
            self.assertEqual(msg_id, 444)
            self.assertTrue(any("MTProto" in p for p in progress))
            self.assertTrue(any("Финализация" in p for p in progress))

    def test_send_single_audio_bot_api_with_thumb_and_m4a(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "mix.m4a"
            thumb = Path(tmp) / "thumb.jpg"
            audio.write_bytes(b"m4a")
            thumb.write_bytes(b"jpg")
            progress: list[str] = []
            with patch.object(
                pub_mod, "telegram_multipart_upload", return_value={"message_id": 88}
            ) as mock_up:
                msg_id = pub_mod._send_single_audio(
                    token="tok",
                    channel_id="@ch",
                    audio_path=str(audio),
                    thumb_path=str(thumb),
                    title="Mix",
                    performer="DJ",
                    duration_seconds=120,
                    caption="cap",
                    reply_to_id=10,
                    on_progress=progress.append,
                )
            self.assertEqual(msg_id, 88)
            fields, files = mock_up.call_args.args[2], mock_up.call_args.args[3]
            self.assertEqual(fields["reply_to_message_id"], "10")
            self.assertEqual(files["audio"][2], "audio/mp4")
            self.assertIn("thumbnail", files)
            self.assertTrue(progress)

    def test_try_send_comment_guards_and_error(self) -> None:
        self.assertIsNone(
            pub_mod._try_send_comment(
                token="t",
                linked_chat_id=None,
                anchor_id=1,
                tracklist_html="hi",
                wait_for_forward=lambda _: (1, 2),
            )
        )
        self.assertIsNone(
            pub_mod._try_send_comment(
                token="t",
                linked_chat_id="-100",
                anchor_id=1,
                tracklist_html="hi",
                wait_for_forward=lambda _: None,
            )
        )
        with patch.object(
            pub_mod, "_send_comment_chunks", side_effect=RuntimeError("forbidden")
        ):
            self.assertIsNone(
                pub_mod._try_send_comment(
                    token="t",
                    linked_chat_id="-100",
                    anchor_id=1,
                    tracklist_html="hi",
                    wait_for_forward=lambda _: (-100, 9),
                )
            )

    def test_publish_modes_fallbacks_and_text_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cover = Path(tmp) / "cover.jpg"
            audio = Path(tmp) / "a.mp3"
            cover.write_bytes(b"img")
            audio.write_bytes(b"mp3")
            progress: list[str] = []

            # photo_then_audio without linked_chat_id -> NEVER falls back to audio_caption
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", None)
                ),
                patch.object(
                    pub_mod,
                    "telegram_multipart_upload",
                    side_effect=[{"message_id": 1}, {"message_id": 2}],
                ),
                patch.object(
                    pub_mod, "telegram_request", return_value={"ok": True}
                ) as mock_req,
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(2),
                    audio_paths=[str(audio)],
                    cover_hq_path=str(cover),
                    thumb_path=None,
                    duration_seconds=300,
                    publish_mode="photo_then_audio",
                    settings=AppSettings(),
                    on_progress=progress.append,
                )
            self.assertIsNone(res["tracklistTarget"])
            mock_req.assert_not_called()

            # photo_then_audio without cover image -> header on audio, tracklist ONLY in comments
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", "-1002")
                ),
                patch.object(
                    pub_mod,
                    "telegram_multipart_upload",
                    return_value={"message_id": 5},
                ) as mock_up,
                patch.object(
                    pub_mod, "telegram_request", return_value={"message_id": 6}
                ) as mock_req,
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(2),
                    audio_paths=[str(audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=300,
                    publish_mode="photo_then_audio",
                    settings=AppSettings(),
                    forward_resolver=lambda _c, m: (-1002, 100 + m),
                )
            self.assertIsNone(res["photoMessageId"])
            self.assertEqual(res["audioMessageId"], 5)
            self.assertEqual(res["messageId"], 5)
            self.assertNotIn("Треклист", mock_up.call_args.args[2].get("caption", ""))
            self.assertEqual(mock_req.call_args.args[1], "sendMessage")
            self.assertEqual(mock_req.call_args.args[2]["reply_to_message_id"], 105)
            self.assertEqual(res["tracklistTarget"].placement, "messages")

            # audio_with_tracklist fits in caption
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", None)
                ),
                patch.object(
                    pub_mod,
                    "telegram_multipart_upload",
                    return_value={"message_id": 11},
                ),
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(2),
                    audio_paths=[str(audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=300,
                    publish_mode="audio_with_tracklist",
                    settings=AppSettings(),
                )
            self.assertEqual(res["tracklistTarget"].placement, "audio_caption")

            # audio_with_tracklist overflow -> fallback reply to channel message
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", None)
                ),
                patch.object(
                    pub_mod,
                    "telegram_multipart_upload",
                    return_value={"message_id": 12},
                ),
                patch.object(
                    pub_mod, "telegram_request", return_value={"message_id": 13}
                ),
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(40),
                    audio_paths=[str(audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=300,
                    publish_mode="audio_with_tracklist",
                    settings=AppSettings(),
                )
            self.assertEqual(res["tracklistTarget"].placement, "messages")

            # else mode (default caption mode)
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", None)
                ),
                patch.object(
                    pub_mod,
                    "telegram_multipart_upload",
                    return_value={"message_id": 21},
                ),
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(2),
                    audio_paths=[str(audio)],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=300,
                    publish_mode="audio_only",
                    settings=AppSettings(),
                )
            self.assertEqual(res["audioMessageId"], 21)

            # Text-only post with linked chat comment
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", "-1002")
                ),
                patch.object(
                    pub_mod,
                    "telegram_request",
                    side_effect=[{"message_id": 31}, {"message_id": 32}],
                ),
            ):
                res = pub_mod.publish_to_telegram(
                    token="tok",
                    channel_id="@ch",
                    details=_details(2),
                    audio_paths=[],
                    cover_hq_path=None,
                    thumb_path=None,
                    duration_seconds=0,
                    publish_mode="audio_with_tracklist",
                    settings=AppSettings(),
                    forward_resolver=lambda _c, _m: (-1002, 99),
                    on_progress=progress.append,
                )
            self.assertEqual(res["messageId"], 31)
            self.assertEqual(res["tracklistTarget"].message_ids, [32])

            # No primary message delivered -> RuntimeError
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("-1001", None)
                ),
                patch.object(
                    pub_mod, "telegram_multipart_upload", return_value={"message_id": 0}
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "ни одного сообщения"):
                    pub_mod.publish_to_telegram(
                        token="tok",
                        channel_id="@ch",
                        details=_details(2),
                        audio_paths=[str(audio)],
                        cover_hq_path=None,
                        thumb_path=None,
                        duration_seconds=100,
                        publish_mode="audio_only",
                        settings=AppSettings(),
                    )

    def test_attach_audio_empty_multipart_caption_and_errors(self) -> None:
        # Empty audio_paths returns existing fields untouched
        rec = _record(telegram_audio_message_id=5)
        res = pub_mod.attach_audio_to_published_post(
            token="t",
            channel_id="@ch",
            record=rec,
            details=_details(2),
            audio_paths=[],
            thumb_path=None,
            duration_seconds=0,
            settings=AppSettings(),
        )
        self.assertEqual(res["audioMessageId"], 5)

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "p1.mp3"
            p2 = Path(tmp) / "p2.mp3"
            p1.write_bytes(b"1")
            p2.write_bytes(b"2")

            # Non-photo mode, multi-part, compacted long tracklist replaces old messages target
            old_target = TelegramTracklistTarget(
                chat_id="-100999", placement="messages", message_ids=[77]
            )
            rec_audio = _record(
                publish_mode="audio_with_tracklist",
                telegram_tracklist_target=old_target,
            )
            with (
                patch.object(
                    pub_mod, "fetch_channel_chat_info", return_value=("", None)
                ),
                patch.object(pub_mod, "_send_single_audio", side_effect=[101, 102]),
                patch.object(pub_mod, "delete_telegram_messages") as mock_del,
            ):
                res = pub_mod.attach_audio_to_published_post(
                    token="t",
                    channel_id="@ch",
                    record=rec_audio,
                    details=_details(30),
                    audio_paths=[str(p1), str(p2)],
                    thumb_path=None,
                    duration_seconds=3600,
                    settings=AppSettings(),
                )
            self.assertEqual(res["audioMessageId"], 101)
            self.assertEqual(res["channelId"], "-100123")
            self.assertEqual(res["tracklistTarget"].placement, "audio_caption")
            mock_del.assert_called_once_with("t", "-100999", [77])

            # Photo mode swallows safe_edit_caption and comment duplication errors
            rec_photo = _record(
                publish_mode="photo_then_audio", telegram_photo_message_id=10
            )
            with (
                patch.object(
                    pub_mod,
                    "fetch_channel_chat_info",
                    return_value=("-100123", "-100999"),
                ),
                patch.object(pub_mod, "_send_single_audio", return_value=201),
                patch.object(
                    pub_mod, "safe_edit_caption", side_effect=RuntimeError("edit fail")
                ),
                patch.object(
                    pub_mod,
                    "_send_comment_chunks",
                    side_effect=RuntimeError("comment fail"),
                ),
            ):
                res = pub_mod.attach_audio_to_published_post(
                    token="t",
                    channel_id="@ch",
                    record=rec_photo,
                    details=_details(2),
                    audio_paths=[str(p1)],
                    thumb_path=None,
                    duration_seconds=300,
                    settings=AppSettings(),
                    forward_resolver=lambda _c, _m: (-100999, 55),
                )
            self.assertEqual(res["audioMessageId"], 201)


class SearchProvidersBranchTests(unittest.TestCase):
    def test_hearthis_provider(self) -> None:
        prov = HearThisProvider()
        ctx = SearchContext(query="dj mix", title="Mix")
        with patch(
            "backend.modules.audio.search.providers.fetch_json",
            side_effect=RuntimeError("net"),
        ):
            self.assertEqual(prov.search(ctx), [])
        with patch(
            "backend.modules.audio.search.providers.fetch_json",
            return_value={"not": "list"},
        ):
            self.assertEqual(prov.search(ctx), [])
        payload = [
            "bad",
            {"title": "no url"},
            {
                "permalink_url": "https://hearthis.at/dj/mix/",
                "title": "Mix",
                "user": {"username": "dj"},
                "duration": "3600",
            },
        ]
        with patch(
            "backend.modules.audio.search.providers.fetch_json", return_value=payload
        ):
            rows = prov.search(ctx)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uploader"], "dj")
        self.assertEqual(rows[0]["durationSeconds"], 3600)

    def test_mixcloud_provider(self) -> None:
        prov = MixcloudProvider()
        ctx = SearchContext(
            query="custom query",
            performer="DJ",
            title="DJ - Set 2026",
            date="2026-01-01",
        )
        with patch(
            "backend.modules.audio.search.providers.fetch_json",
            side_effect=RuntimeError("err"),
        ):
            self.assertEqual(prov.search(ctx), [])
        with patch(
            "backend.modules.audio.search.providers.fetch_json",
            return_value={"data": "nope"},
        ):
            self.assertEqual(prov.search(ctx), [])
        rows_data = {
            "data": [
                "skip",
                {"name": "no url"},
                {
                    "url": "https://www.mixcloud.com/a/1/",
                    "name": "Set 1",
                    "user": {"name": "DJ"},
                    "audio_length": 3600,
                },
                {"url": "https://www.mixcloud.com/a/1/", "name": "Dup"},
                *[
                    {
                        "url": f"https://www.mixcloud.com/a/{i}/",
                        "name": f"Set {i}",
                        "user": {},
                        "audio_length": 1800,
                    }
                    for i in range(2, 8)
                ],
            ]
        }
        with patch(
            "backend.modules.audio.search.providers.fetch_json", return_value=rows_data
        ):
            rows = prov.search(ctx)
        self.assertGreaterEqual(len(rows), 6)

    def test_apple_podcasts_provider(self) -> None:
        prov = ApplePodcastsProvider()
        ctx = SearchContext(query="radio show", title="Show")
        with patch(
            "backend.modules.audio.search.providers.fetch_json",
            side_effect=RuntimeError("err"),
        ):
            self.assertEqual(prov.search(ctx), [])
        with patch(
            "backend.modules.audio.search.providers.fetch_json", return_value=[]
        ):
            self.assertEqual(prov.search(ctx), [])
        data = {
            "results": [
                "bad",
                {"trackName": "no url"},
                {
                    "episodeUrl": "https://cdn.example.com/ep1.mp3",
                    "trackName": "Ep 1",
                    "collectionName": "Show",
                    "trackTimeMillis": 3600000,
                },
                {
                    "trackViewUrl": "https://podcasts.apple.com/ep2",
                    "trackName": "Ep 2",
                    "artistName": "DJ",
                    "trackTimeMillis": 0,
                },
            ]
        }
        with patch(
            "backend.modules.audio.search.providers.fetch_json", return_value=data
        ):
            rows = prov.search(ctx)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["platform"], "direct")
        self.assertEqual(rows[0]["durationSeconds"], 3600)
        self.assertEqual(rows[1]["platform"], "apple")
        self.assertIsNone(rows[1]["durationSeconds"])

    def test_ytdlp_provider_error_and_edge_cases(self) -> None:
        prov = YtDlpSearchProvider(
            platform="soundcloud", label="SoundCloud", search_prefix="scsearch5"
        )
        ctx = SearchContext(query="dj mix", title="Mix")
        with (
            patch(
                "backend.modules.audio.search.providers._find_yt_dlp",
                return_value=["yt-dlp"],
            ),
            patch(
                "backend.modules.audio.search.providers.subprocess.run",
                return_value=SimpleNamespace(returncode=1, stdout=""),
            ),
        ):
            self.assertEqual(prov.search(ctx), [])
        with (
            patch(
                "backend.modules.audio.search.providers._find_yt_dlp",
                return_value=["yt-dlp"],
            ),
            patch(
                "backend.modules.audio.search.providers.subprocess.run",
                side_effect=OSError("missing"),
            ),
        ):
            self.assertEqual(prov.search(ctx), [])
        with (
            patch(
                "backend.modules.audio.search.providers._find_yt_dlp",
                return_value=["yt-dlp"],
            ),
            patch(
                "backend.modules.audio.search.providers.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=json.dumps({"entries": "bad"})
                ),
            ),
        ):
            self.assertEqual(prov.search(ctx), [])
        with (
            patch(
                "backend.modules.audio.search.providers._find_yt_dlp",
                return_value=["yt-dlp"],
            ),
            patch(
                "backend.modules.audio.search.providers.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "entries": [
                                "bad",
                                {"title": "no url"},
                                {
                                    "webpage_url": "https://soundcloud.com/a/b",
                                    "title": "SC Mix",
                                    "channel": "CH",
                                    "duration": 120,
                                },
                            ]
                        }
                    ),
                ),
            ),
        ):
            rows = prov.search(ctx)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["uploader"], "CH")


if __name__ == "__main__":
    unittest.main()
