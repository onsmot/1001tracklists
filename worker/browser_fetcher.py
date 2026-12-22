"""Optional Camoufox browser fallback for Cloudflare Turnstile (HTTP 206) pages.

Used exclusively when fast HTTP scraping (``curl_cffi``) receives a Turnstile
challenge on a 1001Tracklists subpage. Runs a real anti-detect Firefox engine
inside Xvfb (``headless="virtual"``) routed through the same Tailscale HTTP
proxy so managed/invisible Turnstile challenges resolve automatically.

The ``camoufox`` package is imported lazily so lightweight environments (tests,
GitHub Actions collector) keep working with zero extra dependencies.
"""

from __future__ import annotations

import importlib.util
import os
import threading
import time
import urllib.parse
from typing import Any

from .parsing import is_anti_bot_response

_BROWSER_LOCK = threading.Lock()

_TURNSTILE_SELECTOR = (
    '.turnstile-container, .cf-turnstile, '
    'iframe[src*="challenges.cloudflare.com"]'
)

# Playwright error substrings that mean the page/browser is gone and no amount
# of polling will help — bail out of the wait loop immediately.
_FATAL_PAGE_ERRORS = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "connection closed",
)


def is_browser_fallback_available() -> bool:
    """Return ``True`` when Camoufox/Camoucat fallback is enabled and installed."""
    flag = (os.environ.get("ENABLE_BROWSER_FALLBACK") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return (
        importlib.util.find_spec("camoufox") is not None
        or importlib.util.find_spec("camoucat") is not None
    )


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

    Default is OFF: a bare ``camoufox`` install without GeoIP extras would
    otherwise fail at launch. Set ``CAMOUFOX_GEOIP=1`` in the container env
    once the GeoIP database/dependency is present.
    """
    if proxy_cfg is None:
        return False
    flag = (os.environ.get("CAMOUFOX_GEOIP") or "0").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _try_click_turnstile(page, wait_ms: int = 3000) -> None:
    """Wait briefly for an interactive Turnstile widget and click its center once.

    Managed/invisible Turnstile resolves without a click; any failure here is
    swallowed so the caller keeps polling for auto-resolution.
    """
    if wait_ms <= 0:
        return
    try:
        widget = page.locator(_TURNSTILE_SELECTOR).first
        widget.wait_for(state="visible", timeout=wait_ms)
        box = widget.bounding_box()
        if not box:
            return
        page.mouse.click(
            box["x"] + box["width"] / 2,
            box["y"] + box["height"] / 2,
        )
    except Exception:
        pass


def _is_fatal_page_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in _FATAL_PAGE_ERRORS)


def fetch_html_with_browser(
    target_url: str,
    *,
    proxy_url: str = "",
    timeout_s: float = 60.0,
) -> tuple[int, str, str]:
    """Fetch *target_url* in Camoufox (virtual Xvfb display) and wait for Turnstile.

    Returns ``(status_code, final_url, html)``. Serialized with a module lock so
    only one browser process runs at a time on the VPS.
    """
    Camoufox = _import_camoufox()

    proxy_cfg = parse_proxy_for_playwright(proxy_url)
    kwargs: dict[str, Any] = {
        "headless": "virtual",
        "humanize": True,
        "geoip": _should_use_geoip(proxy_cfg),
        "disable_coop": True,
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
            try:
                resp = page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=nav_timeout_ms,
                )
                status = int(resp.status) if resp is not None else 200
                final_url = str(page.url or target_url)
                html = ""
                clicked = False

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

                    if _has_resolved_tracklist(html):
                        return 200, final_url, html
                    if "limited due to overuse" in html.lower():
                        return status, final_url, html

                    now = time.monotonic()
                    if now >= hard_deadline:
                        return status, final_url, html

                    # Interactive Turnstile needs one click; bounded by budget.
                    if not clicked:
                        remaining_ms = int(max(0.0, hard_deadline - now) * 1000)
                        _try_click_turnstile(page, wait_ms=min(3000, remaining_ms))
                        clicked = True

                    remaining = hard_deadline - time.monotonic()
                    if remaining <= 0:
                        return status, final_url, html
                    page.wait_for_timeout(min(1500, int(remaining * 1000)))
            finally:
                try:
                    page.close()
                except Exception:
                    pass