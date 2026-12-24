"""Unit tests for pure parsers in :mod:`backend.modules.catalog`."""

from __future__ import annotations

import unittest

from backend.core import TrackItem, TracklistSummary
from backend.modules.catalog import (
    BeautifulSoup,
    assert_safe_tracklist_url,
    format_cue_seconds,
    is_anti_bot_response,
    matches_genre_filter,
    merge_summary_lists,
    normalize_mixcloud_url,
    parse_cue_text_to_seconds,
    parse_rss_tracklists_xml,
    parse_tracklist_details_html,
    sanitize_tracklist_cues,
    validate_proxy_url,
)


class ParsingTests(unittest.TestCase):
    """Verify URL, proxy, cue, Mixcloud, RSS, genre filter, and merge logic."""

    def test_cue_formatting_parsing_and_sanitization(self) -> None:
        self.assertEqual(format_cue_seconds(3750), "1:02:30")
        self.assertEqual(parse_cue_text_to_seconds("[04:15]"), 255)
        self.assertIsNone(parse_cue_text_to_seconds("04:99"))

        cleaned = sanitize_tracklist_cues(
            [
                TrackItem(
                    position="01", cue_seconds=0, cue_formatted="00:00", title="T1"
                ),
                TrackItem(
                    position="02", cue_seconds=0, cue_formatted="00:00", title="T2"
                ),
                TrackItem(position="03", cue_seconds=310, cue_formatted="", title="T3"),
            ]
        )
        self.assertEqual([t.cue_formatted for t in cleaned], ["00:00", "", "05:10"])

    def test_mixcloud_normalization(self) -> None:
        self.assertEqual(
            normalize_mixcloud_url(
                "https://www.mixcloud.com/widget/iframe/?hide_cover=1&amp;feed=%2FAddictiveSounds%2Fep-856%2F"
            ),
            "https://www.mixcloud.com/AddictiveSounds/ep-856/",
        )
        self.assertEqual(
            normalize_mixcloud_url(
                r"https:\/\/player-widget.mixcloud.com\/widget\/iframe\/?feed=https%3A%2F%2Fwww.mixcloud.com%2FDJ%2Fshow%2F"
            ),
            "https://www.mixcloud.com/DJ/show/",
        )
        self.assertIsNone(
            normalize_mixcloud_url("https://www.mixcloud.com/discover/trance/")
        )
        self.assertIsNone(
            normalize_mixcloud_url("https://www.mixcloud.com/DJ/uploads/")
        )

    def test_url_proxy_and_antibot_helpers(self) -> None:
        self.assertIn(
            "1001tracklists.com",
            assert_safe_tracklist_url(
                "https://www.1001tracklists.com/tracklist/abc/s.html"
            ),
        )
        with self.assertRaises(ValueError):
            assert_safe_tracklist_url("https://evil.example.com/tracklist/abc/s.html")

        self.assertEqual(
            validate_proxy_url("http://u:p@100.88.12.4:8888"),
            "http://u:p@100.88.12.4:8888",
        )
        with self.assertRaises(ValueError):
            validate_proxy_url("http://127.0.0.1:8080")

        self.assertTrue(is_anti_bot_response(403, ""))
        self.assertTrue(is_anti_bot_response(200, "limited due to overuse"))
        self.assertFalse(is_anti_bot_response(200, "<html>Normal tracklist</html>"))

    def test_rss_genre_filter_and_summary_merge(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Solomun - Live @ Ibiza 2026-08-10</title>
            <link>https://www.1001tracklists.com/tracklist/sol123/solomun-live.html</link>
            <description>20 Tracks, 3 ID's, 1:58:20, Melodic House &amp; Techno</description>
          </item>
        </channel></rss>
        """
        items = parse_rss_tracklists_xml(xml)
        self.assertEqual(len(items), 1)
        self.assertTrue(matches_genre_filter(items[0], "melodic-house-techno"))
        self.assertFalse(matches_genre_filter(items[0], "trance"))

        known = TracklistSummary(
            id="sol123",
            url=items[0].url,
            title=items[0].title,
            platforms=["soundcloud"],
            has_downloadable_source=True,
            audio_status="available",
        )
        merged = merge_summary_lists([known], items)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].audio_status, "available")
        self.assertEqual(merged[0].platforms, ["soundcloud"])

    @unittest.skipIf(BeautifulSoup is None, "beautifulsoup4 not installed in container")
    def test_parse_tracklist_details_html(self) -> None:
        html = """
        <html><head>
          <meta property="og:title" content="Test Artist - Test Set 2026-12-15" />
          <link rel="canonical" href="https://www.1001tracklists.com/tracklist/t123/test-set.html" />
        </head><body>
          <div class="tlpItem" id="tlp0">
            <span id="tlp0_tracknumber_value">01</span>
            <span class="cueValueField">04:15</span>
            <meta itemprop="name" content="Artist - Sample Track" />
          </div>
          <iframe src="https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/tracks/12345"></iframe>
        </body></html>
        """
        details = parse_tracklist_details_html(
            html, "https://www.1001tracklists.com/tracklist/t123/test-set.html"
        )
        self.assertEqual(details.id, "t123")
        self.assertEqual(details.tracks[0].cue_formatted, "04:15")


if __name__ == "__main__":
    unittest.main()
