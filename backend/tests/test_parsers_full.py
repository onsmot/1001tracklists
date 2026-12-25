"""Comprehensive unit tests for listing_parser and details_parser."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.core import TracklistSummary
from backend.modules.catalog.parsing import (
    details_parser,
    listing_parser,
)


class ListingParserPureTests(unittest.TestCase):
    def test_detect_platforms_from_classes(self) -> None:
        html = (
            '<i class="fa-soundcloud"></i><i class="fa-apple"></i>'
            '<i class="fa-youtube"></i><i class="fa-hearthis"></i>'
            '<i class="fa-mixcloud"></i><i class="fa-spotify"></i>'
            "https://www.bbc.co.uk/sounds/play/m0012345"
        )
        self.assertEqual(
            listing_parser.detect_platforms_from_classes(html),
            [
                "soundcloud",
                "apple",
                "youtube",
                "hearthis",
                "mixcloud",
                "spotify",
                "bbc",
            ],
        )
        self.assertEqual(
            listing_parser.detect_platforms_from_classes("<div></div>"), []
        )

    def test_parse_rss_description_and_xml(self) -> None:
        self.assertEqual(
            listing_parser.parse_rss_description(
                "12 Tracks, full IDed, 01:02:03, House, Techno"
            ),
            {"idedRatio": "all/12", "duration": "01:02:03", "genres": "House, Techno"},
        )
        self.assertEqual(
            listing_parser.parse_rss_description("10 Tracks, 3 ID's, 55:00, Trance"),
            {"idedRatio": "7/10", "duration": "55:00", "genres": "Trance"},
        )
        self.assertEqual(listing_parser.parse_rss_tracklists_xml("<broken"), [])

        xml = """
        <rss><channel>
          <item><title>Skip no link</title><link>https://example.com/</link><description>x</description></item>
          <item><title>DJ - Set 2026-12-20</title><link>https://www.1001tracklists.com/tracklist/abc123/set.html</link><description>10 Tracks, full IDed, 60:00, House</description></item>
          <item><title>Dup</title><link>https://www.1001tracklists.com/tracklist/abc123/set.html</link><description>x</description></item>
        </channel></rss>
        """
        items = listing_parser.parse_rss_tracklists_xml(xml)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "abc123")
        self.assertEqual(items[0].date, "2026-12-20")

    def test_matches_genre_filter_and_audio_status(self) -> None:
        s_house = TracklistSummary(id="1", url="u", title="DJ - Mix", genres="House")
        s_tech_house = TracklistSummary(
            id="2", url="u", title="DJ - Mix", genres="Tech House"
        )
        s_melodic = TracklistSummary(
            id="3", url="u", title="DJ - Mix", genres="Melodic House & Techno"
        )
        self.assertTrue(listing_parser.matches_genre_filter(s_house, ""))
        self.assertTrue(listing_parser.matches_genre_filter(s_house, "x"))
        self.assertTrue(listing_parser.matches_genre_filter(s_house, "house"))
        self.assertFalse(listing_parser.matches_genre_filter(s_tech_house, "house"))
        self.assertTrue(
            listing_parser.matches_genre_filter(s_melodic, "melodic-house-techno")
        )

        s_unk_dl = TracklistSummary(
            id="4",
            url="u",
            title="T",
            audio_status="unknown",
            has_downloadable_source=True,
        )
        s_unk_pl = TracklistSummary(
            id="5", url="u", title="T", audio_status="unknown", platforms=["mixcloud"]
        )
        s_weird = TracklistSummary(
            id="6",
            url="u",
            title="T",
            audio_status="weird",
            has_downloadable_source=True,
        )
        self.assertEqual(listing_parser.infer_audio_status(s_unk_dl), "available")
        self.assertEqual(listing_parser.infer_audio_status(s_unk_pl), "none")
        self.assertEqual(listing_parser.infer_audio_status(s_weird), "available")


@unittest.skipUnless(
    listing_parser.BeautifulSoup is not None, "beautifulsoup4 not installed"
)
class ListingAndDetailsHtmlParserTests(unittest.TestCase):
    def test_make_soup_fallback_and_parse_listing_html(self) -> None:
        real_bs = listing_parser.BeautifulSoup

        def _fail_lxml(markup, parser):
            if parser == "lxml":
                raise RuntimeError("no lxml")
            return real_bs(markup, parser)

        with patch.object(listing_parser, "BeautifulSoup", side_effect=_fail_lxml):
            soup = listing_parser.make_soup("<div>ok</div>")
        self.assertEqual(soup.text, "ok")

        html = """
        <div class="bItm" data-id="1">No link</div>
        <div class="bItm" data-id="2"><div class="bTitle"><a href="/other/page">Not tracklist</a></div></div>
        <div class="bItm" data-id="3">
          <div class="bTitle"><span class="redTxt">Exclusive</span><a href="/tracklist/ab12cd/dj-mix.html">DJ - Mix</a></div>
          <span title="tracklist date">2026-12-20</span>
          <span title="play time">1:00:00</span>
          <span title="IDed tracks / total tracks">10/12</span>
          <span title="musicstyle(s)">House</span>
          <img class="artM" data-src="//geo-media.beatport.com/image/1.jpg" />
          <i class="fa-soundcloud"></i>
        </div>
        <div class="bItm" data-id="4">
          <div class="bTitle"><a href="https://www.1001tracklists.com/tracklist/ab12cd/dj-mix.html">Dup</a></div>
        </div>
        """
        items = listing_parser.parse_listing_html(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "ab12cd")
        self.assertEqual(items[0].kicker, "Exclusive")
        self.assertTrue(items[0].has_downloadable_source)
        self.assertEqual(items[0].audio_status, "available")
        self.assertTrue(
            items[0].url.startswith("https://www.1001tracklists.com/tracklist/ab12cd/")
        )

    def test_extract_media_sources_all_channels(self) -> None:
        html = """
        <html><body>
          <iframe src=""></iframe>
          <iframe src="//w.soundcloud.com/player/?url=https%3A%2F%2Fsoundcloud.com%2Fdj%2Fset1"></iframe>
          <iframe data-src="https://www.youtube-nocookie.com/embed/abcdefghijk"></iframe>
          <iframe src="https://player-widget.mixcloud.com/widget/iframe/?feed=%2Fdj%2Fmix1%2F"></iframe>
          <iframe src="//hearthis.at/embed/12345"></iframe>
          <iframe src="//embed.podcasts.apple.com/us/podcast/show/id1?i=2"></iframe>
          <iframe src="https://www.bbc.co.uk/sounds/play/m0012345"></iframe>
          <div data-feed="https://www.mixcloud.com/discover/"></div>
          <div data-feed="https://www.mixcloud.com/dj/lazy-mix/"></div>
          <div id="ytWidget_12345678901"></div>
          <script>var u = "https:\\/\\/api.soundcloud.com\\/tracks\\/999"; var m = "https:\\/\\/www.mixcloud.com\\/dj\\/script-mix\\/";</script>
          <p>https://api.soundcloud.com/tracks/888</p>
          <p>https://embed.podcasts.apple.com/us/podcast/ep/id9</p>
          <p>https://www.bbc.com/programmes/m0099999</p>
          <div id="mediaTab1001">
            <a href="not-http">skip</a>
            <a href="https://soundcloud.com/dj/tab-sc">SC</a>
            <a href="https://youtu.be/zzzzzzzzzzz">YT</a>
            <a href="https://hearthis.at/dj/tab-ht/">HT</a>
            <a href="https://www.mixcloud.com/dj/tab-mc/">MC</a>
            <a href="https://podcasts.apple.com/us/podcast/tab-ap/id2">AP</a>
            <a href="https://www.bbc.co.uk/programmes/m0055555">BBC</a>
            <a href="https://cdn.example.com/set.mp3">MP3</a>
          </div>
          <a href="https://www.mixcloud.com/dj/outside-mc/">Out MC</a>
        </body></html>
        """
        soup = listing_parser.make_soup(html)
        sources = details_parser.extract_media_sources(soup, html)
        platforms = {s.platform for s in sources}
        self.assertTrue(
            {"soundcloud", "youtube", "mixcloud", "hearthis", "apple", "bbc", "direct"}
            <= platforms
        )

    def test_parse_tracklist_details_html_full_and_anti_bot(self) -> None:
        url = "https://www.1001tracklists.com/tracklist/zz11yy/test-set.html"
        with self.assertRaises(ValueError):
            details_parser.parse_tracklist_details_html(
                "<html><title></title></html>", url
            )

        html = """
        <html>
          <head>
            <link rel="canonical" href="https://www.1001tracklists.com/tracklist/zz11yy/test-set.html" />
            <meta property="og:title" content="DJ Test - Live Set" />
            <meta property="og:image" content="//geo-media.beatport.com/image/cover.jpg" />
          </head>
          <body>
            <span title="tracklist date">2026-12-19</span>
            <div id="tl_music_styles">House, Techno</div>
            <span title="play time">01:30:00</span>
            <div class="tlpItem" id="tlp0" data-id="0" data-cue-seconds="0">
              <span id="tlp0_tracknumber_value">01</span>
              <input id="tlp0_cue_seconds" value="0" />
              <meta itemprop="name" content="Intro - Original Mix" />
              <meta itemprop="publisher" content="&lt;a&gt;Cool Label&lt;/a&gt;" />
            </div>
            <div class="tlpItem" id="tlp1" data-id="1" data-cue-seconds="180">
              <span class="cueValueField">03:00</span>
              <span class="trackFormat">Artist - Track Two</span>
            </div>
            <div class="tlpItem" id="tlp2" data-id="2">
              <input id="tlp2_cue_seconds" value="bad" />
            </div>
            <div class="tlpItem" id="tlp3" data-id="3">
              <input id="tlp3_cue_seconds" value="360" />
              <span class="trackValue">Artist - Track Three</span>
            </div>
          </body>
        </html>
        """
        det = details_parser.parse_tracklist_details_html(html, url)
        self.assertEqual(det.id, "zz11yy")
        self.assertEqual(det.date, "2026-12-19")
        self.assertEqual(det.genres, "House, Techno")
        self.assertEqual(det.duration, "01:30:00")
        self.assertEqual(len(det.tracks), 3)
        self.assertEqual(det.tracks[0].label, "Cool Label")
        self.assertEqual(det.tracks[1].cue_seconds, 180)
        self.assertEqual(det.tracks[2].cue_seconds, 360)


if __name__ == "__main__":
    unittest.main()
