"""Optional Camoufox browser fallback for Cloudflare Turnstile / Managed Challenge pages.

Used exclusively when fast HTTP scraping (``curl_cffi``) receives a Turnstile,
Managed Challenge, or HTTP 206 anti-bot response on a 1001Tracklists subpage.
Runs a real anti-detect Firefox engine inside Xvfb (``headless="virtual"``)
routed through the same HTTP proxy so interactive and invisible challenges can
resolve, records challenge diagnostics on failure, and captures session cookies
(including ``cf_clearance`` and ``guid``) + User-Agent for safe reuse by
:class:`~backend.modules.catalog.scraping.scraper.ScraperClient`.

The ``camoufox`` package is imported lazily so lightweight environments (tests,
GitHub Actions collector) keep working with zero extra dependencies.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

from backend.core import env_bool

from ..parsing import classify_challenge_type, is_anti_bot_response

logger = logging.getLogger("browser_fetcher")

_BROWSER_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()

# Latest cookies / UA captured from a resolved Camoufox page, keyed by proxy.
_LAST_SESSION: dict[str, Any] = {
    "cookies": {},
    "user_agent": "",
    "proxy_url": "",
    "updated_at": 0.0,
}

_TURNSTILE_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'
_TURNSTILE_SELECTOR = (
    '.turnstile-container, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]'
)

_MAX_TURNSTILE_CLICKS = 3
_CLICK_RETRY_INTERVAL_S = 6.0
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)

# Playwright error substrings that mean the page/browser is gone and no amount
# of polling will help — bail out of the wait loop immediately.
_FATAL_PAGE_ERRORS = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "connection closed",
)


def _camoucat_base_url() -> str:
    return (os.environ.get("CAMOUCAT_BASE_URL") or "").strip().rstrip("/")


def is_browser_fallback_available() -> bool:
    """Return ``True`` when Camoucat/Camoufox fallback is enabled and configured or installed."""
    if not env_bool("ENABLE_BROWSER_FALLBACK", True):
        return False
    if _camoucat_base_url():
        return True
    return (
        importlib.util.find_spec("camoufox") is not None
        or importlib.util.find_spec("camoucat") is not None
    )


def get_last_browser_session_cookies(proxy_url: str = "") -> dict[str, Any]:
    """Return a copy of the latest captured Camoufox cookies/UA for *proxy_url*."""
    with _SESSION_LOCK:
        if (
            not _LAST_SESSION["cookies"]
            or _LAST_SESSION["proxy_url"] != (proxy_url or "").strip()
        ):
            return {"cookies": {}, "user_agent": "", "proxy_url": "", "updated_at": 0.0}
        return {
            "cookies": dict(_LAST_SESSION["cookies"]),
            "user_agent": str(_LAST_SESSION["user_agent"] or ""),
            "proxy_url": str(_LAST_SESSION["proxy_url"] or ""),
            "updated_at": float(_LAST_SESSION["updated_at"] or 0.0),
        }


def _save_browser_session_cookies(
    *,
    cookies: dict[str, str],
    user_agent: str,
    proxy_url: str,
) -> None:
    if not cookies:
        return
    with _SESSION_LOCK:
        _LAST_SESSION["cookies"] = dict(cookies)
        _LAST_SESSION["user_agent"] = user_agent
        _LAST_SESSION["proxy_url"] = (proxy_url or "").strip()
        _LAST_SESSION["updated_at"] = time.time()


def _extract_cookies_dict(page) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Read 1001Tracklists cookies from the Playwright browser context safely."""
    try:
        ctx = getattr(page, "context", None)
        if ctx is None or not callable(getattr(ctx, "cookies", None)):
            return {}, []
        raw_cookies = ctx.cookies(
            ["https://www.1001tracklists.com", "https://1001tracklists.com"]
        )
        if not isinstance(raw_cookies, list):
            return {}, []
        parsed: dict[str, str] = {}
        for item in raw_cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "")
            if name and value:
                parsed[name] = value
        return parsed, raw_cookies
    except Exception as exc:
        logger.debug("Failed to read browser cookies: %s", exc)
        return {}, []


def _extract_user_agent(page) -> str:
    try:
        if callable(getattr(page, "evaluate", None)):
            ua = page.evaluate("() => navigator.userAgent")
            if isinstance(ua, str):
                return ua.strip()
    except Exception as exc:
        logger.debug("Failed to read browser userAgent: %s", exc)
    return ""


def diagnose_challenge_html(
    status: int,
    html: str,
    *,
    cookies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return structured diagnostic metadata for a blocked/challenged response."""
    body = html or ""
    body_low = body.lower()
    title_match = _TITLE_RE.search(body)
    title = (
        re.sub(r"\s+", " ", title_match.group(1)).strip()[:80] if title_match else ""
    )
    has_cf_clearance = any(
        isinstance(c, dict)
        and str(c.get("name") or "") == "cf_clearance"
        and bool(c.get("value"))
        for c in (cookies or [])
    )
    challenge_type = classify_challenge_type(status, body) or "none"
    return {
        "status": int(status),
        "challenge_type": challenge_type,
        "title": title,
        "html_len": len(body),
        "has_cf_clearance": has_cf_clearance,
        "has_turnstile_iframe": "challenges.cloudflare.com" in body_low,
        "has_tlp_item": "tlpItem" in body,
    }


def parse_proxy_for_playwright(raw_url: str) -> dict[str, str] | None:
    """Convert ``http://[user:pass@]host:port`` into a Playwright proxy dict."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return None
    parts = urllib.parse.urlsplit(cleaned)
    if not parts.scheme or not parts.hostname:
        return None
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_suffix = f":{parts.port}" if parts.port else ""
    proxy: dict[str, str] = {"server": f"{parts.scheme}://{host}{port_suffix}"}
    if parts.username is not None:
        proxy["username"] = urllib.parse.unquote(parts.username)
    if parts.password is not None:
        proxy["password"] = urllib.parse.unquote(parts.password)
    return proxy


def _has_resolved_tracklist(html: str) -> bool:
    """Return ``True`` when the rendered HTML contains actual tracklist content."""
    if not html:
        return False
    if "tlpItem" in html:
        return True
    low = html.lower()
    return (
        len(html) > 15000
        and "turnstile" not in low
        and "limited due to overuse" not in low
        and not is_anti_bot_response(200, html)
    )


def _import_camoufox():
    """Import Camoufox, falling back to the renamed ``camoucat`` package."""
    try:
        from camoufox.sync_api import Camoufox  # type: ignore

        return Camoufox
    except ImportError:
        from camoucat.sync_api import Camoucat as Camoufox  # type: ignore

        return Camoufox


def _should_use_geoip(proxy_cfg: dict[str, str] | None) -> bool:
    """GeoIP is used only when a proxy is configured and explicitly enabled.

    Checks ``CAMOUCAT_GEOIP`` first, falling back to legacy ``CAMOUFOX_GEOIP``.
    Default is OFF so bare installs without GeoIP extras fail gracefully.
    """
    if proxy_cfg is None:
        return False
    if (os.environ.get("CAMOUCAT_GEOIP") or "").strip():
        return env_bool("CAMOUCAT_GEOIP", False)
    return env_bool("CAMOUFOX_GEOIP", False)


def _try_click_turnstile(page, wait_ms: int = 3000) -> bool:
    """Locate a Turnstile iframe/widget and click its left-side checkbox area.

    A standard Turnstile widget is ~300x65px with the checkbox positioned near
    ``x + 32px`` from the left edge — clicking dead center (``width / 2``) can
    miss the checkbox. Also attempts clicking inside the Cloudflare iframe
    directly when Playwright can access it.

    Returns ``True`` when a click was dispatched, ``False`` otherwise.
    """
    if wait_ms <= 0:
        return False

    # 1) Try clicking the checkbox inside the Cloudflare challenge iframe directly.
    try:
        if callable(getattr(page, "frame_locator", None)):
            frame = page.frame_locator(_TURNSTILE_IFRAME_SELECTOR).first
            cb = frame.locator('input[type="checkbox"], label, .mark').first
            cb.click(timeout=min(1500, wait_ms))
            logger.info("Turnstile click via iframe locator")
            return True
    except Exception as exc:
        logger.debug("Iframe locator click unavailable: %s", exc)

    # 2) Fall back to clicking the left checkbox offset of the iframe or container box.
    for selector in (_TURNSTILE_IFRAME_SELECTOR, _TURNSTILE_SELECTOR):
        try:
            widget = page.locator(selector).first
            widget.wait_for(state="visible", timeout=wait_ms)
            try:
                if callable(getattr(widget, "scroll_into_view_if_needed", None)):
                    widget.scroll_into_view_if_needed(timeout=min(1500, wait_ms))
            except Exception as exc:
                logger.debug("scroll_into_view_if_needed skipped: %s", exc)
            box = widget.bounding_box()
            if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
                continue
            # Checkbox sits ~28-36px from the left edge on wide widgets.
            offset_x = (
                min(box["width"] / 2, 32.0) if box["width"] > 90 else box["width"] / 2
            )
            click_x = box["x"] + offset_x
            click_y = box["y"] + box["height"] / 2
            page.mouse.click(click_x, click_y)
            logger.info(
                "Turnstile click via coords (%.1f, %.1f) in box %.0fx%.0f selector=%r",
                click_x,
                click_y,
                box["width"],
                box["height"],
                selector,
            )
            return True
        except Exception as exc:
            logger.debug("Turnstile selector %r not clickable yet: %s", selector, exc)
            continue
    return False


def _is_fatal_page_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in _FATAL_PAGE_ERRORS)


def _fetch_html_via_sidecar(
    base_url: str,
    target_url: str,
    *,
    proxy_url: str = "",
    timeout_s: float = 60.0,
) -> tuple[int, str, str]:
    endpoint = f"{base_url}/fetch"
    payload = json.dumps(
        {
            "url": target_url,
            "proxy_url": proxy_url,
            "timeout_s": float(timeout_s),
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    auth_token = (os.environ.get("CAMOUCAT_AUTH_TOKEN") or "").strip()
    if auth_token:
        headers["X-Camoucat-Token"] = auth_token
    req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
    http_timeout = max(20.0, float(timeout_s) + 20.0)
    with urllib.request.urlopen(req, timeout=http_timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Invalid JSON response from Camoucat service")
    status = int(data.get("status") or 0)
    final_url = str(data.get("final_url") or target_url)
    html = str(data.get("html") or "")
    cookies = data.get("cookies")
    user_agent = str(data.get("user_agent") or "").strip()
    if isinstance(cookies, dict) and cookies:
        clean_cookies = {
            str(k).strip(): str(v)
            for k, v in cookies.items()
            if str(k or "").strip() and str(v or "")
        }
        _save_browser_session_cookies(
            cookies=clean_cookies,
            user_agent=user_agent,
            proxy_url=proxy_url,
        )
    return status, final_url, html


def fetch_html_with_browser(
    target_url: str,
    *,
    proxy_url: str = "",
    timeout_s: float = 60.0,
) -> tuple[int, str, str]:
    """Fetch *target_url* via remote Camoucat sidecar or local Camoucat/Camoufox.

    When ``CAMOUCAT_BASE_URL`` is set, delegates to the dedicated Docker sidecar
    service. Otherwise launches the local package inside a virtual Xvfb display.
    Returns ``(status_code, final_url, html)`` and caches resolved session
    cookies (including ``cf_clearance`` and ``guid``) for reuse by
    :class:`~backend.modules.catalog.scraping.scraper.ScraperClient`.
    """
    sidecar_url = _camoucat_base_url()
    if sidecar_url:
        return _fetch_html_via_sidecar(
            sidecar_url,
            target_url,
            proxy_url=proxy_url,
            timeout_s=timeout_s,
        )

    Camoufox = _import_camoufox()

    disable_coop = (
        env_bool("CAMOUCAT_DISABLE_COOP", False)
        if (os.environ.get("CAMOUCAT_DISABLE_COOP") or "").strip()
        else env_bool("CAMOUFOX_DISABLE_COOP", False)
    )
    proxy_cfg = parse_proxy_for_playwright(proxy_url)
    kwargs: dict[str, Any] = {
        "headless": "virtual",
        "humanize": True,
        "geoip": _should_use_geoip(proxy_cfg),
        "disable_coop": disable_coop,
    }
    if proxy_cfg is not None:
        kwargs["proxy"] = proxy_cfg

    # Total budget and navigation budget are split so the wait loop always has
    # time for at least a few polls after goto + click.
    hard_deadline = time.monotonic() + max(10.0, float(timeout_s))
    nav_budget_s = max(5.0, min(45.0, float(timeout_s) - 15.0))
    nav_timeout_ms = int(nav_budget_s * 1000)

    with _BROWSER_LOCK:
        with Camoufox(**kwargs) as browser:
            page = browser.new_page()
            latest_status = [200]

            def _on_response(resp: Any) -> None:
                try:
                    req = getattr(resp, "request", None)
                    if req is None or not req.is_navigation_request():
                        return
                    main_frame = getattr(page, "main_frame", None)
                    if (
                        main_frame is not None
                        and getattr(req, "frame", None) is not main_frame
                    ):
                        return
                    latest_status[0] = int(resp.status)
                except Exception as exc:
                    logger.debug("Response status listener error: %s", exc)

            try:
                if callable(getattr(page, "on", None)):
                    page.on("response", _on_response)
            except Exception as exc:
                logger.debug("Failed to register response listener: %s", exc)

            try:
                resp = page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=nav_timeout_ms,
                )
                status = int(resp.status) if resp is not None else 200
                latest_status[0] = status
                final_url = str(page.url or target_url)
                html = ""
                clicks_done = 0
                next_click_at = 0.0

                while True:
                    # Always read fresh content — never act on html captured
                    # before a blocking click or wait_for_timeout.
                    try:
                        new_html = page.content()
                        new_url = str(page.url or final_url)
                    except Exception as exc:
                        if _is_fatal_page_error(exc):
                            return status, final_url, html
                        remaining = hard_deadline - time.monotonic()
                        if remaining <= 0:
                            return status, final_url, html
                        time.sleep(min(1.5, remaining))
                        continue

                    html = new_html
                    final_url = new_url
                    if isinstance(latest_status[0], int):
                        status = latest_status[0]

                    if _has_resolved_tracklist(html):
                        cookies_dict, _ = _extract_cookies_dict(page)
                        user_agent = _extract_user_agent(page)
                        _save_browser_session_cookies(
                            cookies=cookies_dict,
                            user_agent=user_agent,
                            proxy_url=proxy_url,
                        )
                        return 200, final_url, html

                    if "limited due to overuse" in html.lower():
                        _, raw_cookies = _extract_cookies_dict(page)
                        diag = diagnose_challenge_html(
                            status, html, cookies=raw_cookies
                        )
                        logger.warning(
                            "Blocked on %s: type=%s status=%s title=%r len=%s cf_clearance=%s iframe=%s clicks=%s",
                            final_url,
                            diag["challenge_type"],
                            diag["status"],
                            diag["title"],
                            diag["html_len"],
                            diag["has_cf_clearance"],
                            diag["has_turnstile_iframe"],
                            clicks_done,
                        )
                        return status, final_url, html

                    now = time.monotonic()
                    if now >= hard_deadline:
                        _, raw_cookies = _extract_cookies_dict(page)
                        diag = diagnose_challenge_html(
                            status, html, cookies=raw_cookies
                        )
                        logger.warning(
                            "Timeout on %s: type=%s status=%s title=%r len=%s cf_clearance=%s iframe=%s clicks=%s",
                            final_url,
                            diag["challenge_type"],
                            diag["status"],
                            diag["title"],
                            diag["html_len"],
                            diag["has_cf_clearance"],
                            diag["has_turnstile_iframe"],
                            clicks_done,
                        )
                        return status, final_url, html

                    # Interactive Turnstile may render late or reset after a PoW pass.
                    if clicks_done < _MAX_TURNSTILE_CLICKS and now >= next_click_at:
                        remaining_ms = int(max(0.0, hard_deadline - now) * 1000)
                        attempted = _try_click_turnstile(
                            page, wait_ms=min(3000, remaining_ms)
                        )
                        if attempted:
                            clicks_done += 1
                            next_click_at = time.monotonic() + _CLICK_RETRY_INTERVAL_S
                        else:
                            # If widget isn't visible yet, check again on a later poll.
                            next_click_at = time.monotonic() + 2.0

                    remaining = hard_deadline - time.monotonic()
                    if remaining <= 0:
                        return status, final_url, html
                    page.wait_for_timeout(min(1500, int(remaining * 1000)))
            finally:
                try:
                    page.close()
                except Exception as exc:
                    logger.debug("Browser page close error: %s", exc)
