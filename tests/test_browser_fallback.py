"""Unit tests for the optional Camoufox browser fallback on HTTP 206 Turnstile."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from worker.browser_fetcher import (
    _has_resolved_tracklist,
    is_browser_fallback_available,
    parse_proxy_for_playwright,
)
from worker.models import TracklistDetails
from worker.parsing import RateLimitError
from worker.scraper import ScraperClient


class BrowserFallbackTests(unittest.TestCase):
    def test_parse_proxy_for_playwright(self) -> None:
        self.assertIsNone(parse_proxy_for_playwright(""))
        self.assertEqual(
            parse_proxy_for_playwright("http://100.102.210.104:8080"),
            {"server": "http://100.102.210.104:8080"},
        )
        self.assertEqual(
            parse_proxy_for_playwright("http://user:p%40ss@100.102.210.104:8080"),
            {"server": "http://100.102.210.104:8080", "username": "user", "password": "p@ss"},
        )

    def test_has_resolved_tracklist(self) -> None:
        self.assertFalse(_has_resolved_tracklist(""))
        self.assertFalse(_has_resolved_tracklist("<html>turnstile-container</html>"))
        self.assertTrue(_has_resolved_tracklist('<div class="tlpItem">Track 1</div>'))

    def test_disable_via_env_flag(self) -> None:
        with patch.dict(os.environ, {"ENABLE_BROWSER_FALLBACK": "0"}):
            self.assertFalse(is_browser_fallback_available())

    def test_scraper_uses_browser_fallback_on_turnstile_206(self) -> None:
        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        turnstile_html = "<html><div class='turnstile-container'></div></html>"
        resolved_html = "<html><h1>DJ - Set</h1><div class='tlpItem'>Track 1</div></html>"
        fake_details = TracklistDetails(
            id="svjxzb9", url=url, title="DJ - Set", performer="DJ", set_title="Set"
        )
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        with patch.object(sc, "throttled_fetch", return_value=(206, url, turnstile_html)), patch(
            "worker.browser_fetcher.is_browser_fallback_available", return_value=True
        ), patch(
            "worker.browser_fetcher.fetch_html_with_browser",
            return_value=(200, url, resolved_html),
        ) as m_browser, patch(
            "worker.scraper.parse_tracklist_details_html", return_value=fake_details
        ):
            details = sc.fetch_tracklist_details(url)
            self.assertEqual(details.id, "svjxzb9")
            m_browser.assert_called_once_with(url, proxy_url="http://100.102.210.104:8080")
            self.assertEqual(sc.rate_limit_remaining_seconds(), 0.0)

    def test_scraper_rate_limits_when_browser_fallback_still_blocked(self) -> None:
        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        turnstile_html = "<html><div class='turnstile-container'></div></html>"
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        with patch.object(sc, "throttled_fetch", return_value=(206, url, turnstile_html)), patch(
            "worker.browser_fetcher.is_browser_fallback_available", return_value=True
        ), patch(
            "worker.browser_fetcher.fetch_html_with_browser",
            return_value=(206, url, turnstile_html),
        ):
            with self.assertRaises(RateLimitError):
                sc.fetch_tracklist_details(url)
            self.assertGreater(sc.rate_limit_remaining_seconds(), 0.0)
