"""Authentication, session management, Telegram Mini App verification, and cookies parsing.

Isolates security-sensitive logic from HTTP routing (Single Responsibility Principle)
and relies strictly on Python's stdlib cryptographic primitives.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.parse
from typing import Any

from .models import CookiesPayload
from .utils import mask_secret, utc_now_iso

SESSION_TTL_SECONDS = 7 * 24 * 3600

__all__ = [
    "SESSION_TTL_SECONDS",
    "SessionManager",
    "hash_password",
    "mask_secret",
    "parse_cookies_payload",
    "verify_password",
    "verify_telegram_init_data",
]


def hash_password(password: str) -> str:
    """Hash a plaintext admin password with salted ``scrypt``."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32
    )
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Verify a password against a stored ``scrypt`` hash in constant time."""
    if not stored_hash or not password:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected)
    )
    return hmac.compare_digest(dk, expected)


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_s: int = 86400,
) -> dict[str, Any] | None:
    """Verify Telegram Web App (Mini App) ``initData`` HMAC-SHA256 signature.

    Returns ``{"authDate": int, "user": dict}`` when valid and fresh, else ``None``.
    """
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw or not token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(
            raw, keep_blank_values=True, strict_parsing=False
        )
    except ValueError:
        return None
    params: dict[str, str] = {}
    received_hash = ""
    for k, v in pairs:
        if k == "hash":
            received_hash = v.strip().lower()
        else:
            params[k] = v
    if not received_hash:
        return None

    try:
        auth_date = int(params.get("auth_date", ""))
    except ValueError:
        return None
    now_s = time.time()
    if auth_date <= 0 or (now_s - auth_date) > max_age_s or auth_date > (now_s + 300):
        return None

    data_check_string = "\n".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None

    user_info: dict[str, Any] = {}
    if "user" in params:
        try:
            parsed_u = json.loads(params["user"])
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(parsed_u, dict):
            return None
        user_info = parsed_u
    return {"authDate": auth_date, "user": user_info}


def parse_cookies_payload(raw_value: Any, kind: str) -> CookiesPayload | None:
    """Validate and normalize an uploaded Netscape ``cookies.txt`` payload.

    ``kind`` must be ``"youtube"`` or ``"mixcloud"`` so domain presence is checked.
    """
    if raw_value is None:
        return None
    content = ""
    if isinstance(raw_value, str):
        content = raw_value
    elif isinstance(raw_value, dict):
        content = str(raw_value.get("content") or "")
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None

    cookie_lines = []
    for line in normalized.split("\n"):
        t = line.strip()
        if not t:
            continue
        if (t.startswith("#HttpOnly_") or not t.startswith("#")) and len(
            t.split("\t")
        ) >= 6:
            cookie_lines.append(t)
    if not cookie_lines:
        raise ValueError("Netscape cookies.txt format not found (tab-separated lines expected).")

    domains = []
    for line in cookie_lines:
        clean = line[len("#HttpOnly_") :] if line.startswith("#HttpOnly_") else line
        domains.append((clean.split("\t")[0] or "").lower())

    if kind == "youtube" and not any(
        ("youtube.com" in d or "google.com" in d) for d in domains
    ):
        raise ValueError(
            "cookies.txt contains no cookies for youtube.com or google.com."
        )
    if kind == "mixcloud" and not any("mixcloud.com" in d for d in domains):
        raise ValueError("cookies.txt contains no cookies for mixcloud.com.")

    final_text = (
        normalized + "\n"
        if normalized.startswith("#")
        else f"# Netscape HTTP Cookie File\n{normalized}\n"
    )
    return CookiesPayload(
        content=final_text, line_count=len(cookie_lines), updated_at=utc_now_iso()
    )


class SessionManager:
    """Thread-safe in-memory Bearer token store with sliding cleanup on create."""

    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}

    def create(self) -> tuple[str, str]:
        """Issue a new opaque token and return ``(token, expires_at_iso)``."""
        token = secrets.token_urlsafe(32)
        exp = time.time() + self.ttl_seconds
        with self._lock:
            self._prune_unlocked()
            self._sessions[token] = exp
        exp_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp))
        return token, exp_iso

    def is_valid(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        with self._lock:
            exp = self._sessions.get(token)
            if exp is None:
                return False
            if exp <= now:
                self._sessions.pop(token, None)
                return False
            return True

    def revoke(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def _prune_unlocked(self) -> None:
        now = time.time()
        for k in [k for k, v in self._sessions.items() if v <= now]:
            self._sessions.pop(k, None)
