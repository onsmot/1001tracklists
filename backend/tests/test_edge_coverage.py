"""Targeted edge-case unit tests covering remaining branches across storage, parsing, API state, and audio helpers."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.api.state import SetCastServerState, parse_tracks_from_payload
from backend.core import (
    TracklistDetails,
    hash_password,
    mask_secret,
    normalize_chat_key,
)
from backend.modules.audio.download import ffmpeg_tools, security
from backend.modules.audio.search import base as search_base
from backend.modules.catalog.parsing import cues, mixcloud, url_utils
from backend.modules.pipeline import JobRunner
from backend.storage import LocalStore


class CacheRepoEdgeTests(unittest.TestCase):
    def test_forward_polling_and_bad_cue_json_and_empty_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                self.assertIsNone(store.get_telegram_forward(-1001, 999))

                # resolve_telegram_forward returns immediately when found on 2nd poll
                with (
                    patch.object(
                        store.cache_repo,
                        "get_telegram_forward",
                        side_effect=[None, (-100555, 77)],
                    ),
                    patch("backend.storage.cache_repo.time.sleep") as mock_sleep,
                ):
                    self.assertEqual(
                        store.resolve_telegram_forward(-1001, 1, timeout_s=5.0),
                        (-100555, 77),
                    )
                    mock_sleep.assert_called_once()

                # resolve_telegram_forward returns None when deadline expires
                with (
                    patch.object(
                        store.cache_repo, "get_telegram_forward", return_value=None
                    ),
                    patch(
                        "backend.storage.cache_repo.time.monotonic",
                        side_effect=[0.0, 10.0],
                    ),
                ):
                    self.assertIsNone(
                        store.resolve_telegram_forward(-1001, 1, timeout_s=1.0)
                    )

                # Corrupt cue_points JSON falls back to empty tracks list
                store.ctx.conn.execute(
                    "INSERT INTO cue_points (tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by) "
                    "VALUES (?, ?, 'manual', 'ui', NULL, '2026-01-01T00:00:00Z', 'admin')",
                    ("bad_json", "{not-json"),
                )
                store.ctx.conn.commit()
                cp = store.get_cue_points("bad_json")
                self.assertIsNotNone(cp)
                self.assertEqual(cp["tracks"], [])  # type: ignore[index]

                # Empty tracklist id guards
                empty = TracklistDetails(
                    id="", url="", title="", performer="", set_title=""
                )
                store.save_tracklist_details(empty)
                self.assertIsNone(store.get_cached_tracklist_details("   "))
            finally:
                store.close()


class CoreUtilsEdgeTests(unittest.TestCase):
    def test_normalize_chat_key_and_mask_secret(self) -> None:
        self.assertEqual(normalize_chat_key("-10012345"), "12345")
        self.assertEqual(normalize_chat_key("-98765"), "98765")
        self.assertEqual(normalize_chat_key("@MyChannel"), "mychannel")
        self.assertEqual(normalize_chat_key("PlainName"), "plainname")
        self.assertEqual(mask_secret("   "), "")
        self.assertEqual(mask_secret("short"), "••••••")
        self.assertEqual(mask_secret("1234567890"), "123••••••890")


class ParsingEdgeTests(unittest.TestCase):
    def test_mixcloud_url_normalization_edges(self) -> None:
        self.assertIsNone(mixcloud.normalize_mixcloud_url(""))
        self.assertIsNone(mixcloud.normalize_mixcloud_url("   "))
        self.assertIsNone(mixcloud.normalize_mixcloud_url("https://example.com/a/b"))
        self.assertIsNone(
            mixcloud.normalize_mixcloud_url("https://fakemixcloud.com/a/b")
        )
        self.assertIsNone(
            mixcloud.normalize_mixcloud_url(
                "https://player-widget.mixcloud.com/widget/iframe/"
            )
        )
        self.assertIsNone(
            mixcloud.normalize_mixcloud_url("https://www.mixcloud.com/user/bad$show/")
        )
        self.assertEqual(
            mixcloud.normalize_mixcloud_url("//www.mixcloud.com/dj/show/"),
            "https://www.mixcloud.com/dj/show/",
        )
        self.assertEqual(
            mixcloud.normalize_mixcloud_url("/dj/show/"),
            "https://www.mixcloud.com/dj/show/",
        )
        self.assertEqual(
            mixcloud.normalize_mixcloud_url(
                "https://player-widget.mixcloud.com/widget/iframe/?feed=dj%2Fshow%2F"
            ),
            "https://www.mixcloud.com/dj/show/",
        )
        with patch.object(
            mixcloud.urllib.parse, "urlsplit", side_effect=ValueError("bad")
        ):
            self.assertIsNone(
                mixcloud.normalize_mixcloud_url("https://www.mixcloud.com/dj/show/")
            )

    def test_cues_edge_cases(self) -> None:
        self.assertIsNone(cues.parse_cue_text_to_seconds("[]"))
        self.assertEqual(cues.parse_cue_text_to_seconds("185"), 185)
        self.assertIsNone(cues.parse_cue_text_to_seconds("not-a-time"))
        self.assertEqual(cues.parse_cue_text_to_seconds("1:05:30"), 3930)
        self.assertIsNone(cues.parse_cue_text_to_seconds("1:65:10"))
        self.assertIsNone(cues.parse_cue_text_to_seconds("1:10:60"))

    def test_url_utils_edge_cases(self) -> None:
        self.assertEqual(
            url_utils.normalize_artwork_url("/images/art.jpg"),
            "https://www.1001tracklists.com/images/art.jpg",
        )
        self.assertEqual(
            url_utils.normalize_artwork_url("https://cdn.example/a.jpg"),
            "https://cdn.example/a.jpg",
        )

        with self.assertRaises(ValueError):
            url_utils.assert_safe_tracklist_url(
                "ftp://1001tracklists.com/tracklist/a/b.html"
            )
        with patch.object(
            url_utils.urllib.parse, "urlsplit", side_effect=ValueError("bad")
        ):
            with self.assertRaises(ValueError):
                url_utils.assert_safe_tracklist_url(
                    "https://1001tracklists.com/tracklist/a/b.html"
                )

        self.assertEqual(
            url_utils.split_performer_and_title("Solo Set 2026-01-01"),
            ("Various Artists", "Solo Set"),
        )
        self.assertEqual(
            url_utils.split_performer_and_title("Carista @ The Lot Radio 2026-12-20"),
            ("Carista", "The Lot Radio"),
        )
        self.assertEqual(
            url_utils.split_performer_and_title("Solomun Live @ Pacha Ibiza 2026-08-10"),
            ("Solomun", "Pacha Ibiza"),
        )
        self.assertEqual(
            url_utils.split_performer_and_title("Live @ Club Space 2026-01-01"),
            ("Various Artists", "Live @ Club Space"),
        )
        self.assertEqual(
            url_utils.split_performer_and_title("Artist - Live @ Club Space 2026-01-01"),
            ("Artist", "Live @ Club Space"),
        )
        self.assertFalse(
            url_utils.is_tailscale_cgnat_host("http://[fd7a:115c:a1e0::1]:8080")
        )
        self.assertFalse(url_utils.is_tailscale_cgnat_host("http://not-an-ip:8080"))

        self.assertEqual(url_utils.validate_proxy_url("   "), "")
        with self.assertRaises(ValueError):
            url_utils.validate_proxy_url("socks5://1.2.3.4:1080")
        with self.assertRaises(ValueError):
            url_utils.validate_proxy_url("http://:8080")
        with patch.object(
            url_utils.urllib.parse, "urlsplit", side_effect=ValueError("bad")
        ):
            with self.assertRaises(ValueError):
                url_utils.validate_proxy_url("http://1.2.3.4:8080")
        with patch.object(
            url_utils.urllib.parse, "urlsplit", side_effect=ValueError("bad")
        ):
            self.assertEqual(
                url_utils.mask_proxy_url("http://u:p@1.2.3.4:8080"), "configured"
            )

        self.assertEqual(
            url_utils.describe_anti_bot_reason(
                200, "Please wait, you will be forwarded"
            ),
            "HTTP 200, JS forward check",
        )


class ApiStateEdgeTests(unittest.TestCase):
    def test_auth_bearer_telegram_status_and_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                scraper.proxy_url = ""
                runner = JobRunner(store, scraper)
                state = SetCastServerState(
                    store=store,
                    scraper=scraper,
                    runner=runner,
                    dist_dir=Path(tmp),
                    wake_event=threading.Event(),
                )

                # Default position assignment in parse_tracks_from_payload
                parsed = parse_tracks_from_payload([{"title": "Intro"}])
                self.assertEqual(parsed[0].position, "01")

                # Auth modes: setup -> password
                self.assertEqual(state.auth_mode(), "setup")
                self.assertFalse(state.verify_admin_password(""))
                store.set_admin_password_hash(hash_password("secret123"))
                self.assertEqual(state.auth_mode(), "password")
                self.assertTrue(state.verify_admin_password("secret123"))
                self.assertFalse(state.verify_admin_password("wrong"))

                # Bearer verification (empty, valid session, invalid)
                self.assertEqual(state.verify_bearer("Bearer   "), (False, ""))
                state.admin_secret = "adm-sec"
                self.assertEqual(
                    state.verify_bearer("Bearer adm-sec"), (True, "adm-sec")
                )
                self.assertEqual(state.verify_bearer("Bearer nope"), (False, ""))

                # Unconfigured Telegram status
                with patch.object(
                    store, "get_telegram_credentials", return_value=("", "")
                ):
                    self.assertFalse(state.get_telegram_status()["configured"])

                # Webhook info with last_error_message, cache hit, webhook error, connection error
                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("tok", "-100123"),
                    ),
                    patch(
                        "backend.api.state.telegram_request",
                        side_effect=[
                            {"username": "bot"},
                            {"id": -100123, "title": "Chan", "linked_chat_id": -100999},
                            {
                                "url": "https://x/wh",
                                "pending_update_count": 2,
                                "last_error_message": "502",
                            },
                        ],
                    ),
                ):
                    st = state.get_telegram_status(force=True)
                    self.assertEqual(st["webhookLastError"], "502")
                    # Cache hit path
                    self.assertEqual(
                        state.get_telegram_status(force=False)["linkedChatId"],
                        "-100999",
                    )

                # Authorization checks for admin_chat_id, user_id, linked chat, unauthorized
                with patch.object(
                    store, "get_telegram_credentials", return_value=("tok", "-100123")
                ):
                    state.admin_chat_id = "111, 222"
                    self.assertTrue(state.is_authorized_tg_chat(111))
                    self.assertTrue(state.is_authorized_tg_chat(999, user_id=222))
                    self.assertTrue(state.is_authorized_tg_chat(-100999))
                    self.assertFalse(state.is_authorized_tg_chat(888, user_id=777))

                # Webhook info fetch failure + full getMe/getChat failure
                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("tok", "-100123"),
                    ),
                    patch(
                        "backend.api.state.telegram_request",
                        side_effect=[
                            {"username": "bot"},
                            {"id": -100123, "title": "Chan"},
                            RuntimeError("wh err"),
                        ],
                    ),
                ):
                    self.assertEqual(
                        state.get_telegram_status(force=True)["channelTitle"], "Chan"
                    )

                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("tok", "-100123"),
                    ),
                    patch(
                        "backend.api.state.telegram_request",
                        side_effect=RuntimeError("offline"),
                    ),
                ):
                    self.assertEqual(
                        state.get_telegram_status(force=True)["connectionError"],
                        "offline",
                    )
            finally:
                store.close()


class AudioHelpersEdgeTests(unittest.TestCase):
    def test_security_validation_edges(self) -> None:
        with self.assertRaises(ValueError):
            security.validate_external_media_url("ftp://soundcloud.com/a/b")
        with self.assertRaises(ValueError):
            security.validate_external_media_url("https://unknown.example/page")
        with self.assertRaises(ValueError):
            security.sanitize_job_file_id("!!!")
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            base = Path(tmp)
            outside = Path(out) / "file.mp3"
            outside.write_bytes(b"secret")
            link = base / "file.mp3"
            link.symlink_to(outside)
            with self.assertRaises(ValueError):
                security.resolve_safe_download_path(base, "file.mp3")
        self.assertIsNone(security.is_safe_http_url("ftp://example.com/a.jpg"))
        self.assertIsNone(security.is_safe_http_url("http://[bad/a.jpg"))

    def test_ffmpeg_tools_edges(self) -> None:
        # Timeout kills running command and closes pipes
        with self.assertRaises(TimeoutError):
            ffmpeg_tools.run_cmd(
                [
                    sys.executable,
                    "-c",
                    "import time; print('tick', flush=True); time.sleep(0.3); print('tock', flush=True)",
                ],
                timeout_s=0.05,  # type: ignore[arg-type]
            )

        # >30 stdout lines trigger tail_lines rolling window
        lines: list[str] = []
        ffmpeg_tools.run_cmd(
            [sys.executable, "-c", "print('\\n'.join(f'line{i}' for i in range(35)))"],
            timeout_s=10,
            on_stdout_line=lines.append,
        )
        self.assertEqual(len(lines), 35)

        # Oversized / tiny base64 artwork rejected
        tiny_b64 = base64.b64encode(b"tiny").decode("ascii")
        with self.assertRaises(ValueError):
            ffmpeg_tools.load_artwork_bytes(f"data:image/png;base64,{tiny_b64}")

        # Remote HTTP artwork success, non-2xx error, and size error
        class _Resp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        good_img = b"\xff\xd8\xff\xe0" + b"a" * 64
        with patch.object(
            ffmpeg_tools.urllib.request, "urlopen", return_value=_Resp(200, good_img)
        ):
            self.assertEqual(
                ffmpeg_tools.load_artwork_bytes("https://cdn.example/cover.jpg"),
                good_img,
            )
        with patch.object(
            ffmpeg_tools.urllib.request, "urlopen", return_value=_Resp(404, b"")
        ):
            with self.assertRaises(RuntimeError):
                ffmpeg_tools.load_artwork_bytes("https://cdn.example/missing.jpg")
        with patch.object(
            ffmpeg_tools.urllib.request, "urlopen", return_value=_Resp(200, b"short")
        ):
            with self.assertRaises(ValueError):
                ffmpeg_tools.load_artwork_bytes("https://cdn.example/tiny.jpg")

        # prepare_artwork_files returns (None, None) on failure and handles unlink OSError
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            raw_art = dl_dir / "job1_raw_art"
            raw_art.write_bytes(b"leftover")
            with (
                patch.object(
                    ffmpeg_tools, "load_artwork_bytes", side_effect=RuntimeError("boom")
                ),
                patch.object(Path, "unlink", side_effect=OSError("locked")),
            ):
                self.assertEqual(
                    ffmpeg_tools.prepare_artwork_files(
                        "https://cdn.example/a.jpg", "job1", dl_dir
                    ),
                    (None, None),
                )

    def test_search_base_edges(self) -> None:
        self.assertIsNone(search_base.parse_duration_text_to_seconds(None))
        self.assertIsNone(search_base.parse_duration_text_to_seconds("   "))
        self.assertEqual(search_base.parse_duration_text_to_seconds("1:02:03"), 3723)
        self.assertEqual(search_base.parse_duration_text_to_seconds("45:30"), 2730)
        self.assertIsNone(search_base.parse_duration_text_to_seconds("bad:dur"))
        self.assertEqual(search_base._dedupe_words("echo echo test"), "echo test")

        # Scoring edge cases
        self.assertEqual(search_base.score_audio_candidate("the and", "Any Title"), 0.0)
        self.assertEqual(search_base.score_audio_candidate("solomun", "the and"), 0.0)
        exact = search_base.score_audio_candidate(
            "solomun live",
            "Solomun Live 2026-05-01",
            target_date="2026-05-01",
            target_duration_s=3600,
            candidate_duration_s=2700,
        )
        self.assertGreater(exact, 90.0)
        long_bonus = search_base.score_audio_candidate(
            "solomun", "Solomun", candidate_duration_s=2400
        )
        short_pen = search_base.score_audio_candidate(
            "solomun", "Solomun", candidate_duration_s=180
        )
        self.assertGreater(long_bonus, short_pen)

        # fetch_json with 200 and non-2xx
        class _Resp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: object) -> bool:
                return False

        opener = MagicMock()
        opener.open.return_value = _Resp(200, json.dumps({"ok": True}).encode("utf-8"))
        with patch.object(
            search_base.urllib.request, "build_opener", return_value=opener
        ):
            self.assertEqual(
                search_base.fetch_json(
                    "https://api.example/x", proxy_url="http://p:8080"
                ),
                {"ok": True},
            )

        opener.open.return_value = _Resp(503, b"")
        with patch.object(
            search_base.urllib.request, "build_opener", return_value=opener
        ):
            self.assertIsNone(search_base.fetch_json("https://api.example/x"))


if __name__ == "__main__":
    unittest.main()
