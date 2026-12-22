"""1001Tracklists HTTP client with pacing, caching, and escalating anti-bot cooldown.

All HTML/XML/Mixcloud parsing lives in :mod:`worker.parsing` and is
re-exported here so existing imports continue to work unchanged.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    from curl_cffi import requests as cffi_requests  # type: ignore
except ImportError:  # pragma: no cover
    cffi_requests = None  # type: ignore

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

from .models import TracklistDetails, TracklistSummary
from .parsing import (  # noqa: F401 - re-exported for compatibility
    ALLOWED_TRACKLIST_HOSTS,
    MIN_REQUEST_GAP_S,
    USER_AGENT,
    BeautifulSoup,
    RateLimitError,
    _DISCOVER_GENRE_SLUGS,
    _MIXCLOUD_RESERVED_SEGMENTS,
    _clean_text,
    _extract_media_sources,
    _infer_audio_status,
    _make_soup,
    _merge_one_summary,
    _normalize_mixcloud_url,
    assert_safe_tracklist_url,
    describe_anti_bot_reason,
    format_cue_seconds,
    is_anti_bot_response,
    is_tailscale_cgnat_host,
    mask_proxy_url,
    matches_genre_filter,
    merge_summary_lists,
    normalize_artwork_url,
    parse_cue_text_to_seconds,
    parse_listing_html,
    parse_rss_description,
    parse_rss_tracklists_xml,
    parse_tracklist_details_html,
    sanitize_tracklist_cues,
    split_performer_and_title,
    validate_proxy_url,
)


class ScraperClient:
    """Rate-limited 1001Tracklists HTTP client using curl_cffi (primary) + httpx fallback."""

    def __init__(self, proxy_url: str = "") -> None:
        self._proxy_url = ""
        self.set_proxy_url(proxy_url)
        self._lock = threading.Lock()
        self._last_fetch_at = 0.0
        self._guid_cookie = ""
        self._subpage_rate_limited_until = 0.0
        self._subpage_rate_limit_hits = 0
        self._listings_cache: dict[str, tuple[float, list[TracklistSummary]]] = {}
        self._details_cache: dict[str, tuple[float, TracklistDetails]] = {}
        self._rss_cache: tuple[float, list[TracklistSummary]] | None = None

    @property
    def proxy_url(self) -> str:
        return self._proxy_url

    def set_proxy_url(self, raw_url: str) -> None:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            self._proxy_url = ""
            return
        self._proxy_url = validate_proxy_url(cleaned)

    def _pace(self) -> None:
        now = time.monotonic()
        jitter = random.uniform(0.0, 1.5)
        wait_s = max(0.0, self._last_fetch_at + MIN_REQUEST_GAP_S + jitter - now)
        if wait_s > 0:
            time.sleep(wait_s)
        self._last_fetch_at = time.monotonic()

    def _http_request(
        self,
        method: str,
        target_url: str,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        proxies = {"http": self._proxy_url, "https": self._proxy_url} if self._proxy_url else None

        def _do_cffi(use_proxy: bool) -> tuple[int, str, str]:
            assert cffi_requests is not None
            kwargs: dict[str, Any] = {
                "headers": headers,
                "impersonate": "chrome",
                "timeout": 25.0,
                "allow_redirects": True,
            }
            if data is not None:
                kwargs["data"] = data
            if use_proxy and proxies:
                kwargs["proxies"] = proxies
            resp = cffi_requests.request(method, target_url, **kwargs)
            set_cookie = resp.headers.get("set-cookie") or ""
            m_guid = re.search(r"guid=[^;]+", set_cookie)
            if m_guid:
                self._guid_cookie = m_guid.group(0)
            return resp.status_code, str(resp.url or target_url), resp.text

        def _do_httpx(use_proxy: bool) -> tuple[int, str, str]:
            assert httpx is not None
            proxy_arg = self._proxy_url if (use_proxy and self._proxy_url) else None
            with httpx.Client(proxy=proxy_arg, timeout=25.0, follow_redirects=True) as client:
                resp = client.request(method, target_url, headers=headers, data=data)
                set_cookie = resp.headers.get("set-cookie") or ""
                m_guid = re.search(r"guid=[^;]+", set_cookie)
                if m_guid:
                    self._guid_cookie = m_guid.group(0)
                return resp.status_code, str(resp.url or target_url), resp.text

        def _do_urllib() -> tuple[int, str, str]:
            encoded = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
            req = urllib.request.Request(target_url, data=encoded, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    sc = resp.headers.get("Set-Cookie") or ""
                    m_guid = re.search(r"guid=[^;]+", sc)
                    if m_guid:
                        self._guid_cookie = m_guid.group(0)
                    return resp.status, str(resp.geturl() or target_url), resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as http_err:
                return http_err.code, target_url, http_err.read().decode("utf-8", errors="replace")

        runner = _do_cffi if cffi_requests is not None else (_do_httpx if httpx is not None else None)
        if runner is None:
            return _do_urllib()

        try:
            return runner(bool(self._proxy_url))
        except Exception as exc:
            if self._proxy_url:
                print(
                    f"[scraper] Proxy {mask_proxy_url(self._proxy_url)} failed for {target_url} ({exc}), retrying direct..."
                )
                return runner(False)
            raise

    def throttled_fetch(self, target_url: str) -> tuple[int, str, str]:
        with self._lock:
            self._pace()
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.1001tracklists.com/",
                "Upgrade-Insecure-Requests": "1",
            }
            if self._guid_cookie:
                headers["Cookie"] = self._guid_cookie
            return self._http_request("GET", target_url, headers)

    def throttled_post_form(
        self, target_url: str, form_params: dict[str, str], referer_url: str
    ) -> tuple[int, str]:
        with self._lock:
            self._pace()
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "en-US,en;q=0.9",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://www.1001tracklists.com",
                "Referer": referer_url,
            }
            if self._guid_cookie:
                headers["Cookie"] = self._guid_cookie
            status, _final, text = self._http_request("POST", target_url, headers, data=form_params)
            return status, text

    def fetch_rss_tracklists(self, force_refresh: bool = False) -> list[TracklistSummary]:
        if (
            not force_refresh
            and self._rss_cache is not None
            and (time.monotonic() - self._rss_cache[0]) < 15 * 60
        ):
            return self._rss_cache[1]
        try:
            status, _u, xml_body = self.throttled_fetch("https://www.1001tracklists.com/rss/tracklists.xml")
            if 200 <= status < 300 and "<rss" in xml_body:
                parsed = parse_rss_tracklists_xml(xml_body)
                if parsed:
                    self._rss_cache = (time.monotonic(), parsed)
                    return parsed
        except Exception:
            pass
        return self._rss_cache[1] if self._rss_cache else []

    def scrape_listing_page(self, target_url: str) -> tuple[list[TracklistSummary], str]:
        cached = self._listings_cache.get(target_url)
        if cached and (time.monotonic() - cached[0]) < 15 * 60:
            return cached[1], ""
        is_home = target_url == "https://www.1001tracklists.com/"
        if not is_home and time.monotonic() < self._subpage_rate_limited_until:
            if cached:
                return cached[1], ""
            raise RateLimitError(
                "1001Tracklists временно ограничил запросы жанров (антибот-проверка)."
            )
        status, _u, html = self.throttled_fetch(target_url)
        anti_bot_reason = describe_anti_bot_reason(status, html)
        if anti_bot_reason:
            if not is_home:
                self._record_subpage_rate_limit()
            if cached:
                return cached[1], html
            raise RateLimitError(
                f"1001Tracklists временно ограничил доступ ({anti_bot_reason}). Повторите чуть позже."
            )
        if 200 <= status < 300 and not is_home:
            self._subpage_rate_limit_hits = 0
        if status < 200 or status >= 300:
            if cached:
                return cached[1], html
            raise RuntimeError(f"1001tracklists.com вернул HTTP {status}")

        parsed = parse_listing_html(html)
        if parsed:
            self._listings_cache[target_url] = (time.monotonic(), parsed)
            return parsed, html
        if cached:
            return cached[1], html
        return [], html

    def _enrich_homepage_ajax(
        self, html: str, existing: list[TracklistSummary], max_items: int = 55
    ) -> list[TracklistSummary]:
        if not html or not existing:
            return existing
        cap = max(25, min(120, int(max_items)))
        max_pages = max(2, (cap - len(existing)) // 18 + 2)
        try:
            soup = _make_soup(html)
            s_div = soup.select_one("#sDivTracklists")
            o_items = s_div.select(".oItm") if s_div else soup.select(".oItm")
            if not o_items:
                return existing
            pos = len(o_items)
            last_id = str(o_items[-1].get("data-id") or o_items[-1].get("id") or "")
            if not last_id or len(existing) >= cap:
                return existing

            collected = list(existing)
            for _ in range(max_pages):
                if len(collected) >= cap or not last_id:
                    break
                status, text = self.throttled_post_form(
                    "https://www.1001tracklists.com/ajax/get_data.php",
                    {
                        "type": "frontpage",
                        "subtype": "tracklists",
                        "pos": str(pos),
                        "id": last_id,
                        "count": "20",
                        "width": "1440",
                    },
                    "https://www.1001tracklists.com/",
                )
                if status < 200 or status >= 300 or is_anti_bot_response(status, text):
                    break
                payload = json.loads(text)
                if not payload.get("success") or not payload.get("data") or payload.get("end"):
                    break
                frag_html = str(payload["data"])
                more_items = parse_listing_html(frag_html)
                if more_items:
                    collected = merge_summary_lists(collected, more_items)
                frag_soup = _make_soup(frag_html)
                frag_items = frag_soup.select(".oItm") or frag_soup.select("div.bItm")
                if not frag_items:
                    break
                next_last = str(frag_items[-1].get("data-id") or frag_items[-1].get("id") or "")
                if not next_last or next_last == last_id:
                    break
                pos += len(frag_items)
                last_id = next_last
            return collected
        except Exception:
            return existing

    def fetch_latest_tracklists(
        self,
        genre_slug: str = "",
        include_ajax_enrichment: bool = False,
        include_rss: bool = True,
        max_ajax_items: int = 55,
    ) -> list[TracklistSummary]:
        clean_genre = re.sub(r"[^a-z0-9-]", "", genre_slug or "", flags=re.I)
        if clean_genre:
            archive_filtered: list[TracklistSummary] = []
            if include_rss:
                rss_items = self.fetch_rss_tracklists()
                archive_filtered = [it for it in rss_items if matches_genre_filter(it, clean_genre)]
            try:
                genre_url = f"https://www.1001tracklists.com/genre/{clean_genre}/index.html"
                genre_items, _ = self.scrape_listing_page(genre_url)
                return merge_summary_lists(genre_items, archive_filtered) if archive_filtered else genre_items
            except Exception:
                if archive_filtered:
                    return archive_filtered
                raise

        home_items: list[TracklistSummary] = []
        home_html = ""
        home_err: Exception | None = None
        try:
            home_items, home_html = self.scrape_listing_page("https://www.1001tracklists.com/")
        except Exception as exc:
            home_err = exc

        if include_ajax_enrichment and home_items and len(home_items) < max_ajax_items:
            home_items = self._enrich_homepage_ajax(home_html, home_items, max_items=max_ajax_items)

        if not include_rss:
            if not home_items and home_err is not None:
                raise home_err
            return home_items

        rss_items = self.fetch_rss_tracklists()
        if not home_items and not rss_items and home_err is not None:
            raise home_err

        return merge_summary_lists(home_items, rss_items)

    def _record_subpage_rate_limit(self) -> int:
        self._subpage_rate_limit_hits = min(self._subpage_rate_limit_hits + 1, 4)
        # Escalating cooldown so repeated hits let 1001Tracklists' IP overuse window expire cleanly:
        # 15m -> 30m -> 60m -> 60m
        cooldown_s = min(60 * 60, (15 * 60) * (2 ** (self._subpage_rate_limit_hits - 1)))
        self._subpage_rate_limited_until = time.monotonic() + cooldown_s
        return cooldown_s

    def rate_limit_remaining_seconds(self) -> float:
        return max(0.0, self._subpage_rate_limited_until - time.monotonic())

    def fetch_tracklist_details(self, raw_url: str, force_refresh: bool = False) -> TracklistDetails:
        safe_url = assert_safe_tracklist_url(raw_url)
        cached = self._details_cache.get(safe_url)
        if not force_refresh and cached and (time.monotonic() - cached[0]) < 2 * 60 * 60:
            return TracklistDetails(
                **{**cached[1].__dict__, "tracks": sanitize_tracklist_cues(cached[1].tracks)}
            )

        if time.monotonic() < self._subpage_rate_limited_until:
            if cached:
                return cached[1]
            raise RateLimitError(
                "1001Tracklists временно ограничил загрузку страниц треклистов (антибот-проверка)."
            )

        status, final_url, html = self.throttled_fetch(safe_url)
        is_overuse = "limited due to overuse" in html.lower()
        if status == 429 and not is_overuse and "turnstile-container" not in html:
            print(f"[scraper] Soft rate limit (HTTP {status}) for {safe_url}; retrying once after 10s...")
            time.sleep(10.0)
            status, final_url, html = self.throttled_fetch(safe_url)

        anti_bot_reason = describe_anti_bot_reason(status, html)
        if anti_bot_reason:
            is_turnstile = status == 206 or "turnstile" in anti_bot_reason.lower()
            if is_turnstile and not is_overuse:
                from .browser_fetcher import fetch_html_with_browser, is_browser_fallback_available

                if is_browser_fallback_available():
                    print(
                        f"[scraper] Turnstile ({anti_bot_reason}) on {safe_url}; "
                        f"trying Camoufox browser fallback..."
                    )
                    try:
                        b_status, b_final_url, b_html = fetch_html_with_browser(
                            safe_url, proxy_url=self._proxy_url
                        )
                        b_reason = describe_anti_bot_reason(b_status, b_html)
                        if not b_reason and 200 <= b_status < 300:
                            status, final_url, html = b_status, b_final_url, b_html
                            anti_bot_reason = ""
                            print(
                                f"[scraper] Camoufox resolved {safe_url} "
                                f"(len={len(html)}, tlpItem={html.count('tlpItem')})"
                            )
                        else:
                            print(
                                f"[scraper] Camoufox still blocked on {safe_url}: "
                                f"{b_reason or f'HTTP {b_status}'}"
                            )
                    except Exception as b_exc:
                        print(f"[scraper] Camoufox fallback error on {safe_url}: {b_exc}")

        if anti_bot_reason:
            self._record_subpage_rate_limit()
            if cached:
                return cached[1]
            raise RateLimitError(
                f"1001Tracklists временно ограничил загрузку треклиста ({anti_bot_reason})."
            )

        if status < 200 or status >= 300:
            if cached:
                return cached[1]
            raise RuntimeError(f"Не удалось загрузить страницу треклиста (HTTP {status})")

        self._subpage_rate_limit_hits = 0
        assert_safe_tracklist_url(final_url)
        details = parse_tracklist_details_html(html, final_url)
        self._details_cache[safe_url] = (time.monotonic(), details)
        self._details_cache[final_url] = (time.monotonic(), details)
        return details
