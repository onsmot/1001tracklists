"""Reusable base HTTP request handler with CORS, JSON I/O, auth, and static serving."""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from backend.core import (
    env_bool,
    inc_http_request,
    normalize_chat_key,
    verify_telegram_init_data,
)

from .state import SetCastServerState

logger = logging.getLogger("api")

MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
SAFE_TRACKLIST_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,80}$")


def _classify_route_group(path: str) -> str:
    if path == "/webhook/telegram":
        return "webhook_telegram"
    if path == "/api/internal/alerts/grafana":
        return "api_internal_alerts"
    if path.startswith("/api/internal/"):
        return "api_internal"
    if path.startswith("/api/auth/"):
        return "api_auth"
    if path == "/api/health":
        return "health"
    if path == "/api/jobs":
        return "api_jobs"
    if path == "/metrics":
        return "metrics"
    if path.startswith("/api/"):
        return "api_admin"
    return "static"


class BaseApiHandler(BaseHTTPRequestHandler):
    """Base HTTP handler providing reusable JSON, CORS, auth, and SPA static helpers.

    Subclasses bind :attr:`state` and :attr:`dist_root` via :func:`create_http_server`
    (or subclass directly for custom endpoints/tests).
    """

    protocol_version = "HTTP/1.1"
    state: SetCastServerState
    dist_root: Path

    def log_message(self, format: str, *args: Any) -> None:
        """Log concise request lines with status code while skipping noisy healthy polls."""
        path = (self.path or "").split("?")[0]
        status_code = 0
        if len(args) >= 2:
            raw_code = str(args[1]).strip()
            if raw_code.isdigit():
                status_code = int(raw_code)
        if status_code:
            inc_http_request(_classify_route_group(path), status_code)
        if path in ("/api/health", "/api/jobs", "/metrics") and status_code < 400:
            return
        if status_code >= 500:
            logger.error("%s %s status=%d", self.command, path, status_code)
        elif status_code >= 400:
            logger.warning("%s %s status=%d", self.command, path, status_code)
        elif status_code:
            logger.info("%s %s status=%d", self.command, path, status_code)
        else:
            logger.info("%s %s", self.command, path)

    def allowed_cors_origin(self) -> str | None:
        """Return the echoed ``Origin`` header only if it matches policy or ``Host``."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return None
        if self.state.allowed_origin:
            allowed = [
                o.strip().rstrip("/")
                for o in self.state.allowed_origin.split(",")
                if o.strip()
            ]
            if origin.rstrip("/") in allowed:
                return origin
        host = (self.headers.get("Host") or "").strip()
        try:
            parsed = urllib.parse.urlsplit(origin)
            if host and parsed.netloc.lower() == host.lower():
                return origin
        except ValueError:
            return None
        return None

    def send_common_headers(self) -> None:
        """Emit baseline security headers and conditional CORS headers."""
        self.send_header("X-Content-Type-Options", "nosniff")
        if not env_bool("ALLOW_IFRAME", False):
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        cors = self.allowed_cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, X-Telegram-Init-Data",
            )
            self.send_header(
                "Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"
            )

    _body_read: bool = False

    def _drain_unread_body(self) -> None:
        if self._body_read or self.command not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            length = 0
        if 0 < length <= 65536:
            self.rfile.read(length)
            self._body_read = True
        elif length > 65536:
            self.close_connection = True

    def send_json(self, status: int, payload: Any) -> None:
        """Serialize *payload* as UTF-8 JSON with ``Cache-Control: no-store``."""
        if status >= 400:
            self._drain_unread_body()
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def read_json_body(self) -> dict[str, Any]:
        """Read and validate a JSON object body up to :data:`MAX_JSON_BODY_BYTES`.

        Raises:
            ValueError: On invalid ``Content-Length``, oversized body, or non-object JSON.
        """
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Некорректный Content-Length") from exc
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            raise ValueError("Слишком большой размер запроса")
        if length == 0:
            self._body_read = True
            return {}
        body = self.rfile.read(length)
        self._body_read = True
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Некорректный JSON в теле запроса") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Ожидается JSON-объект")
        return parsed

    def require_admin(self) -> tuple[bool, str]:
        """Require a valid Bearer token, sending HTTP 401 otherwise."""
        ok, tok = self.state.verify_bearer(self.headers.get("Authorization") or "")
        if not ok:
            self.send_json(401, {"error": "Требуется авторизация"})
            return False, ""
        return True, tok

    def require_admin_or_tg_webapp(self) -> dict[str, Any] | None:
        """Accept either an admin Bearer token or a verified Telegram WebApp ``initData``."""
        ok, _ = self.state.verify_bearer(self.headers.get("Authorization") or "")
        if ok:
            return {"authType": "admin", "updatedBy": "admin"}
        init_data = (self.headers.get("X-Telegram-Init-Data") or "").strip()
        bot_token, _ = self.state.store.get_telegram_credentials()
        tg_user = verify_telegram_init_data(init_data, bot_token)
        if tg_user is not None:
            user_obj = (
                tg_user.get("user") if isinstance(tg_user.get("user"), dict) else {}
            )
            uid = user_obj.get("id")
            allowed_keys = {
                normalize_chat_key(x)
                for x in (self.state.admin_chat_id or "").split(",")
                if x.strip()
            }
            if (
                not allowed_keys
                or uid is None
                or normalize_chat_key(uid) not in allowed_keys
            ):
                self.send_json(
                    403, {"error": "Пользователь Telegram не входит в список администраторов"}
                )
                return None
            uname = user_obj.get("username") or str(uid or "tg")
            return {
                "authType": "telegram_webapp",
                "updatedBy": f"@{uname}"
                if uname and not uname.startswith("@")
                else uname,
                "user": user_obj,
            }
        self.send_json(
            401, {"error": "Требуется авторизация или валидный Telegram initData"}
        )
        return None

    def serve_static(self, path: str) -> None:
        """Serve built SPA assets strictly inside :attr:`dist_root` with SPA fallback."""
        if not self.dist_root.exists():
            self.send_json(503, {"error": "Фронтенд (dist/) ещё не собран."})
            return
        rel = urllib.parse.unquote(path).lstrip("/") or "index.html"
        root = self.dist_root.resolve()
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root):
            self.send_json(403, {"error": "Forbidden"})
            return
        if not candidate.is_file():
            if "." in Path(rel).name:
                self.send_json(404, {"error": "Not found"})
                return
            candidate = (self.dist_root / "index.html").resolve()
            if not candidate.is_file():
                self.send_json(404, {"error": "index.html not found"})
                return
        data = candidate.read_bytes()
        ctype, _ = mimetypes.guess_type(str(candidate))
        self.send_response(200)
        self.send_common_headers()
        self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}")
        self.send_header(
            "Cache-Control",
            "no-cache" if candidate.name == "index.html" else "public, max-age=86400",
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
