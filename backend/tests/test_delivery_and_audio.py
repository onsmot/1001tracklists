"""Unit tests for Telegram webhook/post_manager and audio download strategies/ffmpeg_tools."""

from __future__ import annotations

import base64
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.core import PublishedRecord, TelegramTracklistTarget
from backend.modules.audio.download import ffmpeg_tools, strategies
from backend.modules.delivery import post_manager, webhook
from backend.storage import LocalStore


def _sample_record(
    placement: str = "messages", msg_ids: list[int] | None = None
) -> PublishedRecord:
    return PublishedRecord(
        id="r1",
        tracklist_id="t1",
        tracklist_url="https://www.1001tracklists.com/tracklist/t1/set.html",
        title="DJ - Set",
        performer="DJ",
        genres="House",
        artwork_url="",
        format="mp3",
        bitrate_kbps=192,
        file_size_bytes=1024,
        duration_seconds=3600,
        track_count=2,
        source_platform="soundcloud",
        published_at="2026-01-01T00:00:00Z",
        publish_mode="photo_then_audio",
        telegram_channel_id="-100123",
        telegram_photo_message_id=10,
        telegram_audio_message_id=11,
        telegram_message_id=11,
        telegram_tracklist_target=TelegramTracklistTarget(
            chat_id="-100999",
            placement=placement,
            message_ids=msg_ids if msg_ids is not None else [20],
            reply_to_message_id=5,
        ),
    )


class WebhookTests(unittest.TestCase):
    def test_automatic_forward_and_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                runner = MagicMock()
                wake = threading.Event()
                with (
                    patch.object(
                        store, "get_telegram_credentials", return_value=("tok", "@chan")
                    ),
                    patch.object(webhook, "notify_telegram_chat") as mock_notify,
                ):
                    # Non-dict message ignored
                    webhook.handle_telegram_update(
                        {},
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: True,
                    )
                    # Automatic forward saved
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "is_automatic_forward": True,
                                "forward_from_chat": {"id": -100123},
                                "forward_from_message_id": 7,
                                "chat": {"id": -100999},
                                "message_id": 55,
                                "text": "hello",
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: False,
                    )
                    self.assertEqual(
                        store.get_telegram_forward(-100123, 7), (-100999, 55)
                    )

                    # Unauthorized command ignored
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "text": "/status",
                                "chat": {"id": 99},
                                "from": {"id": 99},
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: False,
                    )
                    mock_notify.assert_not_called()

                    # /help and /status
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "text": "/help@setcast_bot",
                                "chat": {"id": 1},
                                "from": {"id": 1},
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: True,
                    )
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "text": "/status",
                                "chat": {"id": 1},
                                "from": {"id": 1},
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: True,
                    )
                    self.assertEqual(mock_notify.call_count, 2)

                    # /publish missing url & valid url
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "text": "/publish",
                                "chat": {"id": 1},
                                "from": {"id": 1},
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: True,
                    )
                    runner.store = store
                    runner.enqueue_publish_job.return_value = MagicMock(
                        queue_order=1,
                        tracklist_url="https://www.1001tracklists.com/tracklist/abc123/set.html",
                    )
                    webhook.handle_telegram_update(
                        {
                            "message": {
                                "text": "/publish https://www.1001tracklists.com/tracklist/abc123/set.html",
                                "chat": {"id": 1},
                                "from": {"id": 1},
                            }
                        },
                        store=store,
                        runner=runner,
                        wake_event=wake,
                        max_per_run=3,
                        is_authorized_chat=lambda c, u: True,
                    )
                    self.assertTrue(wake.is_set())

                    # /poll dispatches background thread across modes
                    for res in (
                        {"mode": "gha", "maxEnqueue": 10},
                        {"mode": "skipped_external"},
                        {"mode": "local", "scanned": 3, "enqueued": 1},
                    ):
                        runner.dispatch_collector_poll.return_value = res
                        webhook.handle_telegram_update(
                            {
                                "message": {
                                    "text": "/poll",
                                    "chat": {"id": 1},
                                    "from": {"id": 1},
                                }
                            },
                            store=store,
                            runner=runner,
                            wake_event=wake,
                            max_per_run=3,
                            is_authorized_chat=lambda c, u: True,
                        )
                        time.sleep(0.05)
                    self.assertGreaterEqual(mock_notify.call_count, 7)
            finally:
                store.close()


class PostManagerTests(unittest.TestCase):
    def test_safe_edit_and_update_placements(self) -> None:
        with patch.object(
            post_manager,
            "telegram_request",
            side_effect=RuntimeError("Bad Request: message is not modified"),
        ):
            post_manager.safe_edit_caption("tok", "-100", 1, "cap")
            self.assertFalse(post_manager.safe_edit_text("tok", "-100", 1, "txt"))

        with patch.object(
            post_manager, "telegram_request", side_effect=RuntimeError("fatal")
        ):
            with self.assertRaises(RuntimeError):
                post_manager.safe_edit_caption("tok", "-100", 1, "cap")
            with self.assertRaises(RuntimeError):
                post_manager.safe_edit_text("tok", "-100", 1, "txt")

        rec_none = _sample_record()
        rec_none.telegram_tracklist_target = None
        with patch.object(
            post_manager, "fetch_channel_chat_info", return_value=("-100123", "")
        ):
            with self.assertRaises(RuntimeError):
                post_manager.update_published_telegram_post(
                    token="tok",
                    channel_id="@c",
                    record=rec_none,
                    tracklist_html="<b>tl</b>",
                    full_caption_html="<b>full</b>",
                )

        # Migrate messages -> audio_caption (edits caption FIRST, then deletes old comments)
        call_order: list[str] = []

        def _fake_edit(*args, **kwargs):
            call_order.append("edit")

        def _fake_del(*args, **kwargs):
            call_order.append("delete")
            return len(args[2])

        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            patch.object(
                post_manager, "delete_telegram_messages", side_effect=_fake_del
            ) as mock_del,
            patch.object(
                post_manager, "safe_edit_caption", side_effect=_fake_edit
            ) as mock_edit,
        ):
            res = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=_sample_record("messages", [20, 21]),
                tracklist_html="x" * 1100,
                full_caption_html="y",
                target_placement="audio_caption",
            )
            self.assertEqual(call_order, ["edit", "delete"])
            mock_del.assert_called_once_with("tok", "-100999", [20, 21])
            mock_edit.assert_called_once()
            self.assertEqual(res["deletedCommentCount"], 2)
            self.assertEqual(res["tracklistTarget"].placement, "audio_caption")

        # Update messages where edit fails -> sends new message
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            patch.object(
                post_manager, "safe_edit_text", side_effect=RuntimeError("deleted")
            ),
            patch.object(
                post_manager, "telegram_request", return_value={"message_id": 99}
            ),
        ):
            res2 = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=_sample_record("messages", [20]),
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                target_placement="messages",
            )
            self.assertEqual(res2["tracklistTarget"].message_ids, [99])

        # Migrate audio_caption -> messages (resolves reply_to_message_id & clears audio caption)
        cap_rec = _sample_record("audio_caption", [11])
        cap_rec.telegram_tracklist_target.chat_id = "-100123"  # type: ignore[union-attr]
        cap_rec.telegram_tracklist_target.reply_to_message_id = None  # type: ignore[union-attr]
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            patch.object(
                post_manager, "telegram_request", return_value={"message_id": 120}
            ) as mock_req,
            patch.object(post_manager, "safe_edit_caption") as mock_edit_cap,
        ):
            res3 = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=cap_rec,
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                header_html="<b>hdr</b>",
                target_placement="messages",
                reply_to_resolver=lambda ch, mid: (
                    77 if (ch, mid) == ("-100123", 11) else None
                ),
            )
            self.assertEqual(mock_req.call_args.args[2]["reply_to_message_id"], 77)
            mock_edit_cap.assert_called_once_with("tok", "-100123", 11, "")
            self.assertEqual(res3["tracklistTarget"].placement, "messages")
            self.assertEqual(res3["tracklistTarget"].reply_to_message_id, 77)

        # audio_caption -> messages fails clearly if forward reply ID is unknown
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            self.assertRaises(RuntimeError),
        ):
            post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=cap_rec,
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                target_placement="messages",
                reply_to_resolver=lambda _ch, _mid: None,
            )


class AudioStrategiesAndFfmpegTests(unittest.TestCase):
    def test_build_download_strategies_and_cookie_inspection(self) -> None:
        yt = strategies.build_download_strategies(
            "youtube", yt_ck="/tmp/yt.txt", eff_proxy="http://p:8080"
        )
        self.assertIsNone(yt[0]["cookies"])
        self.assertTrue(
            any(s["cookies"] == "/tmp/yt.txt" and s["use_proxy"] for s in yt)
        )

        mc = strategies.build_download_strategies(
            "mixcloud", mc_ck="/tmp/mc.txt", eff_proxy="http://p:8080"
        )
        self.assertEqual(len(mc), 4)
        self.assertEqual(
            len(strategies.build_download_strategies("bbc", eff_proxy="http://p:8080")),
            2,
        )
        self.assertEqual(
            strategies.build_download_strategies("soundcloud")[0]["label"], "soundcloud"
        )

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cookies.txt"
            p.write_text(
                "# Netscape\n"
                "short\n"
                "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t999\tSAPISID\tval\n"
                ".example.com\tTRUE\t/\tFALSE\t999\tfoo\tbar\n",
                encoding="utf-8",
            )
            info = strategies.inspect_youtube_cookies_file(p)
            self.assertEqual(
                info, {"total_rows": 2, "youtube_rows": 1, "has_auth_cookies": True}
            )

            missing = strategies.inspect_youtube_cookies_file(Path(tmp) / "missing.txt")
            self.assertEqual(missing["total_rows"], 0)

            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            yt_bin = bin_dir / "yt-dlp"
            yt_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            yt_bin.chmod(0o755)
            self.assertEqual(strategies.find_yt_dlp_cmd(Path(tmp)), [str(yt_bin)])

        with patch("shutil.which", return_value="/usr/local/bin/yt-dlp"):
            self.assertEqual(
                strategies.find_yt_dlp_cmd(Path("/nonexistent")),
                ["/usr/local/bin/yt-dlp"],
            )
        with patch("shutil.which", return_value=None):
            self.assertEqual(
                strategies.find_yt_dlp_cmd(Path("/nonexistent"))[1:], ["-m", "yt_dlp"]
            )

    def test_ffmpeg_tools_helpers(self) -> None:
        self.assertEqual(
            ffmpeg_tools.select_bitrate_kbps(3600, allow_large_mtproto=True), 320
        )
        self.assertEqual(
            ffmpeg_tools.select_bitrate_kbps(3600, allow_large_mtproto=False), 96
        )
        self.assertEqual(
            ffmpeg_tools.select_bitrate_kbps(999999, allow_large_mtproto=False), 24
        )

        lines: list[str] = []
        ffmpeg_tools.run_cmd(
            ["python3", "-c", "print('hello')"],
            timeout_s=10,
            on_stdout_line=lines.append,
        )
        self.assertEqual(lines, ["hello"])
        with self.assertRaises(RuntimeError):
            ffmpeg_tools.run_cmd(
                ["python3", "-c", "import sys; sys.exit(2)"], timeout_s=10
            )

        with patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="123.4\n"),
        ):
            self.assertEqual(ffmpeg_tools.probe_duration_seconds(Path("a.mp3")), 123)
        with patch("subprocess.run", side_effect=OSError("no ffprobe")):
            self.assertEqual(ffmpeg_tools.probe_duration_seconds(Path("a.mp3")), 3600)

        with self.assertRaises(ValueError):
            ffmpeg_tools.load_artwork_bytes("")
        with self.assertRaises(ValueError):
            ffmpeg_tools.load_artwork_bytes("http://127.0.0.1/art.png")

        b64 = base64.b64encode(b"\x89PNG" + b"0" * 64).decode("ascii")
        raw = ffmpeg_tools.load_artwork_bytes(f"data:image/png;base64,{b64}")
        self.assertGreaterEqual(len(raw), 68)

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                ffmpeg_tools.prepare_artwork_files("", "s1", Path(tmp)), (None, None)
            )
            with patch.object(ffmpeg_tools, "run_cmd") as mock_cmd:
                c, t = ffmpeg_tools.prepare_artwork_files(
                    f"data:image/png;base64,{b64}", "s1", Path(tmp)
                )
                self.assertEqual(mock_cmd.call_count, 2)
                self.assertIsNone(c)  # fake run_cmd did not write output files
                self.assertIsNone(t)


if __name__ == "__main__":
    unittest.main()
