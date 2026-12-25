"""Standalone HTTP sidecar wrapping Camoucat (renamed from Camoufox).

Exposes a minimal loopback JSON API for SetCast:
  - ``GET /health`` -> ``{"ok": true, "engine": "camoucat"}``
  - ``POST /fetch`` -> ``{"url", "proxy_url?", "timeout_s?"}``
    returns ``{"status", "final_url", "html", "cookies", "user_agent"}``

Runs one browser instance at a time under a lock inside a virtual Xvfb display
(``headless="virtual"``). Restricts target URLs to 1001Tracklists hosts.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("camoucat")

_ALLOWED_HOSTS = {"1001tracklists.com", "www.1001tracklists.com"}
_MAX_BODY_BYTES = 64 * 1024
_TURNSTILE_IFRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'
_TURNSTILE_SELECTOR = (
    '.turnstile-container, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]'
)
_MAX_TURNSTILE_CLICKS = 3
_CLICK_RETRY_INTERVAL_S = 6.0
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_FATAL_PAGE_ERRORS = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "connection closed",
)

_BROWSER_LOCK = threading.Lock()


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    val = raw.strip().lower()
    if not val:
        return default
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _env_bool(primary: str, fallback: str = "", default: bool = False) -> bool:
    raw = os.environ.get(primary)
    if raw is not None and raw.strip():
        return _parse_bool(raw, default=default)
    if fallback:
        fb_raw = os.environ.get(fallback)
        if fb_raw is not None and fb_raw.strip():
            return _parse_bool(fb_raw, default=default)
    return default


def _mask_proxy(raw_url: str) -> str:
    if not raw_url:
        return "direct"
    try:
        parts = urllib.parse.urlsplit(raw_url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}"
    except Exception:
        return "proxy"


def validate_target_url(raw_url: str) -> str:
    """Validate that *raw_url* is an HTTP(S) 1001Tracklists URL."""
    cleaned = (raw_url or "").strip()
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme not in ("http", "https"):
        raise ValueError("Only http/https URLs are allowed")
    host = (parts.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        raise ValueError(f"Host not allowed: {host or '<empty>'}")
    return cleaned


def parse_proxy_for_playwright(raw_url: str) -> dict[str, str] | None:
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


def _is_anti_bot_html(status: int, html: str) -> bool:
    if status in (206, 403, 429, 503):
        return True
    low = (html or "").lower()
    return any(
        marker in low
        for marker in (
            "turnstile-container",
            "cf-turnstile",
            "just a moment...",
            "__cf_chl_opt",
            "limited due to overuse",
            "challenges.cloudflare.com",
        )
    )


def _has_resolved_tracklist(html: str) -> bool:
    if not html:
        return False
    if "tlpItem" in html:
        return True
    low = html.lower()
    return (
        len(html) > 15000
        and "turnstile" not in low
        and "limited due to overuse" not in low
        and not _is_anti_bot_html(200, html)
    )


def _extract_cookies_dict(page: Any) -> tuple[dict[str, str], list[dict[str, Any]]]:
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


def _extract_user_agent(page: Any) -> str:
    try:
        if callable(getattr(page, "evaluate", None)):
            ua = page.evaluate("() => navigator.userAgent")
            if isinstance(ua, str):
                return ua.strip()
    except Exception as exc:
        logger.debug("Failed to read browser userAgent: %s", exc)
    return ""


def _import_browser_cls() -> tuple[Any, str]:
    try:
        from camoucat.sync_api import Camoucat  # type: ignore

        return Camoucat, "camoucat"
    except ImportError:
        from camoufox.sync_api import Camoufox  # type: ignore

        return Camoufox, "camoufox"


def _try_click_turnstile(page: Any, wait_ms: int = 3000) -> bool:
    if wait_ms <= 0:
        return False
    try:
        if callable(getattr(page, "frame_locator", None)):
            frame = page.frame_locator(_TURNSTILE_IFRAME_SELECTOR).first
            cb = frame.locator('input[type="checkbox"], label, .mark').first
            cb.click(timeout=min(1500, wait_ms))
            logger.info("Turnstile click via iframe locator")
            return True
    except Exception as exc:
        logger.debug("Iframe locator click unavailable: %s", exc)

    for selector in (_TURNSTILE_IFRAME_SELECTOR, _TURNSTILE_SELECTOR):
        try:
            widget = page.locator(selector).first
            widget.wait_for(state="visible", timeout=wait_ms)
            try:
                if callable(getattr(widget, "scroll_into_view_if_needed", None)):
                    widget.scroll_into_view_if_needed(timeout=min(1500, wait_ms))
            except Exception:
                pass
            box = widget.bounding_box()
            if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
                continue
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
    return False


def _is_fatal_page_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(k in msg for k in _FATAL_PAGE_ERRORS)


def _diag_summary(status: int, html: str, cookies: list[dict[str, Any]]) -> str:
    title_match = _TITLE_RE.search(html or "")
    title = (
        re.sub(r"\s+", " ", title_match.group(1)).strip()[:80] if title_match else ""
    )
    has_cf = any(
        isinstance(c, dict)
        and str(c.get("name") or "") == "cf_clearance"
        and bool(c.get("value"))
        for c in cookies
    )
    has_iframe = "challenges.cloudflare.com" in (html or "").lower()
    return f"status={status} title={title!r} len={len(html)} cf_clearance={has_cf} iframe={has_iframe}"


def fetch_page(
    target_url: str, *, proxy_url: str = "", timeout_s: float = 60.0
) -> dict[str, Any]:
    safe_url = validate_target_url(target_url)
    browser_cls, engine_name = _import_browser_cls()
    proxy_cfg = parse_proxy_for_playwright(proxy_url)
    use_geoip = proxy_cfg is not None and _env_bool(
        "CAMOUCAT_GEOIP", "CAMOUFOX_GEOIP", False
    )
    disable_coop = _env_bool("CAMOUCAT_DISABLE_COOP", "CAMOUFOX_DISABLE_COOP", False)

    kwargs: dict[str, Any] = {
        "headless": "virtual",
        "humanize": True,
        "geoip": use_geoip,
        "disable_coop": disable_coop,
    }
    if proxy_cfg is not None:
        kwargs["proxy"] = proxy_cfg

    clamped_timeout = max(10.0, min(180.0, float(timeout_s)))
    hard_deadline = time.monotonic() + clamped_timeout
    nav_budget_s = max(5.0, min(45.0, clamped_timeout - 15.0))
    nav_timeout_ms = int(nav_budget_s * 1000)

    logger.info(
        "Fetching %s via=%s engine=%s geoip=%s disable_coop=%s timeout=%ss",
        safe_url,
        _mask_proxy(proxy_url),
        engine_name,
        use_geoip,
        disable_coop,
        int(clamped_timeout),
    )

    with _BROWSER_LOCK:
        with browser_cls(**kwargs) as browser:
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
                except Exception:
                    pass

            try:
                if callable(getattr(page, "on", None)):
                    page.on("response", _on_response)
            except Exception:
                pass

            try:
                resp = page.goto(
                    safe_url,
                    wait_until="domcontentloaded",
                    timeout=nav_timeout_ms,
                )
                status = int(resp.status) if resp is not None else 200
                latest_status[0] = status
                final_url = str(page.url or safe_url)
                html = ""
                clicks_done = 0
                next_click_at = 0.0

                while True:
                    try:
                        new_html = page.content()
                        new_url = str(page.url or final_url)
                    except Exception as exc:
                        if _is_fatal_page_error(exc):
                            return {
                                "status": status,
                                "final_url": final_url,
                                "html": html,
                                "cookies": {},
                                "user_agent": "",
                            }
                        remaining = hard_deadline - time.monotonic()
                        if remaining <= 0:
                            return {
                                "status": status,
                                "final_url": final_url,
                                "html": html,
                                "cookies": {},
                                "user_agent": "",
                            }
                        time.sleep(min(1.5, remaining))
                        continue

                    html = new_html
                    final_url = new_url
                    if isinstance(latest_status[0], int):
                        status = latest_status[0]

                    if _has_resolved_tracklist(html):
                        cookies_dict, _ = _extract_cookies_dict(page)
                        user_agent = _extract_user_agent(page)
                        logger.info(
                            "Resolved %s len=%d tlpItem=%d cf_clearance=%s",
                            final_url,
                            len(html),
                            html.count("tlpItem"),
                            "yes" if cookies_dict.get("cf_clearance") else "no",
                        )
                        return {
                            "status": 200,
                            "final_url": final_url,
                            "html": html,
                            "cookies": cookies_dict,
                            "user_agent": user_agent,
                        }

                    if "limited due to overuse" in html.lower():
                        _, raw_cookies = _extract_cookies_dict(page)
                        logger.warning(
                            "Blocked (overuse) on %s %s clicks=%d",
                            final_url,
                            _diag_summary(status, html, raw_cookies),
                            clicks_done,
                        )
                        return {
                            "status": status,
                            "final_url": final_url,
                            "html": html,
                            "cookies": {},
                            "user_agent": "",
                        }

                    now = time.monotonic()
                    if now >= hard_deadline:
                        _, raw_cookies = _extract_cookies_dict(page)
                        logger.warning(
                            "Timeout on %s %s clicks=%d",
                            final_url,
                            _diag_summary(status, html, raw_cookies),
                            clicks_done,
                        )
                        return {
                            "status": status,
                            "final_url": final_url,
                            "html": html,
                            "cookies": {},
                            "user_agent": "",
                        }

                    if clicks_done < _MAX_TURNSTILE_CLICKS and now >= next_click_at:
                        remaining_ms = int(max(0.0, hard_deadline - now) * 1000)
                        if _try_click_turnstile(page, wait_ms=min(3000, remaining_ms)):
                            clicks_done += 1
                            next_click_at = time.monotonic() + _CLICK_RETRY_INTERVAL_S
                        else:
                            next_click_at = time.monotonic() + 2.0

                    remaining = hard_deadline - time.monotonic()
                    if remaining <= 0:
                        return {
                            "status": status,
                            "final_url": final_url,
                            "html": html,
                            "cookies": {},
                            "user_agent": "",
                        }
                    page.wait_for_timeout(min(1500, int(remaining * 1000)))
            finally:
                try:
                    page.close()
                except Exception:
                    pass


class CamoucatHandler(BaseHTTPRequestHandler):
    auth_token: str = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug(format, *args)

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _is_authorized(self) -> bool:
        if not self.auth_token:
            return True
        provided = (self.headers.get("X-Camoucat-Token") or "").strip()
        return hmac.compare_digest(provided, self.auth_token)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/health":
            self._send_json(200, {"ok": True, "engine": "camoucat"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/fetch":
            self._send_json(404, {"error": "not_found"})
            return
        if not self._is_authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "invalid_content_length"})
            return
        if length <= 0 or length > _MAX_BODY_BYTES:
            self._send_json(400, {"error": "invalid_body_size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "invalid_json"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "body_must_be_object"})
            return
        target_url = str(body.get("url") or "").strip()
        proxy_url = str(body.get("proxy_url") or "").strip()
        try:
            timeout_s = float(body.get("timeout_s") or 60.0)
        except (TypeError, ValueError):
            timeout_s = 60.0
        try:
            result = fetch_page(target_url, proxy_url=proxy_url, timeout_s=timeout_s)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            logger.exception("Fetch error for %s: %s", target_url, exc)
            self._send_json(502, {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            return
        self._send_json(200, result)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [camoucat] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    host = (os.environ.get("CAMOUCAT_HOST") or "127.0.0.1").strip()
    port = int((os.environ.get("CAMOUCAT_PORT") or "8191").strip())
    CamoucatHandler.auth_token = (os.environ.get("CAMOUCAT_AUTH_TOKEN") or "").strip()
    server = ThreadingHTTPServer((host, port), CamoucatHandler)
    logger.info("Camoucat service listening on http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
