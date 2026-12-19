"""Unit tests for :mod:`worker.media` and :mod:`worker.telegram`."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from worker.media import (
    build_download_strategies,
    normalize_bbc_url,
    resolve_bbc_audio_stream,
    resolve_safe_download_path,
    select_bitrate_kbps,
    validate_external_media_url,
)
from worker.models import AppSettings, TrackItem
from worker.telegram import (
    build_telegram_post_texts,
    compact_tracks_text,
    format_network_error,
    split_telegram_chunks,
)


class MediaTests(unittest.TestCase):
    """Verify media URL validation, BBC resolver, download strategies, and bitrate sizing."""

    def test_bbc_url_and_stream_resolution(self) -> None:
        url, pid = normalize_bbc_url("https://www.bbc.co.uk/sounds/play/m0035frv?partner=1001")
        self.assertEqual(url, "https://www.bbc.co.uk/programmes/m0035frv")
        self.assertEqual(pid, "m0035frv")
        self.assertEqual(validate_external_media_url(url), url)

        def fake_fetch(target: str, proxy_url: str = "", timeout_s: float = 20.0) -> dict:
            if target.endswith("/playlist.json"):
                return {"defaultAvailableVersion": {"pid": "v0001234"}}
            if "/audio-nondrm-download/" in target:
                return {
                    "media": [
                        {
                            "kind": "audio",
                            "type": "audio/mpeg",
                            "bitrate": "320",
                            "connection": [{"href": "https://cdn.bbc.co.uk/high.mp3", "transferFormat": "plain"}],
                        }
                    ]
                }
            return {"media": []}

        with patch("worker.media.bbc.bbc_fetch_json", side_effect=fake_fetch):
            resolved = resolve_bbc_audio_stream("m0035frv")
        self.assertEqual(resolved["kind"], "direct")
        self.assertEqual(resolved["bitrate"], 320)

    def test_strategies_no_cookies_first_and_bitrate_ladder(self) -> None:
        yt_strats = build_download_strategies("youtube", yt_ck="/tmp/yt.txt", eff_proxy="http://p.example:8080")
        first_ck = next(i for i, s in enumerate(yt_strats) if s["cookies"] is not None)
        self.assertGreaterEqual(first_ck, 4)
        self.assertGreaterEqual(select_bitrate_kbps(3600, allow_large_mtproto=True), 256)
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
            TrackItem(position="01", cue_seconds=0, cue_formatted="00:00", title="Intro - Original Mix"),
            TrackItem(position="02", cue_seconds=255, cue_formatted="04:15", title="Artist - Track & Bass"),
            TrackItem(position="03", cue_seconds=3750, cue_formatted="1:02:30", title="Closer"),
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
        formatted = format_network_error(err, "https://api.telegram.org/bot<token>/sendMessage")
        self.assertIn("RuntimeError: timeout", formatted)
        self.assertIn("sendMessage", formatted)


if __name__ == "__main__":
    unittest.main()
