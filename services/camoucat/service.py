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
from pathlib import Path
from typing import Any

logger = logging.getLogger("camoucat")

_ALLOWED_HOSTS = {"1001tracklists.com", "www.1001tracklists.com"}
_MAX_BODY_BYTES = 64 * 1024
_VK_OWNER_RE = re.compile(r"^-?\d{1,20}$")
_VK_PLAYLIST_ID_RE = re.compile(r"^\d{1,20}$")
_VK_ACCESS_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{0,64}$")
_VK_CODE_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
_VK_STR = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN0PQRSTUVWXYZO123456789+/="
_VK_OTP_INPUT_SELECTORS = (
    'input[autocomplete="one-time-code"]',
    'input[name="otp"]',
    'input[name="code"]',
    'input[name="passcode"]',
    'input[inputmode="numeric"]',
    'input[type="tel"]',
    'input[type="number"]',
    'input[type="text"]',
)
_VK_SUBMIT_SELECTORS = (
    'button[type="submit"]',
    'button:has-text("Продолжить")',
    'button:has-text("Подтвердить")',
    'button:has-text("Войти")',
    'button:has-text("Continue")',
    'button:has-text("Verify")',
)
_VK_QR_SELECTORS = (
    'canvas[class*="qr" i]',
    'canvas[class*="Qr"]',
    'img[src*="qr" i]',
    '[class*="AuthQrCode"]',
    '[class*="qrCode" i]',
    '[data-testid*="qr" i]',
    '[class*="vkc__AuthRoot"]',
    '[class*="vkuiPanel"]',
)
_VK_LOGIN_HOST_MARKERS = ("id.vk.com", "login.vk.com", "id.vk.ru", "login.vk.ru")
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
_VK_LOGIN_LOCK = threading.Lock()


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


def _vk_state_path() -> Path:
    data_dir = Path((os.environ.get("CAMOUCAT_DATA_DIR") or "/data").strip() or "/data")
    return data_dir / "vk_storage_state.json"


def validate_vk_playlist_params(
    owner_id: Any, playlist_id: Any, access_hash: Any = ""
) -> tuple[str, str, str]:
    owner = str(owner_id if owner_id is not None else "").strip()
    pl_id = str(playlist_id if playlist_id is not None else "").strip()
    ahash = str(access_hash or "").strip()
    if not _VK_OWNER_RE.match(owner):
        raise ValueError("Invalid owner_id")
    if not _VK_PLAYLIST_ID_RE.match(pl_id):
        raise ValueError("Invalid playlist_id")
    if not _VK_ACCESS_HASH_RE.match(ahash):
        raise ValueError("Invalid access_hash")
    return owner, pl_id, ahash


def _vk_o(string: str) -> str:
    if not string or len(string) % 4 == 1:
        return ""
    e = 0
    result = ""
    bs = 0
    for ch in string:
        idx = _VK_STR.find(ch)
        if idx == -1:
            continue
        bs = bs * 64 + idx if (e % 4) else idx
        e += 1
        if (e - 1) % 4:
            result += chr(255 & (bs >> ((-2 * e) & 6)))
    return result


def _vk_r(string: str, shift: int) -> str:
    alphabet = _VK_STR + _VK_STR
    chars = list(string)
    for i in range(len(chars) - 1, -1, -1):
        idx = alphabet.find(chars[i])
        if idx != -1:
            chars[i] = alphabet[idx - shift]
    return "".join(chars)


def _vk_s_child(string: str, seed: int) -> list[int]:
    length = len(string)
    if not length:
        return []
    order = [0] * length
    seed_val = abs(int(seed))
    for i in range(length - 1, -1, -1):
        seed_val = (length * (i + 1) ^ seed_val + i) % length
        order[i] = seed_val
    return order


def _vk_s(string: str, seed: int) -> str:
    length = len(string)
    if not length:
        return string
    order = _vk_s_child(string, seed)
    chars = list(string)
    for i in range(1, length):
        j = order[length - 1 - i]
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def _vk_i(string: str, key: int, user_id: int) -> str:
    return _vk_s(string, int(key) ^ int(user_id))


def _vk_x(string: str, key: str) -> str:
    if not key:
        return string
    xor_val = ord(key[0])
    return "".join(chr(ord(ch) ^ xor_val) for ch in string)


def decode_vk_audio_url(url: str, user_id: int = 0) -> str:
    """Decode VK ``audio_api_unavailable.mp3?extra=...`` URL into a direct/HLS stream URL."""
    raw = str(url or "").strip()
    if "audio_api_unavailable" not in raw:
        return raw
    try:
        extra_part = raw.split("?extra=", 1)[1].split("#")
        encoded = extra_part[0]
        ops_raw = _vk_o(extra_part[1]) if len(extra_part) > 1 else ""
        decoded = _vk_o(encoded)
        if not ops_raw or not decoded:
            return raw
        ops = ops_raw.split(chr(9))
        for op in reversed(ops):
            args = op.split(chr(11))
            cmd = args.pop(0) if args else ""
            if cmd == "v":
                decoded = decoded[::-1]
            elif cmd == "r" and args:
                decoded = _vk_r(decoded, int(args[0]))
            elif cmd == "s" and args:
                decoded = _vk_s(decoded, int(args[0]))
            elif cmd == "i" and args:
                decoded = _vk_i(decoded, int(args[0]), int(user_id))
            elif cmd == "x" and args:
                decoded = _vk_x(decoded, args[0])
            else:
                return raw
        if decoded.startswith(("http://", "https://")):
            return decoded
    except Exception:
        return raw
    return raw


def _has_valid_vk_remixsid(cookies: list[dict[str, Any]]) -> bool:
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        domain = str(item.get("domain") or "").lower()
        value = str(item.get("value") or "").strip()
        if (
            name == "remixsid"
            and value
            and value.upper() != "DELETED"
            and ("vk.com" in domain or "vk.ru" in domain)
        ):
            return True
    return False


def _save_storage_state_atomic(ctx: Any, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        state = ctx.storage_state()
        raw = json.dumps(state, ensure_ascii=False)
        tmp_path.write_text(raw, encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _is_vk_login_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return True
    return any(marker in host for marker in _VK_LOGIN_HOST_MARKERS)


def _open_context_and_page(browser: Any, *, state_path: Path | None = None) -> tuple[Any, Any, bool]:
    """Return ``(context, page, owns_context)`` supporting both Browser and persistent context."""
    state_data: dict[str, Any] | None = None
    if state_path is not None and state_path.is_file():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading VK storage state: %s", exc)
            state_data = None

    if callable(getattr(browser, "new_context", None)):
        ctx_kwargs: dict[str, Any] = {}
        if state_data is not None:
            ctx_kwargs["storage_state"] = state_data
        ctx = browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        return ctx, page, True

    page = browser.new_page()
    ctx = page.context
    if state_data and isinstance(state_data.get("cookies"), list):
        try:
            ctx.add_cookies(state_data["cookies"])
        except Exception as exc:
            logger.warning("Failed applying VK cookies to context: %s", exc)
    return ctx, page, False


def _browser_kwargs(proxy_url: str = "") -> tuple[Any, str, dict[str, Any]]:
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
    return browser_cls, engine_name, kwargs


class _VKLoginManager:
    """Manages an interactive one-time QR login inside Camoucat on the VPS IP."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = "idle"
        self._error = ""
        self._qr_png: bytes | None = None
        self._started_at = 0.0
        self._pending_code: str | None = None
        self._code_status = ""

    def has_saved_session(self) -> bool:
        path = _vk_state_path()
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return _has_valid_vk_remixsid(data.get("cookies") or [])
        except Exception:
            return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            in_prog = self._thread is not None and self._thread.is_alive()
            return {
                "authenticated": self.has_saved_session(),
                "login_in_progress": in_prog,
                "state": self._state,
                "error": self._error,
                "has_qr": bool(self._qr_png),
                "started_at": self._started_at or None,
                "code_status": self._code_status,
            }

    def qr_png(self) -> bytes | None:
        with self._lock:
            return self._qr_png

    def cancel(self) -> None:
        with self._lock:
            self._pending_code = None
        self._stop_event.set()

    def submit_code(self, raw_code: Any) -> tuple[int, dict[str, Any]]:
        cleaned = re.sub(r"[\s-]+", "", str(raw_code or ""))
        if not _VK_CODE_RE.match(cleaned):
            return 400, {"error": "invalid_code"}
        with self._lock:
            in_prog = self._thread is not None and self._thread.is_alive()
            if not in_prog:
                return 409, {"error": "login_not_running"}
            self._pending_code = cleaned
            self._code_status = "pending"
        return 200, {"ok": True, "queued": True}

    def start(self, *, proxy_url: str = "", timeout_s: float = 180.0) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {
                    "started": False,
                    "already_running": True,
                    "state": self._state,
                }
            self._stop_event.clear()
            self._state = "starting"
            self._error = ""
            self._qr_png = None
            self._pending_code = None
            self._code_status = ""
            self._started_at = time.time()
            clamped = max(30.0, min(300.0, float(timeout_s)))
            self._thread = threading.Thread(
                target=self._run,
                kwargs={"proxy_url": proxy_url, "timeout_s": clamped},
                name="vk-qr-login",
                daemon=True,
            )
            self._thread.start()
        return {"started": True, "already_running": False, "state": "starting"}

    def _apply_pending_code(self, page: Any, code: str) -> bool:
        try:
            boxes = page.locator('input[maxlength="1"]')
            count = boxes.count()
            if len(code) <= count <= 10:
                first = boxes.first
                if first.is_visible():
                    first.click(timeout=3000)
                    page.keyboard.type(code, delay=60)
                    self._submit_code_form(page)
                    return True
        except Exception:
            pass
        for selector in _VK_OTP_INPUT_SELECTORS:
            try:
                loc = page.locator(selector).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                loc.click(timeout=3000)
                loc.fill("", timeout=3000)
                page.keyboard.type(code, delay=50)
                self._submit_code_form(page)
                return True
            except Exception:
                continue
        return False

    def _submit_code_form(self, page: Any) -> None:
        for selector in _VK_SUBMIT_SELECTORS:
            try:
                btn = page.locator(selector).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    return
            except Exception:
                continue
        try:
            page.keyboard.press("Enter")
        except Exception:
            pass

    def _capture_qr(self, page: Any) -> bytes | None:
        for selector in _VK_QR_SELECTORS:
            try:
                loc = page.locator(selector).first
                if loc.count() == 0:
                    continue
                box = loc.bounding_box()
                if not box or box.get("width", 0) < 80 or box.get("height", 0) < 80:
                    continue
                return loc.screenshot(type="png", timeout=5000)
            except Exception:
                continue
        try:
            return page.screenshot(type="png", timeout=5000)
        except Exception:
            return None

    def _run(self, *, proxy_url: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        try:
            with _VK_LOGIN_LOCK:
                browser_cls, engine_name, kwargs = _browser_kwargs(proxy_url)
                logger.info("Starting VK QR login session (engine=%s, timeout=%ss)", engine_name, int(timeout_s))
                with browser_cls(**kwargs) as browser:
                    ctx, page, owns_ctx = _open_context_and_page(browser, state_path=None)
                    try:
                        page.goto("https://vk.com/", wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(2500)
                        last_shot = 0.0
                        while not self._stop_event.is_set():
                            now = time.monotonic()
                            if now >= deadline:
                                with self._lock:
                                    self._state = "timeout"
                                    self._error = "QR login timed out"
                                return

                            try:
                                cookies = ctx.cookies()
                            except Exception:
                                cookies = []
                            current_url = str(page.url or "")
                            if (
                                _has_valid_vk_remixsid(cookies)
                                and not _is_vk_login_url(current_url)
                                and ("vk.com" in current_url or "vk.ru" in current_url)
                            ):
                                _save_storage_state_atomic(ctx, _vk_state_path())
                                with self._lock:
                                    self._state = "authenticated"
                                    self._error = ""
                                    self._qr_png = None
                                logger.info("VK QR login succeeded and storage state saved")
                                return

                            if now - last_shot >= 2.5:
                                png = self._capture_qr(page)
                                if png:
                                    with self._lock:
                                        self._qr_png = png
                                        self._state = "waiting_qr"
                                last_shot = now

                            with self._lock:
                                pending_code = self._pending_code
                                self._pending_code = None
                            if pending_code:
                                entered = self._apply_pending_code(page, pending_code)
                                with self._lock:
                                    self._code_status = "submitted" if entered else "input_not_found"
                                if entered:
                                    logger.info("Submitted VK verification code into login form")
                                else:
                                    logger.warning("VK verification code input field not found on page")
                                last_shot = 0.0
                                page.wait_for_timeout(2000)
                                continue

                            page.wait_for_timeout(1500)

                        with self._lock:
                            self._state = "cancelled"
                            self._qr_png = None
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                        if owns_ctx:
                            try:
                                ctx.close()
                            except Exception:
                                pass
        except Exception as exc:
            logger.exception("VK QR login failed: %s", exc)
            with self._lock:
                self._state = "error"
                self._error = f"{type(exc).__name__}: {str(exc)[:180]}"
                self._qr_png = None


_VK_LOGIN_MGR = _VKLoginManager()

_VK_PLAYLIST_FETCH_JS = """
async ({ownerId, playlistId, accessHash, maxPages}) => {
  const decodeHtml = (s) => {
    const el = document.createElement('textarea');
    el.innerHTML = String(s || '');
    return el.value;
  };
  const parsePayload = (raw) => {
    const cleaned = raw.startsWith('<!--') ? raw.slice(4) : raw;
    const obj = JSON.parse(cleaned);
    return obj && Array.isArray(obj.payload) ? obj.payload : [];
  };
  const postAl = async (act, fields) => {
    const body = new URLSearchParams(fields);
    const resp = await fetch(`/al_audio.php?act=${act}`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body: body.toString(),
    });
    const text = await resp.text();
    return parsePayload(text);
  };

  let offset = 0;
  let title = '';
  let totalCount = 0;
  const seen = new Set();
  const rows = [];

  for (let page = 0; page < maxPages; page++) {
    const payload = await postAl('load_section', {
      al: '1',
      type: 'playlist',
      owner_id: ownerId,
      playlist_id: playlistId,
      access_hash: accessHash || '',
      from_id: '',
      offset: String(offset),
      is_loading_all: '1',
      is_preload: '0',
      context: '',
      claim: '0',
      ref: '',
    });
    const code = String(payload[0]);
    if (code === '3') {
      return {error: 'vk_session_expired', code};
    }
    const block = payload[1] && payload[1][0] && payload[1][0];
    if (!block || typeof block !== 'object') {
      return {error: 'unexpected_payload', code};
    }
    if (!title && block.title) title = decodeHtml(block.title);
    if (block.totalCount) totalCount = Number(block.totalCount) || totalCount;
    const list = Array.isArray(block.list) ? block.list : [];
    if (list.length === 0) break;

    let added = 0;
    for (const s of list) {
      if (!Array.isArray(s) || s.length < 6) continue;
      const aid = String(s[0]);
      const oid = String(s[1]);
      const key = `${oid}_${aid}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const hashes = String(s[13] || '').split('/');
      const fullId = hashes.length >= 6 && hashes[2] && hashes[5]
        ? `${oid}_${aid}_${hashes[2]}_${hashes[5]}`
        : key;
      rows.push({
        id: aid,
        owner_id: oid,
        full_id: fullId,
        url: String(s[2] || ''),
        title: decodeHtml(s[3] || 'Untitled'),
        artist: decodeHtml(s[4] || 'Unknown Artist'),
        duration: Number(s[5]) || 0,
      });
      added++;
    }

    const nextOffset = Number(block.nextOffset);
    const hasMore = Boolean(block.hasMore);
    if (!hasMore && totalCount > 0 && rows.length >= totalCount) break;
    if (Number.isFinite(nextOffset) && nextOffset > offset) {
      offset = nextOffset;
    } else if (added > 0 && list.length >= 10) {
      offset += list.length;
    } else {
      break;
    }
  }

  const missing = rows.filter((r) => !r.url || r.url.includes('audio_api_unavailable'));
  for (let i = 0; i < missing.length; i += 10) {
    const chunk = missing.slice(i, i + 10);
    const ids = chunk.map((r) => r.full_id).join(',');
    const payload = await postAl('reload_audios', {
      al: '1',
      act: 'reload_audios',
      audio_ids: ids,
    });
    const list = payload[1] && Array.isArray(payload[1][0]) ? payload[1][0] : [];
    const byKey = new Map();
    for (const s of list) {
      if (Array.isArray(s) && s.length >= 3) {
        byKey.set(`${String(s[1])}_${String(s[0])}`, String(s[2] || ''));
      }
    }
    for (const row of chunk) {
      const updated = byKey.get(`${row.owner_id}_${row.id}`);
      if (updated) row.url = updated;
    }
  }

  const collectUserIds = () => {
    const out = [];
    const add = (val) => {
      const n = Number(val || 0) || 0;
      if (n >= 1000 && out.includes(n) === false && out.length < 12) out.push(n);
    };
    add(window.vk && window.vk.id);
    add(window.cur && (window.cur.viewer_id || window.cur.uid || window.cur.id));
    const html = document.documentElement ? document.documentElement.innerHTML : '';
    const htmlPatterns = [
      /"viewer_id"\s*:\s*(\d{4,15})/g,
      /vk\.id\s*=\s*(\d{4,15})/g,
      /"me"\s*:\s*\{[^{}]{0,300}"id"\s*:\s*(\d{4,15})/g,
      /"user_id"\s*:\s*(\d{4,15})/g,
      /"uid"\s*:\s*(\d{4,15})/g,
    ];
    for (const re of htmlPatterns) {
      let m = re.exec(html);
      while (m) {
        add(m[1]);
        m = re.exec(html);
      }
    }
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i) || '';
        const v = localStorage.getItem(k) || '';
        if (/^\d{4,15}$/.test(v) && /user|uid|viewer/i.test(k)) add(v);
        const m = v.match(/"(?:viewer_id|user_id|uid)"\s*:\s*(\d{4,15})/);
        if (m) add(m[1]);
      }
    } catch (e) {}
    return out;
  };

  const userIdCandidates = collectUserIds();
  if (userIdCandidates.length < 4) {
    try {
      const r = await fetch('/feed', { credentials: 'include' });
      const text = await r.text();
      const feedPatterns = [
        /"viewer_id"\s*:\s*(\d{4,15})/g,
        /id:\s*(\d{4,15})\s*,\s*__debug/g,
        /vk\.id\s*=\s*(\d{4,15})/g,
        /"id"\s*:\s*(\d{4,15})\s*,\s*"first_name"/g,
        /"user_id"\s*:\s*(\d{4,15})/g,
      ];
      for (const re of feedPatterns) {
        let m = re.exec(text);
        while (m) {
          const n = Number(m[1] || 0) || 0;
          if (n >= 1000 && userIdCandidates.includes(n) === false && userIdCandidates.length < 16) {
            userIdCandidates.push(n);
          }
          m = re.exec(text);
        }
      }
    } catch (e) {}
  }

  return {
    ok: true,
    title,
    total_count: totalCount || rows.length,
    user_id: userIdCandidates[0] || 0,
    user_id_candidates: userIdCandidates,
    tracks: rows.map(({full_id, ...rest}) => rest),
  };
}
"""


def fetch_vk_playlist(
    owner_id: Any,
    playlist_id: Any,
    *,
    access_hash: str = "",
    proxy_url: str = "",
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    owner, pl_id, ahash = validate_vk_playlist_params(owner_id, playlist_id, access_hash)
    state_path = _vk_state_path()
    if not _VK_LOGIN_MGR.has_saved_session():
        return {"ok": False, "error": "vk_not_authenticated", "http_status": 401}

    playlist_url = f"https://vk.com/music/playlist/{owner}_{pl_id}"
    if ahash:
        playlist_url = f"{playlist_url}_{ahash}"

    browser_cls, engine_name, kwargs = _browser_kwargs(proxy_url)
    clamped = max(20.0, min(180.0, float(timeout_s)))
    nav_timeout_ms = int(min(45.0, clamped - 10.0) * 1000)

    logger.info("Fetching VK playlist %s_%s via camoucat (%s)", owner, pl_id, engine_name)
    with _BROWSER_LOCK:
        with browser_cls(**kwargs) as browser:
            ctx, page, owns_ctx = _open_context_and_page(browser, state_path=state_path)
            try:
                page.goto(playlist_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                page.wait_for_timeout(2000)
                cookies = ctx.cookies()
                if _is_vk_login_url(str(page.url or "")) or not _has_valid_vk_remixsid(cookies):
                    return {"ok": False, "error": "vk_session_expired", "http_status": 401}

                # Persist refreshed slogin cookies without leaking them.
                _save_storage_state_atomic(ctx, state_path)

                raw_result = page.evaluate(
                    _VK_PLAYLIST_FETCH_JS,
                    {
                        "ownerId": owner,
                        "playlistId": pl_id,
                        "accessHash": ahash,
                        "maxPages": 20,
                    },
                )
                if not isinstance(raw_result, dict) or raw_result.get("error"):
                    err = str((raw_result or {}).get("error") or "playlist_fetch_failed")
                    http_status = 401 if err == "vk_session_expired" else 502
                    return {"ok": False, "error": err, "http_status": http_status}

                raw_tracks = raw_result.get("tracks") or []
                candidates: list[int] = []
                for raw_uid in [raw_result.get("user_id") or 0, *(raw_result.get("user_id_candidates") or []), 0]:
                    try:
                        uid_val = int(raw_uid or 0)
                    except (TypeError, ValueError):
                        continue
                    if uid_val >= 0 and uid_val not in candidates:
                        candidates.append(uid_val)
                user_id = candidates[0] if candidates else 0
                sample_encoded = next(
                    (str(t.get("url") or "") for t in raw_tracks if isinstance(t, dict) and "audio_api_unavailable" in str(t.get("url") or "")),
                    "",
                )
                if sample_encoded:
                    for cand in candidates:
                        probe = decode_vk_audio_url(sample_encoded, cand)
                        if probe.startswith(("http://", "https://")) and "audio_api_unavailable" not in probe:
                            user_id = cand
                            break
                tracks: list[dict[str, Any]] = []
                for item in raw_tracks:
                    if not isinstance(item, dict):
                        continue
                    url = decode_vk_audio_url(str(item.get("url") or ""), user_id)
                    if not url or "audio_api_unavailable" in url:
                        continue
                    path_lower = urllib.parse.urlsplit(url).path.lower()
                    tracks.append(
                        {
                            "owner_id": str(item.get("owner_id") or ""),
                            "id": str(item.get("id") or ""),
                            "artist": str(item.get("artist") or "Unknown Artist").strip(),
                            "title": str(item.get("title") or "Untitled").strip(),
                            "duration": int(item.get("duration") or 0),
                            "url": url,
                            "is_hls": ".m3u8" in path_lower,
                        }
                    )
                if raw_tracks and not tracks:
                    sample_url = str((raw_tracks[0] or {}).get("url") or "")
                    ops_cmds = ""
                    if "?extra=" in sample_url and "#" in sample_url:
                        try:
                            ops_raw = _vk_o(sample_url.split("?extra=", 1)[1].split("#")[1])
                            ops_cmds = ",".join(
                                op.split(chr(11), 1)[0] for op in reversed(ops_raw.split(chr(9))) if op
                            )
                        except Exception:
                            ops_cmds = "parse_err"
                    logger.warning(
                        "Decoded 0/%s tracks for VK playlist %s_%s (candidates=%s, ops=%s)",
                        len(raw_tracks),
                        owner,
                        pl_id,
                        len([c for c in candidates if c > 0]),
                        ops_cmds or "none",
                    )
                logger.info(
                    "Resolved VK playlist %s_%s title=%r total=%s playable=%s",
                    owner,
                    pl_id,
                    raw_result.get("title") or "",
                    raw_result.get("total_count") or 0,
                    len(tracks),
                )
                return {
                    "ok": True,
                    "title": str(raw_result.get("title") or ""),
                    "total_count": int(raw_result.get("total_count") or len(tracks)),
                    "tracks": tracks,
                }
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                if owns_ctx:
                    try:
                        ctx.close()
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

    def _send_bytes(self, code: int, data: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _is_authorized(self) -> bool:
        if not self.auth_token:
            return True
        provided = (self.headers.get("X-Camoucat-Token") or "").strip()
        return hmac.compare_digest(provided, self.auth_token)

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return None, (400, "invalid_content_length")
        if length <= 0 or length > _MAX_BODY_BYTES:
            return None, (400, "invalid_body_size")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None, (400, "invalid_json")
        if not isinstance(body, dict):
            return None, (400, "body_must_be_object")
        return body, None

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0]
        if route == "/health":
            self._send_json(200, {"ok": True, "engine": "camoucat"})
            return
        if route == "/vk/status":
            if not self._is_authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            self._send_json(200, _VK_LOGIN_MGR.status())
            return
        if route == "/vk/qr-login/qr.png":
            if not self._is_authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            png = _VK_LOGIN_MGR.qr_png()
            if not png:
                self._send_json(404, {"error": "qr_not_ready"})
                return
            self._send_bytes(200, png, "image/png")
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        route = self.path.split("?", 1)[0]
        if not self._is_authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        if route == "/vk/qr-login/start":
            body, _ = self._read_json_body()
            body = body or {}
            proxy_url = str(body.get("proxy_url") or "").strip()
            try:
                timeout_s = float(body.get("timeout_s") or 180.0)
            except (TypeError, ValueError):
                timeout_s = 180.0
            self._send_json(200, _VK_LOGIN_MGR.start(proxy_url=proxy_url, timeout_s=timeout_s))
            return
        if route == "/vk/qr-login/cancel":
            _VK_LOGIN_MGR.cancel()
            self._send_json(200, {"ok": True})
            return
        if route == "/vk/qr-login/code":
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], {"error": err[1]})
                return
            assert body is not None
            code_status, payload = _VK_LOGIN_MGR.submit_code(body.get("code"))
            self._send_json(code_status, payload)
            return
        if route == "/vk/playlist":
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(err[0], {"error": err[1]})
                return
            assert body is not None
            try:
                timeout_s = float(body.get("timeout_s") or 90.0)
            except (TypeError, ValueError):
                timeout_s = 90.0
            try:
                result = fetch_vk_playlist(
                    body.get("owner_id"),
                    body.get("playlist_id"),
                    access_hash=str(body.get("access_hash") or ""),
                    proxy_url=str(body.get("proxy_url") or "").strip(),
                    timeout_s=timeout_s,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:
                logger.exception("VK playlist fetch error: %s", exc)
                self._send_json(502, {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                return
            status_code = int(result.pop("http_status", 200))
            self._send_json(status_code, result)
            return
        if route != "/fetch":
            self._send_json(404, {"error": "not_found"})
            return
        body, err = self._read_json_body()
        if err is not None:
            self._send_json(err[0], {"error": err[1]})
            return
        assert body is not None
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
