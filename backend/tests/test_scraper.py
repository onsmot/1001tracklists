"""Comprehensive unit tests for :mod:`backend.modules.catalog.scraping.scraper`."""

from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.core import TrackItem, TracklistDetails, TracklistSummary
from backend.modules.catalog import RateLimitError
from backend.modules.catalog.scraping import browser_fetcher
from backend.modules.catalog.scraping import scraper as scraper_mod
from backend.modules.catalog.scraping.scraper import ScraperClient


def _summary(
    tid: str, title: str = "DJ - Set", genres: str = "House"
) -> TracklistSummary:
    return TracklistSummary(
        id=tid,
        url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title=title,
        genres=genres,
    )


def _details(tid: str, url: str | None = None) -> TracklistDetails:
    u = url or f"https://www.1001tracklists.com/tracklist/{tid}/set.html"
    return TracklistDetails(
        id=tid,
        url=u,
        title="DJ - Set",
        performer="DJ",
        set_title="Set",
        tracks=[
            TrackItem(position="1", cue_seconds=0, cue_formatted="00:00", title="A - B")
        ],
    )


class ScraperUnitTests(unittest.TestCase):
    def test_role_scope_metrics_and_route_label(self) -> None:
        sc = ScraperClient()
        self.assertEqual(sc.current_role(), "general")
        self.assertEqual(sc.route_label(), "direct")

        with sc.role_scope("collector"):
            self.assertEqual(sc.current_role(), "collector")
            sc._record_http_outcome("collector", "direct", 200, "<html>ok</html>")
            sc._record_http_outcome(
                "collector", "direct", 403, "limited due to overuse"
            )
            sc._record_http_outcome("collector", "direct", 206, "turnstile-container")
            sc._record_http_outcome("collector", "direct", 429, "slow down")
            sc._record_http_outcome("collector", "direct", 500, "boom")
            sc._record_proxy_error("collector")
            sc._record_camoufox_outcome("collector", "resolved")
        self.assertEqual(sc.current_role(), "general")

        snap = sc.metrics_snapshot()
        self.assertEqual(snap["requests"][("collector", "direct", "ok")], 1)
        self.assertEqual(snap["requests"][("collector", "direct", "overuse")], 1)
        self.assertEqual(snap["requests"][("collector", "direct", "turnstile")], 1)
        self.assertEqual(snap["requests"][("collector", "direct", "rate_limit")], 1)
        self.assertEqual(snap["requests"][("collector", "direct", "http_error")], 1)
        self.assertEqual(snap["requests"][("collector", "proxy", "proxy_error")], 1)
        self.assertEqual(snap["camoufox"][("collector", "resolved")], 1)

        sc.set_proxy_url("http://user:pass@100.102.210.104:8080")
        self.assertIn("100.102.210.104:8080", sc.route_label())
        self.assertNotIn("pass", sc.route_label())
        sc.set_proxy_url("")
        self.assertEqual(sc.proxy_url, "")

    def test_cooldown_message_and_cookies_handling(self) -> None:
        sc = ScraperClient()
        sc._record_subpage_rate_limit("")
        msg_default = sc._format_cooldown_message("тест")
        self.assertIn("антибот-проверка", msg_default)

        sc._record_subpage_rate_limit("HTTP 403 overuse")
        msg_reason = sc._format_cooldown_message("тест")
        self.assertIn("HTTP 403 overuse", msg_reason)

        class _BadCookies:
            def items(self):
                raise RuntimeError("broken jar")

        sc._capture_cookies(
            _BadCookies(),
            ["invalid_no_eq", "sid=abc; Path=/", "empty=", "guid=g1; HttpOnly"],
        )
        self.assertEqual(sc._cookies, {"sid": "abc", "guid": "g1"})
        sc._capture_cookies({"cf_clearance": "tok"})
        self.assertIn("cf_clearance=tok", sc._build_cookie_header())
        sc._clear_cf_clearance()
        self.assertNotIn("cf_clearance", sc._cookies)

    def test_apply_browser_session(self) -> None:
        sc = ScraperClient()
        with patch.object(
            browser_fetcher,
            "get_last_browser_session_cookies",
            return_value={
                "cookies": {"cf_clearance": "c1", "": "skip", "x": ""},
                "user_agent": "Mozilla Firefox/128",
            },
        ):
            sc._apply_browser_session("http://100.102.210.104:8080")
        self.assertEqual(sc._cookies.get("cf_clearance"), "c1")
        self.assertEqual(
            sc._effective_request_profile(), ("firefox", "Mozilla Firefox/128")
        )

    def test_pace_sleeps_when_called_too_soon(self) -> None:
        sc = ScraperClient()
        with (
            patch.object(scraper_mod.time, "monotonic", side_effect=[10.0, 11.0, 11.5]),
            patch.object(scraper_mod.random, "uniform", return_value=0.5),
            patch.object(scraper_mod.time, "sleep") as mock_sleep,
        ):
            sc._last_fetch_at = 9.0
            sc._pace()
            mock_sleep.assert_called_once()
            self.assertEqual(sc._last_fetch_at, 11.0)

    def test_http_request_cffi_firefox_fallback_and_direct_proxy_fallback(self) -> None:
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        sc._cookies["cf_clearance"] = "old"
        sc._browser_user_agent = "Mozilla Firefox/128"

        ok_resp = SimpleNamespace(
            status_code=200,
            url="https://www.1001tracklists.com/",
            text="<html>ok</html>",
            headers={"set-cookie": "k=v; Path=/"},
            cookies={"a": "1"},
        )
        fake_cffi = MagicMock()
        fake_cffi.request.side_effect = [
            RuntimeError("impersonate not supported"),
            ok_resp,
        ]
        with patch.object(scraper_mod, "cffi_requests", fake_cffi):
            code, final_u, body = sc._http_request(
                "POST",
                "https://www.1001tracklists.com/",
                {"User-Agent": "ua"},
                {"p": "1"},
            )
        self.assertEqual(
            (code, final_u, body),
            (200, "https://www.1001tracklists.com/", "<html>ok</html>"),
        )
        self.assertNotIn("cf_clearance", sc._cookies)
        self.assertEqual(sc._cookies.get("k"), "v")
        self.assertEqual(sc._cookies.get("a"), "1")

        # Direct fallback when ALLOW_DIRECT_PROXY_FALLBACK=1
        fake_cffi.request.side_effect = [RuntimeError("proxy down"), ok_resp]
        with (
            patch.object(scraper_mod, "cffi_requests", fake_cffi),
            patch.dict(os.environ, {"ALLOW_DIRECT_PROXY_FALLBACK": "1"}, clear=False),
        ):
            code, _, _ = sc._http_request("GET", "https://www.1001tracklists.com/", {})
        self.assertEqual(code, 200)

        # Non-impersonation exception re-raised without retry when no proxy
        sc_direct = ScraperClient()
        fake_cffi.request.side_effect = RuntimeError("connection reset")
        with patch.object(scraper_mod, "cffi_requests", fake_cffi):
            with self.assertRaisesRegex(RuntimeError, "connection reset"):
                sc_direct._http_request("GET", "https://www.1001tracklists.com/", {})

    def test_http_request_httpx_and_urllib_fallbacks(self) -> None:
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")

        class _Headers:
            def get_list(self, _name: str) -> list[str]:
                return ["h1=v1; Path=/"]

        fake_resp = SimpleNamespace(
            status_code=200,
            url="https://www.1001tracklists.com/",
            text="ok-httpx",
            headers=_Headers(),
            cookies={"c": "2"},
        )
        fake_client = MagicMock()
        fake_client.request.return_value = fake_resp
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_httpx = MagicMock()
        fake_httpx.Client.return_value = fake_client

        with (
            patch.object(scraper_mod, "cffi_requests", None),
            patch.object(scraper_mod, "httpx", fake_httpx),
        ):
            code, _, body = sc._http_request(
                "GET", "https://www.1001tracklists.com/", {}
            )
        self.assertEqual((code, body), (200, "ok-httpx"))
        self.assertEqual(sc._cookies.get("h1"), "v1")

        # urllib success + HTTPError branches
        fake_u_resp = MagicMock()
        fake_u_resp.status = 200
        fake_u_resp.geturl.return_value = "https://www.1001tracklists.com/x"
        fake_u_resp.headers.get_all.return_value = ["u=3; Path=/"]
        fake_u_resp.read.return_value = b"ok-urllib"
        fake_u_resp.__enter__.return_value = fake_u_resp
        fake_u_resp.__exit__.return_value = False

        with (
            patch.object(scraper_mod, "cffi_requests", None),
            patch.object(scraper_mod, "httpx", None),
            patch.object(
                scraper_mod.urllib.request, "urlopen", return_value=fake_u_resp
            ),
        ):
            code, url, body = sc._http_request(
                "POST", "https://www.1001tracklists.com/", {}, {"a": "b"}
            )
        self.assertEqual(
            (code, url, body), (200, "https://www.1001tracklists.com/x", "ok-urllib")
        )
        self.assertEqual(sc._cookies.get("u"), "3")

        err_stream = io.BytesIO(b"rate limited")
        http_err = urllib.error.HTTPError(
            "https://www.1001tracklists.com/", 429, "Too Many", {}, err_stream
        )
        self.addCleanup(http_err.close)
        with (
            patch.object(scraper_mod, "cffi_requests", None),
            patch.object(scraper_mod, "httpx", None),
            patch.object(scraper_mod.urllib.request, "urlopen", side_effect=http_err),
        ):
            code, _, body = sc._http_request(
                "GET", "https://www.1001tracklists.com/", {}
            )
        self.assertEqual((code, body), (429, "rate limited"))

    def test_throttled_fetch_and_post_form_include_cookies(self) -> None:
        sc = ScraperClient()
        sc._cookies["sid"] = "xyz"
        with (
            patch.object(sc, "_pace"),
            patch.object(
                sc, "_http_request", return_value=(200, "u", "body")
            ) as mock_req,
        ):
            self.assertEqual(
                sc.throttled_fetch("https://www.1001tracklists.com/"),
                (200, "u", "body"),
            )
            self.assertEqual(mock_req.call_args.args[2]["Cookie"], "sid=xyz")
            self.assertEqual(
                sc.throttled_post_form(
                    "https://www.1001tracklists.com/ajax",
                    {"k": "v"},
                    "https://www.1001tracklists.com/",
                ),
                (200, "body"),
            )
            self.assertEqual(mock_req.call_args.args[2]["Cookie"], "sid=xyz")
            self.assertEqual(mock_req.call_args.kwargs["data"], {"k": "v"})

    def test_fetch_rss_tracklists_caching_and_errors(self) -> None:
        sc = ScraperClient()
        item = _summary("r1")
        with (
            patch.object(sc, "throttled_fetch", return_value=(200, "u", "<rss></rss>")),
            patch.object(scraper_mod, "parse_rss_tracklists_xml", return_value=[item]),
        ):
            self.assertEqual(sc.fetch_rss_tracklists(), [item])

        # Cache hit avoids fetch
        with patch.object(sc, "throttled_fetch") as mock_fetch:
            self.assertEqual(sc.fetch_rss_tracklists(), [item])
            mock_fetch.assert_not_called()

        # Error on force_refresh returns cached
        with patch.object(sc, "throttled_fetch", side_effect=RuntimeError("offline")):
            self.assertEqual(sc.fetch_rss_tracklists(force_refresh=True), [item])

    def test_scrape_listing_page_cache_cooldown_and_errors(self) -> None:
        sc = ScraperClient()
        home_url = "https://www.1001tracklists.com/"
        genre_url = "https://www.1001tracklists.com/genre/house/index.html"
        item = _summary("g1")

        # Anti-bot on home does not trigger subpage cooldown
        with patch.object(
            sc,
            "throttled_fetch",
            return_value=(403, home_url, "limited due to overuse"),
        ):
            with self.assertRaises(RateLimitError):
                sc.scrape_listing_page(home_url)
        self.assertEqual(sc.rate_limit_remaining_seconds(), 0.0)

        # Anti-bot on genre triggers cooldown
        with patch.object(
            sc,
            "throttled_fetch",
            return_value=(403, genre_url, "limited due to overuse"),
        ):
            with self.assertRaises(RateLimitError):
                sc.scrape_listing_page(genre_url)
        self.assertGreater(sc.rate_limit_remaining_seconds(), 0.0)

        # While on cooldown, uncached genre raises immediately
        with patch.object(sc, "throttled_fetch") as mock_fetch:
            with self.assertRaises(RateLimitError):
                sc.scrape_listing_page(genre_url)
            mock_fetch.assert_not_called()

        # Cached genre returns stale cache during cooldown
        sc._listings_cache[genre_url] = (0.0, [item])
        items, html = sc.scrape_listing_page(genre_url)
        self.assertEqual((items, html), ([item], ""))

        # Reset cooldown and test HTTP 500 with and without cache
        sc._subpage_rate_limited_until = 0.0
        with patch.object(sc, "throttled_fetch", return_value=(500, genre_url, "err")):
            items, _ = sc.scrape_listing_page(genre_url)
            self.assertEqual(items, [item])

        sc._listings_cache.clear()
        with patch.object(sc, "throttled_fetch", return_value=(500, genre_url, "err")):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                sc.scrape_listing_page(genre_url)

        # Success stores cache and clears hits; empty parsed returns []
        with (
            patch.object(
                sc, "throttled_fetch", return_value=(200, genre_url, "<html>ok</html>")
            ),
            patch.object(scraper_mod, "parse_listing_html", return_value=[item]),
        ):
            self.assertEqual(sc.scrape_listing_page(genre_url)[0], [item])
            self.assertEqual(sc._subpage_rate_limit_hits, 0)
        # Fresh cache hit
        with patch.object(sc, "throttled_fetch") as mock_fetch:
            self.assertEqual(sc.scrape_listing_page(genre_url), ([item], ""))
            mock_fetch.assert_not_called()

        sc._listings_cache.clear()
        with (
            patch.object(
                sc,
                "throttled_fetch",
                return_value=(200, genre_url, "<html>empty</html>"),
            ),
            patch.object(scraper_mod, "parse_listing_html", return_value=[]),
        ):
            self.assertEqual(
                sc.scrape_listing_page(genre_url), ([], "<html>empty</html>")
            )

        # Stale cache returned when anti-bot or empty parse occurs
        sc._listings_cache[genre_url] = (0.0, [item])
        with patch.object(
            sc,
            "throttled_fetch",
            return_value=(403, genre_url, "limited due to overuse"),
        ):
            self.assertEqual(sc.scrape_listing_page(genre_url)[0], [item])
        sc._subpage_rate_limited_until = 0.0
        with (
            patch.object(
                sc,
                "throttled_fetch",
                return_value=(200, genre_url, "<html>empty</html>"),
            ),
            patch.object(scraper_mod, "parse_listing_html", return_value=[]),
        ):
            self.assertEqual(sc.scrape_listing_page(genre_url)[0], [item])

    def test_enrich_homepage_ajax_pagination_and_guards(self) -> None:
        sc = ScraperClient()
        existing = [_summary("s1")]
        self.assertEqual(sc._enrich_homepage_ajax("", existing), existing)
        self.assertEqual(sc._enrich_homepage_ajax("<html></html>", []), [])

        class _Node:
            def __init__(self, data_id: str) -> None:
                self._id = data_id

            def get(self, key: str, default: str = "") -> str:
                return self._id if key == "data-id" else default

        class _Soup:
            def __init__(self, items: list[_Node]) -> None:
                self._items = items

            def select_one(self, _sel: str):
                return self

            def select(self, _sel: str):
                return self._items

        page1 = json.dumps({"success": True, "data": "<frag1/>", "end": False})
        page2 = json.dumps({"success": True, "data": "<frag2/>", "end": True})
        with (
            patch.object(
                scraper_mod,
                "_make_soup",
                side_effect=[_Soup([_Node("100")]), _Soup([_Node("101")])],
            ),
            patch.object(
                sc, "throttled_post_form", side_effect=[(200, page1), (200, page2)]
            ),
            patch.object(
                scraper_mod, "parse_listing_html", return_value=[_summary("s2")]
            ),
        ):
            merged = sc._enrich_homepage_ajax("<home/>", existing, max_items=30)
        self.assertEqual([x.id for x in merged], ["s1", "s2"])

        # Same last_id stops pagination, and exception falls back cleanly
        with (
            patch.object(scraper_mod, "_make_soup", return_value=_Soup([_Node("100")])),
            patch.object(sc, "throttled_post_form", return_value=(200, page1)),
            patch.object(scraper_mod, "parse_listing_html", return_value=[]),
        ):
            self.assertEqual(
                sc._enrich_homepage_ajax("<home/>", existing, max_items=30), existing
            )

        with patch.object(
            scraper_mod, "_make_soup", side_effect=RuntimeError("soup fail")
        ):
            self.assertEqual(
                sc._enrich_homepage_ajax("<home/>", existing, max_items=30), existing
            )

    def test_fetch_latest_tracklists_genre_and_home_branches(self) -> None:
        sc = ScraperClient()
        h1 = _summary("h1", genres="House")
        t1 = _summary("t1", genres="Techno")

        # Genre success merges RSS
        with (
            patch.object(sc, "fetch_rss_tracklists", return_value=[h1, t1]),
            patch.object(
                sc,
                "scrape_listing_page",
                return_value=([_summary("g1", genres="House")], ""),
            ),
        ):
            res = sc.fetch_latest_tracklists(genre_slug="house")
        self.assertEqual({x.id for x in res}, {"g1", "h1"})

        # Genre scrape fails -> falls back to filtered RSS
        with (
            patch.object(sc, "fetch_rss_tracklists", return_value=[h1]),
            patch.object(
                sc, "scrape_listing_page", side_effect=RateLimitError("limited")
            ),
        ):
            self.assertEqual(sc.fetch_latest_tracklists(genre_slug="house"), [h1])

        # Genre scrape fails with no RSS match -> re-raises
        with (
            patch.object(sc, "fetch_rss_tracklists", return_value=[]),
            patch.object(
                sc, "scrape_listing_page", side_effect=RateLimitError("limited")
            ),
        ):
            with self.assertRaises(RateLimitError):
                sc.fetch_latest_tracklists(genre_slug="house")

        # Home with ajax enrichment, include_rss=False
        with (
            patch.object(sc, "scrape_listing_page", return_value=([h1], "<home/>")),
            patch.object(
                sc, "_enrich_homepage_ajax", return_value=[h1, t1]
            ) as mock_ajax,
        ):
            res = sc.fetch_latest_tracklists(
                include_ajax_enrichment=True, include_rss=False, max_ajax_items=10
            )
        mock_ajax.assert_called_once()
        self.assertEqual([x.id for x in res], ["h1", "t1"])

        # Home fails, include_rss=False -> raises
        with patch.object(sc, "scrape_listing_page", side_effect=RuntimeError("down")):
            with self.assertRaisesRegex(RuntimeError, "down"):
                sc.fetch_latest_tracklists(include_rss=False)

        # Home fails, include_rss=True, RSS empty -> raises
        with (
            patch.object(sc, "scrape_listing_page", side_effect=RuntimeError("down")),
            patch.object(sc, "fetch_rss_tracklists", return_value=[]),
        ):
            with self.assertRaisesRegex(RuntimeError, "down"):
                sc.fetch_latest_tracklists(include_rss=True)

        # Home fails, include_rss=True, RSS has items -> returns RSS
        with (
            patch.object(sc, "scrape_listing_page", side_effect=RuntimeError("down")),
            patch.object(sc, "fetch_rss_tracklists", return_value=[t1]),
        ):
            self.assertEqual(sc.fetch_latest_tracklists(include_rss=True), [t1])

    def test_fetch_tracklist_details_cache_retry_camoufox_error_and_http_error(
        self,
    ) -> None:
        sc = ScraperClient()
        url = "https://www.1001tracklists.com/tracklist/abc1234/set.html"
        det = _details("abc1234", url)

        # Cached return
        sc._details_cache[url] = (1e18, det)
        with patch.object(sc, "throttled_fetch") as mock_fetch:
            self.assertEqual(sc.fetch_tracklist_details(url).id, "abc1234")
            mock_fetch.assert_not_called()

        # Cooldown with stale cache returns cache
        sc._subpage_rate_limited_until = 1e18
        self.assertEqual(
            sc.fetch_tracklist_details(url, force_refresh=True).id, "abc1234"
        )
        sc._subpage_rate_limited_until = 0.0

        # HTTP 429 soft retry succeeds
        with (
            patch.object(
                sc,
                "throttled_fetch",
                side_effect=[(429, url, "wait"), (200, url, "<html/>")],
            ),
            patch.object(scraper_mod.time, "sleep") as mock_sleep,
            patch.object(scraper_mod, "parse_tracklist_details_html", return_value=det),
        ):
            self.assertEqual(
                sc.fetch_tracklist_details(url, force_refresh=True).id, "abc1234"
            )
            mock_sleep.assert_called_once_with(10.0)

        # Camoufox raises exception -> records error and returns stale cache
        with (
            patch.object(
                sc, "throttled_fetch", return_value=(206, url, "turnstile-container")
            ),
            patch.object(
                browser_fetcher, "is_browser_fallback_available", return_value=True
            ),
            patch.object(
                browser_fetcher,
                "fetch_html_with_browser",
                side_effect=RuntimeError("crash"),
            ),
        ):
            self.assertEqual(
                sc.fetch_tracklist_details(url, force_refresh=True).id, "abc1234"
            )
        self.assertEqual(sc.metrics_snapshot()["camoufox"][("enricher", "error")], 1)

        # HTTP 500 with stale cache returns cache; without cache raises
        sc._subpage_rate_limited_until = 0.0
        with patch.object(sc, "throttled_fetch", return_value=(500, url, "err")):
            self.assertEqual(
                sc.fetch_tracklist_details(url, force_refresh=True).id, "abc1234"
            )

        sc._details_cache.clear()
        with patch.object(sc, "throttled_fetch", return_value=(500, url, "err")):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                sc.fetch_tracklist_details(url)

    def test_hourly_request_budget_blocks_and_slides(self) -> None:
        sc = ScraperClient(hourly_budget=2)
        now = [1000.0]
        with patch.object(scraper_mod.time, "monotonic", side_effect=lambda: now[0]):
            self.assertEqual(sc.hourly_budget_remaining(), 2)
            self.assertEqual(sc.hourly_budget_wait_seconds(), 0.0)
            sc._record_request_attempt()
            now[0] = 1100.0
            sc._record_request_attempt()
            self.assertEqual(sc.hourly_budget_remaining(), 0)
            self.assertAlmostEqual(sc.hourly_budget_wait_seconds(), 3500.0)
            self.assertAlmostEqual(sc.rate_limit_remaining_seconds(), 3500.0)
            self.assertIn("часовой лимит", sc._format_cooldown_message("тест"))

            with self.assertRaises(RateLimitError):
                sc.fetch_tracklist_details(
                    "https://www.1001tracklists.com/tracklist/bgt1/set.html"
                )

            # Once the oldest request falls outside the 1-hour window, a slot opens.
            now[0] = 4601.0
            self.assertEqual(sc.hourly_budget_remaining(), 1)
            self.assertEqual(sc.hourly_budget_wait_seconds(), 0.0)

    def test_overuse_cooldown_escalates_45m_2h_3h(self) -> None:
        sc = ScraperClient()
        self.assertEqual(
            sc._record_subpage_rate_limit("HTTP 403, limited due to overuse"),
            45 * 60,
        )
        self.assertTrue(sc.had_recent_anti_bot(3600.0))
        self.assertEqual(
            sc._record_subpage_rate_limit("HTTP 403, limited due to overuse"),
            120 * 60,
        )
        self.assertEqual(
            sc._record_subpage_rate_limit("HTTP 403, limited due to overuse"),
            180 * 60,
        )
        # Non-overuse challenge keeps gentler 15m step and does not shrink active overuse cooldown.
        sc2 = ScraperClient()
        self.assertEqual(sc2._record_subpage_rate_limit("Cloudflare Turnstile"), 15 * 60)

    def test_proxy_circuit_breaker_trips_and_resets(self) -> None:
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        now = [2000.0]
        with patch.object(scraper_mod.time, "monotonic", side_effect=lambda: now[0]):
            sc._record_proxy_error("enricher")
            sc._record_proxy_error("enricher")
            self.assertEqual(sc.rate_limit_remaining_seconds(), 0.0)

            sc._record_proxy_error("enricher")
            self.assertAlmostEqual(sc.rate_limit_remaining_seconds(), 300.0)
            self.assertIn("circuit-breaker", sc._format_cooldown_message("тест"))

            # Repeated trip escalates to 10m
            now[0] = 2400.0
            for _ in range(3):
                sc._record_proxy_error("enricher")
            self.assertAlmostEqual(sc.rate_limit_remaining_seconds(), 600.0)

            # Successful HTTP response via proxy resets consecutive errors and trip counter
            sc._record_http_outcome("enricher", "proxy", 200, "<html>ok</html>")
            self.assertEqual(sc._consecutive_proxy_errors, 0)
            self.assertEqual(sc._proxy_breaker_trips, 0)


if __name__ == "__main__":
    unittest.main()
