"""Unit tests covering remaining branches of catalog.scraping.browser_fetcher."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.modules.catalog.scraping import browser_fetcher as bf


class BrowserFetcherFullTests(unittest.TestCase):
    def tearDown(self) -> None:
        with bf._SESSION_LOCK:
            bf._LAST_SESSION.update(
                {"cookies": {}, "user_agent": "", "proxy_url": "", "updated_at": 0.0}
            )

    def test_cookie_and_ua_extractors(self) -> None:
        self.assertEqual(bf._extract_cookies_dict(SimpleNamespace()), ({}, []))
        p_bad = SimpleNamespace(context=SimpleNamespace(cookies=lambda _u: "not-list"))
        self.assertEqual(bf._extract_cookies_dict(p_bad), ({}, []))

        raw = [
            "skip",
            {"name": "", "value": "x"},
            {"name": "cf_clearance", "value": "ok"},
        ]
        p_ok = SimpleNamespace(
            context=SimpleNamespace(cookies=lambda _u: raw),
            evaluate=lambda _js: "  Firefox/128  ",
        )
        parsed, returned_raw = bf._extract_cookies_dict(p_ok)
        self.assertEqual(parsed, {"cf_clearance": "ok"})
        self.assertEqual(returned_raw, raw)
        self.assertEqual(bf._extract_user_agent(p_ok), "Firefox/128")

        p_err = SimpleNamespace(
            context=SimpleNamespace(
                cookies=MagicMock(side_effect=RuntimeError("boom"))
            ),
            evaluate=MagicMock(side_effect=RuntimeError("eval fail")),
        )
        self.assertEqual(bf._extract_cookies_dict(p_err), ({}, []))
        self.assertEqual(bf._extract_user_agent(p_err), "")

    def test_parse_proxy_edge_cases_and_resolved_html_length(self) -> None:
        self.assertIsNone(bf.parse_proxy_for_playwright("not-a-url"))
        self.assertEqual(
            bf.parse_proxy_for_playwright("http://[::1]:8080"),
            {"server": "http://[::1]:8080"},
        )
        self.assertTrue(
            bf._has_resolved_tracklist("<div>" + ("track " * 3000) + "</div>")
        )
        bf._save_browser_session_cookies(cookies={}, user_agent="ua", proxy_url="")
        self.assertEqual(bf.get_last_browser_session_cookies("")["cookies"], {})

    def test_try_click_turnstile_branches(self) -> None:
        self.assertFalse(bf._try_click_turnstile(MagicMock(), wait_ms=0))

        # Direct iframe locator click succeeds
        page_iframe = MagicMock()
        self.assertTrue(bf._try_click_turnstile(page_iframe, wait_ms=1000))

        # Zero bounding box continues and returns False
        page_zero = MagicMock()
        page_zero.frame_locator.side_effect = RuntimeError("no frame")
        w = MagicMock()
        w.scroll_into_view_if_needed.side_effect = RuntimeError("scroll err")
        w.bounding_box.return_value = {"x": 0, "y": 0, "width": 0, "height": 0}
        page_zero.locator.return_value.first = w
        self.assertFalse(bf._try_click_turnstile(page_zero, wait_ms=1000))

        # Selector wait raises -> returns False
        page_err = MagicMock()
        page_err.frame_locator.side_effect = RuntimeError("no frame")
        page_err.locator.return_value.first.wait_for.side_effect = RuntimeError(
            "timeout"
        )
        self.assertFalse(bf._try_click_turnstile(page_err, wait_ms=1000))

    def test_fetch_html_with_browser_overuse_timeout_and_listener(self) -> None:
        class _FakeCtx:
            def __init__(self, page) -> None:
                self._page = page

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def new_page(self):
                return self._page

        def _make_page(content_seq):
            page = MagicMock()
            listeners = {}
            page.on.side_effect = lambda ev, fn: listeners.__setitem__(ev, fn)
            resp = MagicMock()
            resp.status = 206
            page.goto.return_value = resp
            page.url = "https://www.1001tracklists.com/tracklist/x/y.html"
            page.content.side_effect = content_seq
            page.context.cookies.return_value = [{"name": "cf_clearance", "value": "v"}]
            page.evaluate.return_value = "Firefox/128"
            return page, listeners

        # Overuse exits immediately and fires _on_response handler
        p_over, listeners = _make_page(
            ["<html><title>Overuse</title>limited due to overuse</html>"]
        )
        with patch.object(
            bf, "_import_camoufox", return_value=lambda **_kw: _FakeCtx(p_over)
        ):
            status, _, html = bf.fetch_html_with_browser(
                p_over.url, proxy_url="http://100.102.210.104:8080", timeout_s=15.0
            )
            # Invoke listener directly to cover response filtering
            cb = listeners["response"]
            cb(
                SimpleNamespace(
                    request=SimpleNamespace(
                        is_navigation_request=lambda: True, frame=p_over.main_frame
                    ),
                    status=200,
                )
            )
            cb(
                SimpleNamespace(
                    request=SimpleNamespace(is_navigation_request=lambda: False),
                    status=404,
                )
            )
            cb(
                SimpleNamespace(
                    request=SimpleNamespace(
                        is_navigation_request=lambda: True, frame=object()
                    ),
                    status=403,
                )
            )
        self.assertEqual(status, 206)
        self.assertIn("overuse", html)

        # Timeout path clicks turnstile then returns on deadline; page.close error swallowed
        p_to, _ = _make_page(
            ["<html><title>Wait</title>turnstile-container</html>"] * 4
        )
        p_to.close.side_effect = RuntimeError("close fail")
        clock = iter([0.0, 0.0, 1.0, 1.0, 1.0, 12.0, 12.0])
        with (
            patch.object(
                bf, "_import_camoufox", return_value=lambda **_kw: _FakeCtx(p_to)
            ),
            patch.object(bf, "_try_click_turnstile", side_effect=[True, False]),
            patch.object(bf.time, "monotonic", side_effect=lambda: next(clock, 100.0)),
        ):
            status, _, _ = bf.fetch_html_with_browser(p_to.url, timeout_s=10.0)
        self.assertEqual(status, 206)


if __name__ == "__main__":
    unittest.main()
