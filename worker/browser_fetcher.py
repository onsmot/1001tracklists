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


def is_browser_fallback_available() -> bool:
    """Return ``True`` when Camoufox fallback is enabled and installed."""
    flag = (os.environ.get("ENABLE_BROWSER_FALLBACK") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return importlib.util.find_spec("camoufox") is not None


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


def fetch_html_with_browser(
    target_url: str,
    *,
    proxy_url: str = "",
    timeout_s: float = 35.0,
) -> tuple[int, str, str]:
    """Fetch *target_url* in Camoufox (virtual Xvfb display) and wait for Turnstile.

    Returns ``(status_code, final_url, html)``. Serialized with a module lock so
    only one browser process runs at a time on the VPS.
    """
    from camoufox.sync_api import Camoufox  # type: ignore

    proxy_cfg = parse_proxy_for_playwright(proxy_url)
    kwargs: dict[str, Any] = {
        "headless": "virtual",
        "humanize": True,
        "geoip": False,
        "disable_coop": True,
    }
    if proxy_cfg is not None:
        kwargs["proxy"] = proxy_cfg

    deadline = time.monotonic() + max(10.0, float(timeout_s))
    nav_timeout_ms = int(max(15.0, min(45.0, float(timeout_s))) * 1000)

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
                html = page.content()

                # Wait calmly for managed/invisible Turnstile to resolve and reload tracklist DOM.
                while time.monotonic() < deadline:
                    if _has_resolved_tracklist(html):
                        return 200, str(page.url or final_url), html
                    if "limited due to overuse" in html.lower():
                        return status, str(page.url or final_url), html
                    page.wait_for_timeout(1500)
                    try:
                        html = page.content()
                        final_url = str(page.url or final_url)
                    except Exception:
                        # Page may be mid-navigation right after Turnstile passes.
                        continue

                return (200 if _has_resolved_tracklist(html) else status), final_url, html
            finally:
                try:
                    page.close()
                except Exception:
                    pass
