"""Unit tests for backend.modules.audio.download.bbc and backend.modules.pipeline.helpers."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.core import TrackItem, TracklistSummary
from backend.modules.audio.download import bbc as bbc_mod
from backend.modules.pipeline.helpers import (
    build_custom_media_source,
    build_last_added_chronological_batch,
    compute_cue_status,
)


class BbcDownloadTests(unittest.TestCase):
    def test_normalize_bbc_url(self) -> None:
        self.assertEqual(
            bbc_mod.normalize_bbc_url(
                "https://www.bbc.co.uk/iplayer/episode/m0012345/show"
            ),
            ("https://www.bbc.co.uk/programmes/m0012345", "m0012345"),
        )
        self.assertEqual(
            bbc_mod.normalize_bbc_url("https://example.com/foo"),
            ("https://example.com/foo", None),
        )

    def test_bbc_fetch_json_proxy_status_and_invalid_json(self) -> None:
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = json.dumps({"ok": True}).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False

        fake_opener = MagicMock()
        fake_opener.open.return_value = resp
        with patch.object(
            bbc_mod.urllib.request, "build_opener", return_value=fake_opener
        ):
            self.assertEqual(
                bbc_mod.bbc_fetch_json(
                    "https://www.bbc.co.uk/x.json", proxy_url="http://p:8080"
                ),
                {"ok": True},
            )

        resp.status = 500
        with patch.object(
            bbc_mod.urllib.request, "build_opener", return_value=fake_opener
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                bbc_mod.bbc_fetch_json("https://www.bbc.co.uk/x.json")

        resp.status = 200
        resp.read.return_value = b"[]"
        with patch.object(
            bbc_mod.urllib.request, "build_opener", return_value=fake_opener
        ):
            with self.assertRaisesRegex(RuntimeError, "JSON"):
                bbc_mod.bbc_fetch_json("https://www.bbc.co.uk/x.json")

    def test_resolve_bbc_audio_stream_errors_and_formats(self) -> None:
        with self.assertRaisesRegex(ValueError, "BBC PID"):
            bbc_mod.resolve_bbc_audio_stream("bad")

        with patch.object(bbc_mod, "bbc_fetch_json", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "vpid"):
                bbc_mod.resolve_bbc_audio_stream("m0012345")

        # Geolocation error from HTTP 403 and explicit geolocation result
        err_403 = urllib.error.HTTPError("https://bbc", 403, "Forbidden", {}, None)
        self.addCleanup(err_403.close)
        with patch.object(
            bbc_mod,
            "bbc_fetch_json",
            side_effect=[
                {"allAvailableVersions": [{"pid": "v0001"}]},
                err_403,
                {"result": "geolocation"},
                err_403,
                err_403,
            ],
        ):
            with self.assertRaisesRegex(RuntimeError, "geolocation"):
                bbc_mod.resolve_bbc_audio_stream("m0012345")

        # Non-geo errors raise generic message
        with (
            patch.object(
                bbc_mod,
                "bbc_fetch_json",
                side_effect=[
                    {"versions": [{"pid": "v0002"}]},
                    {"result": "not_found"},
                    RuntimeError("timeout"),
                    {"media": "bad"},
                    {"media": []},
                ],
            ),
            self.assertRaisesRegex(RuntimeError, "не вернул аудиопотоков"),
        ):
            bbc_mod.resolve_bbc_audio_stream("m0012345")

        # Candidate selection prefers direct https > hls > dash, filters video, handles bad bitrate/m4a/ogg
        def _fake_ms(url: str, proxy_url: str = "") -> dict:
            if url.endswith("/playlist.json"):
                return {"defaultAvailableVersion": {"pid": "v0003"}}
            if "/audio-nondrm-download/" in url:
                return {
                    "media": [
                        "skip",
                        {
                            "kind": "video",
                            "type": "video/mp4",
                            "connection": [{"href": "https://cdn.bbc.co.uk/v.mp4"}],
                        },
                        {
                            "kind": "audio",
                            "type": "audio/mp4",
                            "bitrate": "bad",
                            "connection": [
                                "skip",
                                {"href": "http://127.0.0.1/bad.mp3"},
                                {
                                    "href": "https://cdn.bbc.co.uk/a.m3u8",
                                    "transferFormat": "hls",
                                },
                            ],
                        },
                        {
                            "kind": "audio",
                            "type": "application/dash+xml",
                            "bitrate": "128",
                            "connection": [
                                {
                                    "href": "https://cdn.bbc.co.uk/a.mpd",
                                    "transferFormat": "dash",
                                }
                            ],
                        },
                        {
                            "kind": "audio",
                            "type": "audio/ogg",
                            "bitrate": "160",
                            "connection": [
                                {
                                    "href": "http://cdn.bbc.co.uk/a.ogg",
                                    "transferFormat": "plain",
                                }
                            ],
                        },
                        {
                            "kind": "audio",
                            "type": "audio/mp4",
                            "bitrate": "192",
                            "connection": [
                                {
                                    "href": "https://cdn.bbc.co.uk/a.m4a",
                                    "transferFormat": "plain",
                                }
                            ],
                        },
                    ]
                }
            return {"media": []}

        with patch.object(bbc_mod, "bbc_fetch_json", side_effect=_fake_ms):
            best = bbc_mod.resolve_bbc_audio_stream("m0012345")
        self.assertEqual(
            (best["kind"], best["ext"], best["bitrate"]), ("direct", "m4a", 192)
        )

    def test_download_bbc_stream_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.m4a"
            stages: list[tuple[str, str]] = []

            with patch.object(bbc_mod, "download_direct_audio_stream") as mock_direct:
                bbc_mod.download_bbc_stream_fallback(
                    {"url": "https://cdn.bbc.co.uk/a.m4a", "kind": "direct"},
                    dest,
                    "BBC",
                    proxy_url="http://p:8080",
                    on_stage=lambda s, m: stages.append((s, m)),
                )
            mock_direct.assert_called_once()

            def _write_big(args, timeout_s=300):
                self.assertIn("-http_proxy", args)
                self.assertIn("aac_adtstoasc", args)
                dest.write_bytes(b"0" * (70 * 1024))

            with patch.object(bbc_mod, "run_cmd", side_effect=_write_big):
                bbc_mod.download_bbc_stream_fallback(
                    {"url": "https://cdn.bbc.co.uk/a.m3u8", "kind": "hls"},
                    dest,
                    "BBC",
                    proxy_url="http://p:8080",
                    on_stage=lambda s, m: stages.append((s, m)),
                )
            self.assertTrue(any(s == "downloading" for s, _ in stages))

            dest.write_bytes(b"tiny")
            with patch.object(bbc_mod, "run_cmd"):
                with self.assertRaisesRegex(RuntimeError, "слишком мал"):
                    bbc_mod.download_bbc_stream_fallback(
                        {"url": "https://cdn.bbc.co.uk/a.mpd", "kind": "dash"},
                        dest,
                        "BBC",
                    )


class PipelineHelpersTests(unittest.TestCase):
    def test_build_custom_media_source_all_platforms(self) -> None:
        cases = [
            ("https://soundcloud.com/dj/mix", "soundcloud"),
            ("https://podcasts.apple.com/us/podcast/x/id1", "apple"),
            ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
            ("https://hearthis.at/dj/mix/", "hearthis"),
            ("https://www.mixcloud.com/dj/mix/", "mixcloud"),
            ("https://www.bbc.co.uk/sounds/play/m0012345", "bbc"),
            ("https://cdn.example.com/set.mp3", "direct"),
        ]
        for url, expected in cases:
            ms = build_custom_media_source(url)
            self.assertEqual(ms.platform, expected)
            self.assertTrue(ms.downloadable)
        bbc_ms = build_custom_media_source("https://www.bbc.co.uk/sounds/play/m0012345")
        self.assertEqual(bbc_ms.url, "https://www.bbc.co.uk/programmes/m0012345")

    def test_compute_cue_status(self) -> None:
        self.assertEqual(compute_cue_status([]), "none")
        self.assertEqual(
            compute_cue_status(
                [
                    TrackItem(
                        position="1", cue_seconds=0, cue_formatted="00:00", title="A"
                    )
                ]
            ),
            "none",
        )
        partial = [
            TrackItem(position="1", cue_seconds=0, cue_formatted="00:00", title="A"),
            TrackItem(position="2", cue_seconds=60, cue_formatted="01:00", title="B"),
            TrackItem(position="3", cue_seconds=None, cue_formatted="", title="C"),
            TrackItem(position="4", cue_seconds=None, cue_formatted="", title="D"),
        ]
        self.assertEqual(compute_cue_status(partial), "partial")
        complete = [
            TrackItem(position="1", cue_seconds=0, cue_formatted="00:00", title="A"),
            TrackItem(position="2", cue_seconds=60, cue_formatted="01:00", title="B"),
        ]
        self.assertEqual(compute_cue_status(complete), "complete")

    def test_build_last_added_chronological_batch(self) -> None:
        items = [
            TracklistSummary(
                id=i,
                url=f"https://www.1001tracklists.com/tracklist/{i}/x.html",
                title=i,
            )
            for i in ("", "10", "9", "8", "7")
        ]
        self.assertEqual(build_last_added_chronological_batch([], lambda _: False), [])
        self.assertEqual(
            build_last_added_chronological_batch(items, lambda _: False, max_enqueue=0),
            [],
        )
        # Cursor stops scan and reverses
        batch = build_last_added_chronological_batch(
            items, lambda _: False, cursor_ids={"8"}, max_enqueue=5
        )
        self.assertEqual([x.id for x in batch], ["9", "10"])
        # Seen stops scan when cursor exists, skips when no cursor
        batch_seen_cursor = build_last_added_chronological_batch(
            items, lambda x: x.id == "9", cursor_ids={"7"}, max_enqueue=5
        )
        self.assertEqual([x.id for x in batch_seen_cursor], ["10"])
        batch_seen_no_cursor = build_last_added_chronological_batch(
            items, lambda x: x.id == "9", max_enqueue=2
        )
        self.assertEqual([x.id for x in batch_seen_no_cursor], ["8", "10"])


if __name__ == "__main__":
    unittest.main()
