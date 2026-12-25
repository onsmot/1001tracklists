"""1001Tracklists HTTP client with pacing, caching, and escalating anti-bot cooldown.

All HTML/XML/Mixcloud parsing lives in :mod:`backend.modules.catalog.parsing` and is
re-exported here so existing imports continue to work unchanged.
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from backend.core import env_bool, redact_secrets

logger = logging.getLogger("scraper")

HOURLY_WINDOW_S = 3600.0
DEFAULT_HOURLY_REQUEST_BUDGET = 12
ANTI_BOT_RECENT_WINDOW_S = 3600.0
POST_CAMOUFOX_REST_S = 5 * 60.0
OVERUSE_COOLDOWN_STEPS_S = (45 * 60, 120 * 60, 180 * 60)
CHALLENGE_COOLDOWN_STEPS_S = (15 * 60, 30 * 60, 60 * 60)
PROXY_CIRCUIT_BREAKER_THRESHOLD = 3
PROXY_CIRCUIT_BREAKER_BASE_S = 5 * 60.0
PROXY_CIRCUIT_BREAKER_MAX_S = 10 * 60.0

try:
    from curl_cffi import requests as cffi_requests  # type: ignore
except ImportError:  # pragma: no cover
    cffi_requests = None  # type: ignore

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

from backend.core import TracklistDetails, TracklistSummary

from ..parsing import (  # noqa: F401 - re-exported for compatibility
    _DISCOVER_GENRE_SLUGS,
    _MIXCLOUD_RESERVED_SEGMENTS,
    ALLOWED_TRACKLIST_HOSTS,
    MIN_REQUEST_GAP_S,
    USER_AGENT,
    BeautifulSoup,
    RateLimitError,
    _clean_text,
    _extract_media_sources,
    _infer_audio_status,
    _make_soup,
    _merge_one_summary,
    _normalize_mixcloud_url,
    assert_safe_tracklist_url,
    classify_challenge_type,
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

    def __init__(
        self, proxy_url: str = "", hourly_budget: int = DEFAULT_HOURLY_REQUEST_BUDGET
    ) -> None:
        self._proxy_url = ""
        self.set_proxy_url(proxy_url)
        self._lock = threading.Lock()
        self._last_fetch_at = 0.0
        self._cookies: dict[str, str] = {}
        self._browser_user_agent = ""
        self._subpage_rate_limited_until = 0.0
        self._subpage_rate_limit_hits = 0
        self._last_anti_bot_reason = ""
        self._last_anti_bot_at = 0.0
        self._post_camoufox_rest_until = 0.0
        self._hourly_budget = max(1, int(hourly_budget))
        self._request_timestamps: deque[float] = deque()
        self._consecutive_proxy_errors = 0
        self._proxy_breaker_trips = 0
        self._proxy_cooldown_until = 0.0
        self._listings_cache: dict[str, tuple[float, list[TracklistSummary]]] = {}
        self._details_cache: dict[str, tuple[float, TracklistDetails]] = {}
        self._rss_cache: tuple[float, list[TracklistSummary]] | None = None
        self._metrics_lock = threading.Lock()
        self._role_local = threading.local()
        self._req_counts: dict[tuple[str, str, str], int] = {}
        self._camoufox_counts: dict[tuple[str, str], int] = {}

    def current_role(self) -> str:
        """Return the active caller role (``collector``, ``enricher``, ``tracked``, ``publisher``, or ``manual``)."""
        return str(getattr(self._role_local, "role", "") or "general")

    @contextmanager
    def role_scope(self, role: str) -> Iterator[None]:
        """Temporarily bind *role* to the current thread for scraper logs and metrics."""
        prev = getattr(self._role_local, "role", None)
        self._role_local.role = role
        try:
            yield
        finally:
            self._role_local.role = prev

    def _prune_request_timestamps_locked(self, now: float) -> None:
        cutoff = now - HOURLY_WINDOW_S
        while self._request_timestamps and self._request_timestamps[0] <= cutoff:
            self._request_timestamps.popleft()

    def _record_request_attempt(self) -> None:
        now = time.monotonic()
        with self._metrics_lock:
            self._prune_request_timestamps_locked(now)
            self._request_timestamps.append(now)

    def hourly_budget_remaining(self) -> int:
        """Return remaining outgoing requests allowed in the current sliding 1-hour window."""
        now = time.monotonic()
        with self._metrics_lock:
            self._prune_request_timestamps_locked(now)
            return max(0, self._hourly_budget - len(self._request_timestamps))

    def hourly_budget_wait_seconds(self) -> float:
        """Return seconds until the next outgoing request slot opens in the 1-hour window."""
        now = time.monotonic()
        with self._metrics_lock:
            self._prune_request_timestamps_locked(now)
            if len(self._request_timestamps) < self._hourly_budget:
                return 0.0
            oldest = self._request_timestamps[0]
            return max(0.0, (oldest + HOURLY_WINDOW_S) - now)

    def had_recent_anti_bot(self, window_s: float = ANTI_BOT_RECENT_WINDOW_S) -> bool:
        """Return True if a Turnstile, rate-limit, or overuse event occurred within *window_s*."""
        last_at = self._last_anti_bot_at
        if last_at <= 0.0:
            return False
        return (time.monotonic() - last_at) < max(0.0, float(window_s))

    def _record_http_outcome(
        self, role: str, route: str, status_code: int, body: str
    ) -> None:
        challenge = classify_challenge_type(status_code, body)
        lowered = (body or "").lower()
        if "limited due to overuse" in lowered or challenge == "overuse":
            outcome = "overuse"
        elif status_code == 429 or challenge == "rate_limit":
            outcome = "rate_limit"
        elif challenge:
            outcome = "turnstile"
        elif 200 <= status_code < 300:
            outcome = "ok"
        else:
            outcome = "http_error"
        now = time.monotonic()
        with self._metrics_lock:
            key = (role, route, outcome)
            self._req_counts[key] = self._req_counts.get(key, 0) + 1
            if outcome in ("overuse", "rate_limit", "turnstile"):
                self._last_anti_bot_at = now
            if route == "proxy":
                self._consecutive_proxy_errors = 0
                self._proxy_breaker_trips = 0

    def _record_proxy_error(self, role: str) -> None:
        now = time.monotonic()
        trip_cooldown_s = 0.0
        with self._metrics_lock:
            key = (role, "proxy", "proxy_error")
            self._req_counts[key] = self._req_counts.get(key, 0) + 1
            self._consecutive_proxy_errors += 1
            if self._consecutive_proxy_errors >= PROXY_CIRCUIT_BREAKER_THRESHOLD:
                self._proxy_breaker_trips = min(self._proxy_breaker_trips + 1, 2)
                trip_cooldown_s = min(
                    PROXY_CIRCUIT_BREAKER_MAX_S,
                    PROXY_CIRCUIT_BREAKER_BASE_S * self._proxy_breaker_trips,
                )
                self._proxy_cooldown_until = max(
                    self._proxy_cooldown_until, now + trip_cooldown_s
                )
                self._consecutive_proxy_errors = 0
        if trip_cooldown_s > 0:
            logger.warning(
                "Proxy circuit-breaker tripped (%d consecutive errors, role=%s, via=%s); paused ~%sm",
                PROXY_CIRCUIT_BREAKER_THRESHOLD,
                role,
                self.route_label(),
                max(1, (int(trip_cooldown_s) + 59) // 60),
            )

    def _record_camoufox_outcome(self, role: str, outcome: str) -> None:
        now = time.monotonic()
        with self._metrics_lock:
            key = (role, outcome)
            self._camoufox_counts[key] = self._camoufox_counts.get(key, 0) + 1
            if outcome in ("resolved", "blocked", "overuse"):
                self._last_anti_bot_at = now

    def metrics_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe copy of HTTP and Camoufox outcome counters."""
        with self._metrics_lock:
            return {
                "requests": dict(self._req_counts),
                "camoufox": dict(self._camoufox_counts),
            }

    def route_label(self) -> str:
        """Return masked proxy label or ``'direct'`` for safe diagnostic logging."""
        return mask_proxy_url(self._proxy_url) if self._proxy_url else "direct"

    def _format_cooldown_message(self, scope: str) -> str:
        now = time.monotonic()
        rem_min = max(1, (int(self.rate_limit_remaining_seconds()) + 59) // 60)
        if now < self._subpage_rate_limited_until:
            if self._last_anti_bot_reason:
                return f"1001Tracklists на паузе (~{rem_min} мин) после: {self._last_anti_bot_reason}."
            return (
                f"1001Tracklists временно ограничил {scope} "
                f"(пауза ~{rem_min} мин, антибот-проверка)."
            )
        if now < self._proxy_cooldown_until:
            return (
                f"Прокси на паузе (~{rem_min} мин) после серии транспортных ошибок "
                f"(circuit-breaker)."
            )
        if now < self._post_camoufox_rest_until:
            return (
                f"1001Tracklists на паузе (~{rem_min} мин) — отдых после обхода Camoufox."
            )
        if self.hourly_budget_wait_seconds() > 0:
            return (
                f"Достигнут часовой лимит запросов к 1001Tracklists "
                f"({self._hourly_budget}/ч, пауза ~{rem_min} мин)."
            )
        return (
            f"1001Tracklists временно ограничил {scope} "
            f"(пауза ~{rem_min} мин, антибот-проверка)."
        )

    def _capture_cookies(
        self, resp_cookies: Any = None, set_cookie_headers: list[str] | None = None
    ) -> None:
        if resp_cookies is not None:
            try:
                items = resp_cookies.items() if hasattr(resp_cookies, "items") else []
                for k, v in items:
                    name = str(k or "").strip()
                    val = str(v or "")
                    if name and val:
                        self._cookies[name] = val
            except Exception as exc:
                logger.debug("Failed to read response cookies: %s", exc)
        for raw_sc in set_cookie_headers or []:
            first_part = raw_sc.split(";", 1)[0].strip()
            if "=" not in first_part:
                continue
            name, val = first_part.split("=", 1)
            name = name.strip()
            val = val.strip()
            if name and val:
                self._cookies[name] = val

    def _build_cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _effective_request_profile(self) -> tuple[str, str]:
        """Return ``(impersonate, user_agent)`` keeping UA aligned with ``cf_clearance``."""
        if self._cookies.get("cf_clearance") and self._browser_user_agent:
            impersonate = (
                "firefox" if "firefox" in self._browser_user_agent.lower() else "chrome"
            )
            return impersonate, self._browser_user_agent
        return "chrome", USER_AGENT

    def _clear_cf_clearance(self, reason: str = "") -> None:
        had_clearance = bool(self._cookies.pop("cf_clearance", None))
        had_ua = bool(self._browser_user_agent)
        self._browser_user_agent = ""
        if had_clearance or had_ua:
            logger.info(
                "Cleared cf_clearance session (reason=%s)",
                reason or "unspecified",
            )

    def _apply_browser_session(self, proxy_url: str) -> None:
        from .browser_fetcher import get_last_browser_session_cookies

        session = get_last_browser_session_cookies(proxy_url=proxy_url)
        cookies = session.get("cookies")
        if isinstance(cookies, dict) and cookies:
            for k, v in cookies.items():
                name = str(k or "").strip()
                val = str(v or "")
                if name and val:
                    self._cookies[name] = val
            ua = str(session.get("user_agent") or "").strip()
            if ua:
                self._browser_user_agent = ua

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
        proxies = (
            {"http": self._proxy_url, "https": self._proxy_url}
            if self._proxy_url
            else None
        )
        impersonate_target, _ = self._effective_request_profile()

        def _do_cffi(use_proxy: bool) -> tuple[int, str, str]:
            assert cffi_requests is not None
            kwargs: dict[str, Any] = {
                "headers": headers,
                "impersonate": impersonate_target,
                "timeout": 25.0,
                "allow_redirects": True,
            }
            if data is not None:
                kwargs["data"] = data
            if use_proxy and proxies:
                kwargs["proxies"] = proxies
            try:
                resp = cffi_requests.request(method, target_url, **kwargs)
            except Exception as imp_exc:
                msg = str(imp_exc).lower()
                if impersonate_target == "firefox" and (
                    "impersonat" in msg or "browser" in msg or "not supported" in msg
                ):
                    self._clear_cf_clearance(reason="firefox_impersonation_unsupported")
                    kwargs["impersonate"] = "chrome"
                    kwargs["headers"] = {**headers, "User-Agent": USER_AGENT}
                    resp = cffi_requests.request(method, target_url, **kwargs)
                else:
                    raise
            sc = resp.headers.get("set-cookie") or ""
            self._capture_cookies(getattr(resp, "cookies", None), [sc] if sc else None)
            return resp.status_code, str(resp.url or target_url), resp.text

        def _do_httpx(use_proxy: bool) -> tuple[int, str, str]:
            assert httpx is not None
            proxy_arg = self._proxy_url if (use_proxy and self._proxy_url) else None
            with httpx.Client(
                proxy=proxy_arg, timeout=25.0, follow_redirects=True
            ) as client:
                resp = client.request(method, target_url, headers=headers, data=data)
                sc_list = (
                    resp.headers.get_list("set-cookie")
                    if hasattr(resp.headers, "get_list")
                    else (
                        [resp.headers.get("set-cookie")]
                        if resp.headers.get("set-cookie")
                        else []
                    )
                )
                self._capture_cookies(
                    getattr(resp, "cookies", None), [x for x in sc_list if x]
                )
                return resp.status_code, str(resp.url or target_url), resp.text

        def _do_urllib() -> tuple[int, str, str]:
            encoded = (
                urllib.parse.urlencode(data).encode("utf-8")
                if data is not None
                else None
            )
            req = urllib.request.Request(
                target_url, data=encoded, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=25.0) as resp:
                    sc_list = resp.headers.get_all("Set-Cookie") or []
                    self._capture_cookies(None, sc_list)
                    return (
                        resp.status,
                        str(resp.geturl() or target_url),
                        resp.read().decode("utf-8", errors="replace"),
                    )
            except urllib.error.HTTPError as http_err:
                return (
                    http_err.code,
                    target_url,
                    http_err.read().decode("utf-8", errors="replace"),
                )

        via = self.route_label()
        role = self.current_role()
        runner = (
            _do_cffi
            if cffi_requests is not None
            else (_do_httpx if httpx is not None else None)
        )
        if runner is None:
            self._record_request_attempt()
            code, final_u, body = _do_urllib()
            self._record_http_outcome(role, "direct", code, body)
            logger.info(
                "%s %s -> HTTP %s (%d bytes, role=%s, via=direct)",
                method,
                target_url,
                code,
                len(body),
                role,
            )
            return code, final_u, body

        used_proxy = bool(self._proxy_url)
        route = "proxy" if used_proxy else "direct"
        self._record_request_attempt()
        try:
            code, final_u, body = runner(used_proxy)
            self._record_http_outcome(role, route, code, body)
            logger.info(
                "%s %s -> HTTP %s (%d bytes, role=%s, via=%s)",
                method,
                target_url,
                code,
                len(body),
                role,
                via,
            )
            return code, final_u, body
        except Exception as exc:
            allow_direct = env_bool("ALLOW_DIRECT_PROXY_FALLBACK", False)
            if self._proxy_url:
                self._record_proxy_error(role)
            if self._proxy_url and allow_direct:
                logger.warning(
                    "Proxy %s failed for %s (role=%s, %s), retrying direct...",
                    via,
                    target_url,
                    role,
                    redact_secrets(str(exc)),
                )
                code, final_u, body = runner(False)
                self._record_http_outcome(role, "direct", code, body)
                logger.info(
                    "%s %s -> HTTP %s (%d bytes, role=%s, via=direct-fallback)",
                    method,
                    target_url,
                    code,
                    len(body),
                    role,
                )
                return code, final_u, body
            if self._proxy_url:
                logger.warning(
                    "Proxy %s failed for %s (role=%s, %s); direct VPS IP fallback disabled "
                    "(set ALLOW_DIRECT_PROXY_FALLBACK=1 to override).",
                    via,
                    target_url,
                    role,
                    redact_secrets(str(exc)),
                )
            raise

    def throttled_fetch(self, target_url: str) -> tuple[int, str, str]:
        with self._lock:
            self._pace()
            _, effective_ua = self._effective_request_profile()
            headers = {
                "User-Agent": effective_ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.1001tracklists.com/",
                "Upgrade-Insecure-Requests": "1",
            }
            cookie_header = self._build_cookie_header()
            if cookie_header:
                headers["Cookie"] = cookie_header
            return self._http_request("GET", target_url, headers)

    def throttled_post_form(
        self, target_url: str, form_params: dict[str, str], referer_url: str
    ) -> tuple[int, str]:
        with self._lock:
            self._pace()
            _, effective_ua = self._effective_request_profile()
            headers = {
                "User-Agent": effective_ua,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "en-US,en;q=0.9",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://www.1001tracklists.com",
                "Referer": referer_url,
            }
            cookie_header = self._build_cookie_header()
            if cookie_header:
                headers["Cookie"] = cookie_header
            status, _final, text = self._http_request(
                "POST", target_url, headers, data=form_params
            )
            return status, text

    def fetch_rss_tracklists(
        self, force_refresh: bool = False
    ) -> list[TracklistSummary]:
        if (
            not force_refresh
            and self._rss_cache is not None
            and (time.monotonic() - self._rss_cache[0]) < 15 * 60
        ):
            return self._rss_cache[1]
        try:
            with self.role_scope("collector"):
                status, _u, xml_body = self.throttled_fetch(
                    "https://www.1001tracklists.com/rss/tracklists.xml"
                )
            if 200 <= status < 300 and "<rss" in xml_body:
                parsed = parse_rss_tracklists_xml(xml_body)
                if parsed:
                    self._rss_cache = (time.monotonic(), parsed)
                    return parsed
        except Exception as exc:
            logger.warning(
                "RSS feed fetch failed, using cached entries: %s",
                redact_secrets(str(exc)),
            )
        return self._rss_cache[1] if self._rss_cache else []

    def scrape_listing_page(
        self, target_url: str
    ) -> tuple[list[TracklistSummary], str]:
        cached = self._listings_cache.get(target_url)
        if cached and (time.monotonic() - cached[0]) < 15 * 60:
            return cached[1], ""
        is_home = target_url == "https://www.1001tracklists.com/"
        if not is_home and self.rate_limit_remaining_seconds() > 0:
            if cached:
                return cached[1], ""
            raise RateLimitError(self._format_cooldown_message("запросы жанров"))
        with self.role_scope("collector"):
            status, _u, html = self.throttled_fetch(target_url)
        anti_bot_reason = describe_anti_bot_reason(status, html)
        if anti_bot_reason:
            if not is_home:
                cooldown_s = self._record_subpage_rate_limit(anti_bot_reason)
                cooldown_min = max(1, (cooldown_s + 59) // 60)
                logger.warning(
                    "Anti-bot on %s role=collector via=%s: %s; paused ~%sm",
                    target_url,
                    self.route_label(),
                    anti_bot_reason,
                    cooldown_min,
                )
            else:
                logger.warning(
                    "Anti-bot on %s role=collector via=%s: %s",
                    target_url,
                    self.route_label(),
                    anti_bot_reason,
                )
            if cached:
                return cached[1], html
            raise RateLimitError(
                f"1001Tracklists временно ограничил доступ ({anti_bot_reason}). Повторите чуть позже."
            )
        if 200 <= status < 300 and not is_home:
            self._subpage_rate_limit_hits = 0
            self._last_anti_bot_reason = ""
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
            with self.role_scope("collector"):
                return self._enrich_homepage_ajax_inner(html, existing, cap, max_pages)
        except Exception as exc:
            logger.warning("Homepage AJAX enrichment failed, using %d initial items: %s", len(existing), exc)
            return existing

    def _enrich_homepage_ajax_inner(
        self, html: str, existing: list[TracklistSummary], cap: int, max_pages: int
    ) -> list[TracklistSummary]:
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
                if (
                    not payload.get("success")
                    or not payload.get("data")
                    or payload.get("end")
                ):
                    break
                frag_html = str(payload["data"])
                more_items = parse_listing_html(frag_html)
                if more_items:
                    collected = merge_summary_lists(collected, more_items)
                frag_soup = _make_soup(frag_html)
                frag_items = frag_soup.select(".oItm") or frag_soup.select("div.bItm")
                if not frag_items:
                    break
                next_last = str(
                    frag_items[-1].get("data-id") or frag_items[-1].get("id") or ""
                )
                if not next_last or next_last == last_id:
                    break
                pos += len(frag_items)
                last_id = next_last
            return collected
        except Exception as exc:
            logger.warning("Homepage AJAX pagination stopped early, keeping %d initial items: %s", len(existing), exc)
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
                archive_filtered = [
                    it for it in rss_items if matches_genre_filter(it, clean_genre)
                ]
            try:
                genre_url = (
                    f"https://www.1001tracklists.com/genre/{clean_genre}/index.html"
                )
                genre_items, _ = self.scrape_listing_page(genre_url)
                return (
                    merge_summary_lists(genre_items, archive_filtered)
                    if archive_filtered
                    else genre_items
                )
            except Exception as exc:
                if archive_filtered:
                    logger.warning(
                        "Genre listing scrape failed slug=%s, falling back to %d RSS items: %s",
                        clean_genre,
                        len(archive_filtered),
                        exc,
                    )
                    return archive_filtered
                raise

        home_items: list[TracklistSummary] = []
        home_html = ""
        home_err: Exception | None = None
        try:
            home_items, home_html = self.scrape_listing_page(
                "https://www.1001tracklists.com/"
            )
        except Exception as exc:
            home_err = exc

        if include_ajax_enrichment and home_items and len(home_items) < max_ajax_items:
            home_items = self._enrich_homepage_ajax(
                home_html, home_items, max_items=max_ajax_items
            )

        if not include_rss:
            if not home_items and home_err is not None:
                raise home_err
            return home_items

        rss_items = self.fetch_rss_tracklists()
        if not home_items and not rss_items and home_err is not None:
            raise home_err

        return merge_summary_lists(home_items, rss_items)

    def _record_subpage_rate_limit(self, reason: str = "") -> int:
        self._subpage_rate_limit_hits = min(self._subpage_rate_limit_hits + 1, 3)
        is_overuse = "overuse" in (reason or "").lower()
        steps = OVERUSE_COOLDOWN_STEPS_S if is_overuse else CHALLENGE_COOLDOWN_STEPS_S
        # Overuse escalates 45m -> 2h -> 3h; other anti-bot hits escalate 15m -> 30m -> 60m.
        cooldown_s = steps[min(self._subpage_rate_limit_hits - 1, len(steps) - 1)]
        now = time.monotonic()
        self._subpage_rate_limited_until = max(
            self._subpage_rate_limited_until, now + cooldown_s
        )
        self._last_anti_bot_at = now
        if reason:
            self._last_anti_bot_reason = reason
        return cooldown_s

    def rate_limit_remaining_seconds(self) -> float:
        now = time.monotonic()
        return max(
            0.0,
            self._subpage_rate_limited_until - now,
            self._proxy_cooldown_until - now,
            self._post_camoufox_rest_until - now,
            self.hourly_budget_wait_seconds(),
        )

    def fetch_tracklist_details(
        self, raw_url: str, force_refresh: bool = False
    ) -> TracklistDetails:
        safe_url = assert_safe_tracklist_url(raw_url)
        cached = self._details_cache.get(safe_url)
        if (
            not force_refresh
            and cached
            and (time.monotonic() - cached[0]) < 2 * 60 * 60
        ):
            return TracklistDetails(
                **{
                    **cached[1].__dict__,
                    "tracks": sanitize_tracklist_cues(cached[1].tracks),
                }
            )

        if self.rate_limit_remaining_seconds() > 0:
            if cached:
                return cached[1]
            raise RateLimitError(
                self._format_cooldown_message("загрузку страниц треклистов")
            )

        role = self.current_role()
        if role == "general":
            role = "enricher"
        with self.role_scope(role):
            status, final_url, html = self.throttled_fetch(safe_url)
            is_overuse = "limited due to overuse" in html.lower()
            if status == 429 and not is_overuse and "turnstile-container" not in html:
                logger.info(
                    "Soft rate limit (HTTP %s) for %s (role=%s); retrying once after 10s...",
                    status,
                    safe_url,
                    role,
                )
                time.sleep(10.0)
                status, final_url, html = self.throttled_fetch(safe_url)

            challenge_type = classify_challenge_type(status, html)
            anti_bot_reason = describe_anti_bot_reason(status, html)
            via = self.route_label()
            if anti_bot_reason:
                http_reason = anti_bot_reason
                # A challenged response means any previously cached cf_clearance is invalid.
                if self._cookies.get("cf_clearance"):
                    self._clear_cf_clearance(reason=challenge_type or anti_bot_reason)
                is_browser_challenge = challenge_type in (
                    "turnstile_widget",
                    "managed_challenge",
                    "js_forward",
                    "partial_206",
                )
                if is_browser_challenge and not is_overuse:
                    from .browser_fetcher import (
                        fetch_html_with_browser,
                        is_browser_fallback_available,
                    )

                    if is_browser_fallback_available():
                        logger.info(
                            "Challenge (%s) on %s role=%s via=%s; trying Camoufox browser fallback...",
                            http_reason,
                            safe_url,
                            role,
                            via,
                        )
                        try:
                            b_status, b_final_url, b_html = fetch_html_with_browser(
                                safe_url, proxy_url=self._proxy_url
                            )
                            b_reason = describe_anti_bot_reason(b_status, b_html)
                            if not b_reason and 200 <= b_status < 300:
                                status, final_url, html = b_status, b_final_url, b_html
                                anti_bot_reason = ""
                                self._apply_browser_session(self._proxy_url)
                                self._record_camoufox_outcome(role, "resolved")
                                self._post_camoufox_rest_until = max(
                                    self._post_camoufox_rest_until,
                                    time.monotonic() + POST_CAMOUFOX_REST_S,
                                )
                                logger.info(
                                    "Camoufox resolved %s role=%s via=%s (len=%s, tlpItem=%s, cf_clearance=%s); resting %sm before next request",
                                    safe_url,
                                    role,
                                    via,
                                    len(html),
                                    html.count("tlpItem"),
                                    "yes"
                                    if self._cookies.get("cf_clearance")
                                    else "no",
                                    int(POST_CAMOUFOX_REST_S // 60),
                                )
                            else:
                                actual_reason = b_reason or f"HTTP {b_status}"
                                anti_bot_reason = (
                                    f"HTTP: {http_reason} → Camoufox: {actual_reason}"
                                )
                                self._record_camoufox_outcome(
                                    role,
                                    "overuse"
                                    if "overuse" in actual_reason.lower()
                                    else "blocked",
                                )
                                logger.warning(
                                    "Camoufox still blocked on %s role=%s via=%s: %s",
                                    safe_url,
                                    role,
                                    via,
                                    anti_bot_reason,
                                )
                        except Exception as b_exc:
                            exc_brief = f"{type(b_exc).__name__}: {str(b_exc)[:120]}"
                            anti_bot_reason = (
                                f"HTTP: {http_reason} → Camoufox error: {exc_brief}"
                            )
                            self._record_camoufox_outcome(role, "error")
                            logger.warning(
                                "Camoufox fallback error on %s role=%s via=%s: %s",
                                safe_url,
                                role,
                                via,
                                b_exc,
                            )
                    else:
                        logger.info(
                            "Challenge (%s) on %s role=%s via=%s; Camoufox fallback unavailable.",
                            http_reason,
                            safe_url,
                            role,
                            via,
                        )

        if anti_bot_reason:
            self._record_subpage_rate_limit(anti_bot_reason)
            if cached:
                return cached[1]
            raise RateLimitError(
                f"1001Tracklists временно ограничил загрузку треклиста ({anti_bot_reason})."
            )

        if status < 200 or status >= 300:
            if cached:
                return cached[1]
            raise RuntimeError(
                f"Не удалось загрузить страницу треклиста (HTTP {status})"
            )

        self._subpage_rate_limit_hits = 0
        self._last_anti_bot_reason = ""
        assert_safe_tracklist_url(final_url)
        details = parse_tracklist_details_html(html, final_url)
        self._details_cache[safe_url] = (time.monotonic(), details)
        self._details_cache[final_url] = (time.monotonic(), details)
        return details
