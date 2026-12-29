"""Admin authentication and Telegram configuration/webhook handlers."""

from __future__ import annotations

import hmac
import threading
import time
from typing import Any

from backend.core import hash_password
from backend.modules.delivery import handle_telegram_update, telegram_request

from .state import SetCastServerState


_AUTH_FAIL_LOCK = threading.Lock()
_AUTH_FAIL_TIMES: list[float] = []
_AUTH_WINDOW_S = 30.0
_AUTH_MAX_FAILS = 10


def _check_auth_rate_limit() -> bool:
    """Return ``True`` when login attempts should be rejected with HTTP 429."""
    now = time.monotonic()
    with _AUTH_FAIL_LOCK:
        cutoff = now - _AUTH_WINDOW_S
        while _AUTH_FAIL_TIMES and _AUTH_FAIL_TIMES[0] < cutoff:
            _AUTH_FAIL_TIMES.pop(0)
        return len(_AUTH_FAIL_TIMES) >= _AUTH_MAX_FAILS


def _record_auth_failure() -> None:
    now = time.monotonic()
    with _AUTH_FAIL_LOCK:
        _AUTH_FAIL_TIMES.append(now)


def handle_auth_post(
    state: SetCastServerState,
    path: str,
    auth_header: str,
    body: dict[str, Any] | None,
) -> tuple[int, dict[str, Any]]:
    if path == "/api/auth/logout":
        ok, tok = state.verify_bearer(auth_header)
        if ok and tok:
            state.sessions.revoke(tok)
        return 200, {"ok": True}

    payload = body or {}
    if path == "/api/auth/setup":
        with state.setup_lock:
            if state.is_auth_configured():
                return 409, {"error": "Admin password is already configured."}
            pw = str(payload.get("password") or "")
            if len(pw) < 8:
                return 400, {"error": "Password must be at least 8 characters long."}
            state.store.set_admin_password_hash(hash_password(pw))
        token, exp = state.sessions.create()
        return 200, {"token": token, "expiresAt": exp, "mode": "password"}

    if not state.is_auth_configured():
        return 409, {"error": "Initial admin password setup is required."}
    if _check_auth_rate_limit():
        return 429, {"error": "Too many failed login attempts. Try again shortly."}
    if not state.verify_admin_password(str(payload.get("password") or "")):
        _record_auth_failure()
        return 401, {"error": "Invalid password"}
    token, exp = state.sessions.create()
    return 200, {"token": token, "expiresAt": exp, "mode": state.auth_mode()}


def handle_telegram_verify(
    state: SetCastServerState,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    channel_id = str(body.get("channelId") or "").strip()
    if not channel_id:
        return 400, {"error": "Specify a Telegram Channel ID or @username."}
    token, _ = state.store.get_telegram_credentials()
    if not token:
        return 400, {"error": "TELEGRAM_BOT_TOKEN is not set in server .env."}
    try:
        me = telegram_request(token, "getMe", {}, timeout_s=15.0)
        chat = telegram_request(
            token, "getChat", {"chat_id": channel_id}, timeout_s=15.0
        )
        state.store.set_telegram_channel_id(channel_id)
        cfg = state.get_telegram_status(force=True)
        return 200, {
            "config": cfg,
            "verified": {
                "botUsername": me.get("username") or "",
                "channelTitle": chat.get("title") or channel_id,
            },
        }
    except Exception as exc:
        return 400, {"error": str(exc)}


def handle_telegram_setup_webhook(
    state: SetCastServerState,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    token, _ = state.store.get_telegram_credentials()
    if not token:
        return 400, {"error": "TELEGRAM_BOT_TOKEN is not set in .env."}
    base = (
        str(body.get("publicBaseUrl") or "").strip() or state.public_base_url
    ).rstrip("/")
    if not base.startswith("https://"):
        return 400, {
            "error": "Telegram webhook requires an HTTPS URL (for example https://ictrl.duckdns.org)."
        }
    webhook_url = f"{base}/webhook/telegram"
    req_body: dict[str, Any] = {
        "url": webhook_url,
        "allowed_updates": ["message", "channel_post"],
    }
    if state.webhook_secret:
        req_body["secret_token"] = state.webhook_secret
    try:
        telegram_request(token, "setWebhook", req_body, timeout_s=20.0)
        cfg = state.get_telegram_status(force=True)
        return 200, {"ok": True, "webhookUrl": webhook_url, "config": cfg}
    except Exception as exc:
        return 400, {"error": str(exc)}


def verify_telegram_webhook_secret(
    state: SetCastServerState, secret_header: str
) -> bool:
    if not state.webhook_secret:
        return False
    return hmac.compare_digest((secret_header or "").strip(), state.webhook_secret)


def dispatch_telegram_webhook(
    state: SetCastServerState, update: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    handle_telegram_update(
        update,
        store=state.store,
        runner=state.runner,
        wake_event=state.wake_event,
        max_per_run=state.max_per_run,
        is_authorized_chat=state.is_authorized_tg_chat,
        effective_enrich_mode=state.effective_enrich_mode(),
    )
    return 200, {"ok": True}
