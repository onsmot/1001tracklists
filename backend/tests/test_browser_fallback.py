"""Unit tests for the optional Camoufox browser fallback on HTTP 206 Turnstile."""

from __future__ import annotations

import builtins
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from backend.core import TracklistDetails
from backend.modules.catalog import RateLimitError
from backend.modules.catalog.scraping.browser_fetcher import (
    _has_resolved_tracklist,
    _import_camoufox,
    _is_fatal_page_error,
    _should_use_geoip,
    fetch_html_with_browser,
    is_browser_fallback_available,
    parse_proxy_for_playwright,
)
from backend.modules.catalog.scraping.scraper import ScraperClient


class BrowserFallbackTests(unittest.TestCase):
    def test_parse_proxy_for_playwright(self) -> None:
        self.assertIsNone(parse_proxy_for_playwright(""))
        self.assertEqual(
            parse_proxy_for_playwright("http://100.102.210.104:8080"),
            {"server": "http://100.102.210.104:8080"},
        )
        self.assertEqual(
            parse_proxy_for_playwright("http://user:p%40ss@100.102.210.104:8080"),
            {
                "server": "http://100.102.210.104:8080",
                "username": "user",
                "password": "p@ss",
            },
        )

    def test_has_resolved_tracklist(self) -> None:
        self.assertFalse(_has_resolved_tracklist(""))
        self.assertFalse(_has_resolved_tracklist("<html>turnstile-container</html>"))
        self.assertTrue(_has_resolved_tracklist('<div class="tlpItem">Track 1</div>'))

    def test_disable_via_env_flag(self) -> None:
        with patch.dict(os.environ, {"ENABLE_BROWSER_FALLBACK": "0"}):
            self.assertFalse(is_browser_fallback_available())

    def test_is_browser_fallback_available_camoucat_fallback(self) -> None:
        with patch.dict(os.environ, {"ENABLE_BROWSER_FALLBACK": "1"}):
            with patch(
                "backend.modules.catalog.scraping.browser_fetcher.importlib.util.find_spec",
                side_effect=lambda name: object() if name == "camoucat" else None,
            ):
                self.assertTrue(is_browser_fallback_available())
            with patch(
                "backend.modules.catalog.scraping.browser_fetcher.importlib.util.find_spec",
                return_value=None,
            ):
                self.assertFalse(is_browser_fallback_available())

    def test_import_camoufox_falls_back_to_camoucat(self) -> None:
        sentinel_fox = object()
        sentinel_cat = object()

        fake_fox_pkg = types.ModuleType("camoufox")
        fake_fox_sync = types.ModuleType("camoufox.sync_api")
        fake_fox_sync.Camoufox = sentinel_fox  # type: ignore[attr-defined]

        with patch.dict(
            sys.modules,
            {"camoufox": fake_fox_pkg, "camoufox.sync_api": fake_fox_sync},
        ):
            self.assertIs(_import_camoufox(), sentinel_fox)

        fake_cat_pkg = types.ModuleType("camoucat")
        fake_cat_sync = types.ModuleType("camoucat.sync_api")
        fake_cat_sync.Camoucat = sentinel_cat  # type: ignore[attr-defined]

        real_import = builtins.__import__

        def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "camoufox.sync_api":
                raise ImportError("no camoufox")
            return real_import(name, globals, locals, fromlist, level)

        with (
            patch.dict(
                sys.modules,
                {"camoucat": fake_cat_pkg, "camoucat.sync_api": fake_cat_sync},
            ),
            patch("builtins.__import__", side_effect=_fake_import),
        ):
            self.assertIs(_import_camoufox(), sentinel_cat)

    def test_should_use_geoip(self) -> None:
        proxy = {"server": "http://100.102.210.104:8080"}
        with patch.dict(os.environ, {"CAMOUFOX_GEOIP": "1"}, clear=False):
            self.assertFalse(_should_use_geoip(None))
            self.assertTrue(_should_use_geoip(proxy))
        for val in ("true", "YES", "on"):
            with patch.dict(os.environ, {"CAMOUFOX_GEOIP": val}, clear=False):
                self.assertTrue(_should_use_geoip(proxy))
        for val in ("", "0", "false", "no", "off"):
            with patch.dict(os.environ, {"CAMOUFOX_GEOIP": val}, clear=False):
                self.assertFalse(_should_use_geoip(proxy))
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(_should_use_geoip(proxy))

    def test_is_fatal_page_error(self) -> None:
        self.assertTrue(
            _is_fatal_page_error(
                RuntimeError("Target page, context or browser has been closed")
            )
        )
        self.assertTrue(_is_fatal_page_error(RuntimeError("TARGET CLOSED")))
        self.assertTrue(_is_fatal_page_error(RuntimeError("Browser has been closed.")))
        self.assertTrue(
            _is_fatal_page_error(RuntimeError("WebSocket connection closed"))
        )
        self.assertFalse(
            _is_fatal_page_error(
                RuntimeError(
                    "Unable to retrieve content because the page is navigating"
                )
            )
        )

    def test_fetch_html_with_browser_exits_on_fatal_and_retries_transient_error(
        self,
    ) -> None:
        class _FakeCtx:
            def __init__(self, page) -> None:
                self._page = page

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def new_page(self):
                return self._page

        # Fatal error exits immediately without sleeping
        fatal_page = MagicMock()
        fatal_resp = MagicMock()
        fatal_resp.status = 206
        fatal_page.goto.return_value = fatal_resp
        fatal_page.url = "https://www.1001tracklists.com/tracklist/abc/set.html"
        fatal_page.content.side_effect = RuntimeError("Target closed")

        with (
            patch(
                "backend.modules.catalog.scraping.browser_fetcher._import_camoufox",
                return_value=lambda **_kw: _FakeCtx(fatal_page),
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.time.sleep"
            ) as m_sleep,
        ):
            status, final_url, html = fetch_html_with_browser(
                fatal_page.url, timeout_s=15.0
            )
            self.assertEqual((status, final_url, html), (206, fatal_page.url, ""))
            m_sleep.assert_not_called()
            fatal_page.close.assert_called_once()

        # Transient error sleeps safely via time.sleep and succeeds on the next read
        retry_page = MagicMock()
        retry_resp = MagicMock()
        retry_resp.status = 206
        retry_page.goto.return_value = retry_resp
        retry_page.url = "https://www.1001tracklists.com/tracklist/def/set.html"
        retry_page.content.side_effect = [
            RuntimeError("page is navigating"),
            '<html><div class="tlpItem">Track 1</div></html>',
        ]

        with (
            patch(
                "backend.modules.catalog.scraping.browser_fetcher._import_camoufox",
                return_value=lambda **_kw: _FakeCtx(retry_page),
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.time.sleep"
            ) as m_sleep,
        ):
            status, final_url, html = fetch_html_with_browser(
                retry_page.url, timeout_s=15.0
            )
            self.assertEqual(status, 200)
            self.assertIn("tlpItem", html)
            m_sleep.assert_called_once()
            retry_page.close.assert_called_once()

    def test_scraper_uses_browser_fallback_on_turnstile_206(self) -> None:
        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        turnstile_html = "<html><div class='turnstile-container'></div></html>"
        resolved_html = (
            "<html><h1>DJ - Set</h1><div class='tlpItem'>Track 1</div></html>"
        )
        fake_details = TracklistDetails(
            id="svjxzb9", url=url, title="DJ - Set", performer="DJ", set_title="Set"
        )
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        with (
            patch.object(
                sc, "throttled_fetch", return_value=(206, url, turnstile_html)
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.is_browser_fallback_available",
                return_value=True,
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.fetch_html_with_browser",
                return_value=(200, url, resolved_html),
            ) as m_browser,
            patch(
                "backend.modules.catalog.scraping.scraper.parse_tracklist_details_html",
                return_value=fake_details,
            ),
        ):
            details = sc.fetch_tracklist_details(url)
            self.assertEqual(details.id, "svjxzb9")
            m_browser.assert_called_once_with(
                url, proxy_url="http://100.102.210.104:8080"
            )
            rem = sc.rate_limit_remaining_seconds()
            self.assertGreater(rem, 290.0)
            self.assertLessEqual(rem, 300.0)
            self.assertTrue(sc.had_recent_anti_bot(3600.0))

    def test_scraper_rate_limits_when_browser_fallback_still_blocked(self) -> None:
        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        turnstile_html = "<html><div class='turnstile-container'></div></html>"
        overuse_html = "<html>limited due to overuse</html>"
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        with (
            patch.object(
                sc, "throttled_fetch", return_value=(206, url, turnstile_html)
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.is_browser_fallback_available",
                return_value=True,
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.fetch_html_with_browser",
                return_value=(403, url, overuse_html),
            ),
        ):
            with self.assertRaises(RateLimitError) as ctx:
                sc.fetch_tracklist_details(url)
            msg = str(ctx.exception)
            self.assertIn(
                "HTTP: HTTP 206, Cloudflare Turnstile → Camoufox: HTTP 403, limited due to overuse",
                msg,
            )
            self.assertGreater(sc.rate_limit_remaining_seconds(), 0.0)

            # Subsequent call while on cooldown includes remaining minutes and last reason
            with self.assertRaises(RateLimitError) as cd_ctx:
                sc.fetch_tracklist_details(url)
            cd_msg = str(cd_ctx.exception)
            self.assertIn("мин", cd_msg)
            self.assertIn("overuse", cd_msg)
            self.assertIn("HTTP 206, Cloudflare Turnstile → Camoufox:", cd_msg)

    def test_classify_and_diagnose_managed_challenge_vs_turnstile(self) -> None:
        from backend.modules.catalog import (
            classify_challenge_type,
            describe_anti_bot_reason,
        )
        from backend.modules.catalog.scraping.browser_fetcher import (
            diagnose_challenge_html,
        )

        mc_html = "<html><head><title>Just a moment...</title></head><script>window.__cf_chl_opt={};</script></html>"
        self.assertEqual(classify_challenge_type(403, mc_html), "managed_challenge")
        self.assertIn("Managed Challenge", describe_anti_bot_reason(403, mc_html) or "")
        self.assertFalse(_has_resolved_tracklist(mc_html + " " * 20000))

        diag = diagnose_challenge_html(
            206,
            '<html><title>Verify</title><iframe src="https://challenges.cloudflare.com/turnstile/v0/api.js"></iframe></html>',
            cookies=[{"name": "cf_clearance", "value": "tok123"}],
        )
        self.assertEqual(diag["challenge_type"], "turnstile_widget")
        self.assertEqual(diag["title"], "Verify")
        self.assertTrue(diag["has_cf_clearance"])
        self.assertTrue(diag["has_turnstile_iframe"])

    def test_try_click_turnstile_uses_left_checkbox_offset(self) -> None:
        from backend.modules.catalog.scraping.browser_fetcher import (
            _try_click_turnstile,
        )

        page = MagicMock()
        page.frame_locator.side_effect = RuntimeError("cross-origin")
        widget = MagicMock()
        widget.bounding_box.return_value = {
            "x": 100.0,
            "y": 200.0,
            "width": 300.0,
            "height": 65.0,
        }
        page.locator.return_value.first = widget

        clicked = _try_click_turnstile(page, wait_ms=500)
        self.assertTrue(clicked)
        page.mouse.click.assert_called_once_with(132.0, 232.5)

    def test_scraper_triggers_browser_on_managed_challenge_and_reuses_cookies(
        self,
    ) -> None:
        from backend.modules.catalog.scraping.browser_fetcher import (
            _save_browser_session_cookies,
        )

        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        mc_html = "<html><title>Just a moment...</title><script>__cf_chl_opt={}</script></html>"
        resolved_html = (
            "<html><h1>DJ - Set</h1><div class='tlpItem'>Track 1</div></html>"
        )
        fake_details = TracklistDetails(
            id="svjxzb9", url=url, title="DJ - Set", performer="DJ", set_title="Set"
        )
        proxy = "http://100.102.210.104:8080"
        sc = ScraperClient(proxy_url=proxy)
        _save_browser_session_cookies(
            cookies={"cf_clearance": "clear123", "guid": "g1"},
            user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            proxy_url=proxy,
        )
        with (
            patch.object(sc, "throttled_fetch", return_value=(403, url, mc_html)),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.is_browser_fallback_available",
                return_value=True,
            ),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.fetch_html_with_browser",
                return_value=(200, url, resolved_html),
            ) as m_browser,
            patch(
                "backend.modules.catalog.scraping.scraper.parse_tracklist_details_html",
                return_value=fake_details,
            ),
        ):
            sc.fetch_tracklist_details(url)
            m_browser.assert_called_once_with(url, proxy_url=proxy)
            self.assertEqual(sc._cookies.get("cf_clearance"), "clear123")
            imp, ua = sc._effective_request_profile()
            self.assertEqual(imp, "firefox")
            self.assertIn("Firefox/128.0", ua)

        # Next challenge on an uncached URL (after post-Camoufox rest) clears stale cf_clearance and restores chrome profile
        sc._details_cache.clear()
        sc._post_camoufox_rest_until = 0.0
        with (
            patch.object(sc, "throttled_fetch", return_value=(206, url, mc_html)),
            patch(
                "backend.modules.catalog.scraping.browser_fetcher.is_browser_fallback_available",
                return_value=False,
            ),
        ):
            with self.assertRaises(RateLimitError):
                sc.fetch_tracklist_details(url, force_refresh=True)
            self.assertNotIn("cf_clearance", sc._cookies)
            self.assertEqual(sc._effective_request_profile()[0], "chrome")
        from backend.modules.catalog.scraping import browser_fetcher

        with browser_fetcher._SESSION_LOCK:
            browser_fetcher._LAST_SESSION.update(
                {"cookies": {}, "user_agent": "", "proxy_url": "", "updated_at": 0.0}
            )

    def test_scraper_does_not_leak_direct_ip_on_proxy_failure(self) -> None:
        sc = ScraperClient(proxy_url="http://100.102.210.104:8080")
        fake_cffi = MagicMock()
        fake_cffi.request.side_effect = RuntimeError("proxy unreachable")
        with (
            patch("backend.modules.catalog.scraping.scraper.cffi_requests", fake_cffi),
            patch.dict(os.environ, {"ALLOW_DIRECT_PROXY_FALLBACK": "0"}, clear=False),
        ):
            with self.assertRaises(RuntimeError):
                sc._http_request("GET", "https://www.1001tracklists.com/", {})
            self.assertEqual(fake_cffi.request.call_count, 1)

    def test_remote_camoucat_sidecar_availability_and_fetch(self) -> None:
        import json

        from backend.modules.catalog.scraping import browser_fetcher

        url = "https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html"
        proxy = "http://100.102.210.104:8080"
        with patch.dict(
            os.environ,
            {
                "ENABLE_BROWSER_FALLBACK": "1",
                "CAMOUCAT_BASE_URL": "http://127.0.0.1:8191/",
                "CAMOUCAT_AUTH_TOKEN": "tok-secret",
            },
            clear=False,
        ):
            with patch(
                "backend.modules.catalog.scraping.browser_fetcher.importlib.util.find_spec",
                return_value=None,
            ):
                self.assertTrue(is_browser_fallback_available())

            fake_resp = MagicMock()
            fake_resp.read.return_value = json.dumps(
                {
                    "status": 200,
                    "final_url": url,
                    "html": '<div class="tlpItem">Track 1</div>',
                    "cookies": {"cf_clearance": "sidecar_cf", "guid": "g9"},
                    "user_agent": "Mozilla/5.0 Firefox/135.0",
                }
            ).encode("utf-8")
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False

            with patch(
                "backend.modules.catalog.scraping.browser_fetcher.urllib.request.urlopen",
                return_value=fake_resp,
            ) as mock_open:
                status, final_url, html = fetch_html_with_browser(
                    url, proxy_url=proxy, timeout_s=45.0
                )
            self.assertEqual(status, 200)
            self.assertEqual(final_url, url)
            self.assertIn("tlpItem", html)
            req = mock_open.call_args.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:8191/fetch")
            self.assertEqual(req.get_header("X-camoucat-token"), "tok-secret")
            sess = browser_fetcher.get_last_browser_session_cookies(proxy_url=proxy)
            self.assertEqual(sess["cookies"].get("cf_clearance"), "sidecar_cf")
            self.assertEqual(sess["user_agent"], "Mozilla/5.0 Firefox/135.0")

        with browser_fetcher._SESSION_LOCK:
            browser_fetcher._LAST_SESSION.update(
                {"cookies": {}, "user_agent": "", "proxy_url": "", "updated_at": 0.0}
            )

    def test_camoucat_geoip_precedence_and_service_validation(self) -> None:
        from services.camoucat import service as camoucat_service

        proxy = {"server": "http://100.102.210.104:8080"}
        with patch.dict(
            os.environ, {"CAMOUCAT_GEOIP": "1", "CAMOUFOX_GEOIP": "0"}, clear=False
        ):
            self.assertTrue(_should_use_geoip(proxy))
        with patch.dict(
            os.environ, {"CAMOUCAT_GEOIP": "0", "CAMOUFOX_GEOIP": "1"}, clear=False
        ):
            self.assertFalse(_should_use_geoip(proxy))

        self.assertEqual(
            camoucat_service.validate_target_url(
                "https://www.1001tracklists.com/tracklist/abc/set.html"
            ),
            "https://www.1001tracklists.com/tracklist/abc/set.html",
        )
        for bad in (
            "http://127.0.0.1:8000/api/bootstrap",
            "https://evil.example.com/",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                camoucat_service.validate_target_url(bad)

