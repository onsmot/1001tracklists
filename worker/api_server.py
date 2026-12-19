"""Self-hosted HTTP REST API, Telegram Webhook, and SPA static server for SetCast VPS.

Uses Python stdlib ThreadingHTTPServer so no extra web framework dependency is required.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .audio_pipeline import validate_external_media_url
from .audio_search import search_audio_candidates
from .job_runner import JobRunner, compute_cue_status
from .local_store import LocalStore, utc_now_iso
from .models import (
    GENRE_OPTIONS,
    AppSettings,
    CookiesPayload,
    TrackItem,
    TracklistSummary,
)
from .scraper import ScraperClient, assert_safe_tracklist_url, matches_genre_filter
from .telegram_client import (
    build_telegram_post_texts,
    delete_telegram_messages,
    escape_html,
    notify_telegram_chat,
    telegram_request,
    update_published_telegram_post,
)

MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
SESSION_TTL_SECONDS = 7 * 24 * 3600

_SAFE_TRACKLIST_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,80}$")
_URL_IN_TEXT_RE = re.compile(r"https?://(?:www\.)?(?:1001tracklists\.com|1001\.tl)/\S+", re.I)


def mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••"
    return f"{s[:3]}••••••{s[-3:]}"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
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
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=len(expected))
    return hmac.compare_digest(dk, expected)


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_s: int = 86400,
) -> dict[str, Any] | None:
    """Verify Telegram Web App (Mini App) initData HMAC-SHA256 signature."""
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw or not token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
    except Exception:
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

    auth_date_raw = params.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except ValueError:
        return None
    if auth_date <= 0 or (time.time() - auth_date) > max_age_s:
        return None

    data_check_string = "\n".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None

    user_info: dict[str, Any] = {}
    if "user" in params:
        try:
            parsed_u = json.loads(params["user"])
            if isinstance(parsed_u, dict):
                user_info = parsed_u
        except Exception:
            pass
    return {"authDate": auth_date, "user": user_info}


def _parse_cookies_payload(raw_value: Any, kind: str) -> CookiesPayload | None:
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
        if t.startswith("#HttpOnly_") and len(t.split("\t")) >= 6:
            cookie_lines.append(t)
        elif not t.startswith("#") and len(t.split("\t")) >= 6:
            cookie_lines.append(t)
    if not cookie_lines:
        raise ValueError(
            "Не найден формат Netscape cookies.txt (строки с табуляцией)."
        )
    domains = []
    names = set()
    for line in cookie_lines:
        clean = line[len("#HttpOnly_") :] if line.startswith("#HttpOnly_") else line
        cols = clean.split("\t")
        domains.append((cols[0] or "").lower())
        names.add((cols[5] or "").strip())

    if kind == "youtube":
        if not any(("youtube.com" in d or "google.com" in d) for d in domains):
            raise ValueError("В cookies.txt нет ни одной cookie для youtube.com или google.com.")
    elif kind == "mixcloud":
        if not any("mixcloud.com" in d for d in domains):
            raise ValueError("В cookies.txt нет ни одной cookie для mixcloud.com.")

    final_text = normalized + "\n" if normalized.startswith("#") else f"# Netscape HTTP Cookie File\n{normalized}\n"
    return CookiesPayload(content=final_text, line_count=len(cookie_lines), updated_at=utc_now_iso())


def _normalize_chat_id_str(chat_id: str | int) -> str:
    s = str(chat_id or "").strip()
    if s.startswith("-100"):
        return s[4:]
    if s.startswith("-"):
        return s[1:]
    if s.startswith("@"):
        return s[1:].lower()
    return s.lower()


def _parse_tracks_from_payload(raw_tracks: Any) -> list[TrackItem]:
    if not isinstance(raw_tracks, list):
        return []
    out: list[TrackItem] = []
    for idx, item in enumerate(raw_tracks):
        if isinstance(item, dict):
            ti = TrackItem.from_dict(item)
            if not ti.position:
                ti.position = f"{idx + 1:02d}"
            if ti.title:
                out.append(ti)
    return out


class SessionManager:
    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}

    def create(self) -> tuple[str, str]:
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
        expired = [k for k, v in self._sessions.items() if v <= now]
        for k in expired:
            self._sessions.pop(k, None)


@dataclass
class SetCastServerState:
    store: LocalStore
    scraper: ScraperClient
    runner: JobRunner
    dist_dir: Path
    wake_event: threading.Event
    admin_secret: str = ""
    webhook_secret: str = ""
    allowed_origin: str = ""
    public_base_url: str = ""
    admin_chat_id: str = ""
    max_per_run: int = 8
    worker_running: bool = False
    sessions: SessionManager = field(default_factory=SessionManager)
    telegram_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    telegram_meta_cache: dict[str, Any] = field(default_factory=dict)
    telegram_meta_checked_at: float = 0.0
    setup_lock: threading.Lock = field(default_factory=threading.Lock)

    def is_auth_configured(self) -> bool:
        if self.admin_secret:
            return True
        return bool(self.store.get_admin_password_hash())

    def auth_mode(self) -> str:
        if self.admin_secret:
            return "env"
        if self.store.get_admin_password_hash():
            return "password"
        return "setup"

    def verify_admin_password(self, candidate: str) -> bool:
        if not candidate:
            return False
        if self.admin_secret:
            return hmac.compare_digest(candidate, self.admin_secret)
        return verify_password(candidate, self.store.get_admin_password_hash())

    def verify_bearer(self, auth_header: str) -> tuple[bool, str]:
        if not auth_header.startswith("Bearer "):
            return False, ""
        token = auth_header[7:].strip()
        if not token:
            return False, ""
        if self.admin_secret and hmac.compare_digest(token, self.admin_secret):
            return True, token
        if self.sessions.is_valid(token):
            return True, token
        return False, ""

    def get_telegram_status(self, force: bool = False) -> dict[str, Any]:
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id:
            return {
                "configured": False,
                "fromEnv": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
                "maskedToken": mask_secret(token),
                "channelId": channel_id,
            }
        now = time.time()
        with self.telegram_cache_lock:
            if not force and self.telegram_meta_cache and (now - self.telegram_meta_checked_at) < 300:
                return dict(self.telegram_meta_cache)
        status: dict[str, Any] = {
            "configured": True,
            "fromEnv": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
            "maskedToken": mask_secret(token),
            "channelId": channel_id,
        }
        try:
            me = telegram_request(token, "getMe", {}, timeout_s=15.0)
            chat = telegram_request(token, "getChat", {"chat_id": channel_id}, timeout_s=15.0)
            status["botUsername"] = me.get("username") or ""
            status["channelTitle"] = chat.get("title") or channel_id
            if chat.get("linked_chat_id"):
                status["linkedChatId"] = str(chat["linked_chat_id"])
            status["numericChannelId"] = str(chat.get("id") or "")
            try:
                wh = telegram_request(token, "getWebhookInfo", {}, timeout_s=10.0)
                if isinstance(wh, dict):
                    status["webhookUrl"] = str(wh.get("url") or "")
                    status["webhookPendingCount"] = int(wh.get("pending_update_count") or 0)
                    if wh.get("last_error_message"):
                        status["webhookLastError"] = str(wh["last_error_message"])
            except Exception:
                pass
        except Exception as exc:
            status["connectionError"] = str(exc)
        with self.telegram_cache_lock:
            self.telegram_meta_cache = dict(status)
            self.telegram_meta_checked_at = now
        return status

    def is_authorized_tg_chat(self, chat_id: str | int, user_id: str | int | None = None) -> bool:
        if self.admin_chat_id:
            allowed_keys = {_normalize_chat_id_str(x) for x in self.admin_chat_id.split(",") if x.strip()}
            if _normalize_chat_id_str(chat_id) in allowed_keys:
                return True
            if user_id is not None and _normalize_chat_id_str(user_id) in allowed_keys:
                return True
        status = self.get_telegram_status(force=False)
        linked = status.get("linkedChatId")
        if linked and _normalize_chat_id_str(chat_id) == _normalize_chat_id_str(linked):
            return True
        return False


def _make_handler(state: SetCastServerState) -> type[BaseHTTPRequestHandler]:
    dist_root = state.dist_dir.resolve()

    class SetCastHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep logs concise and avoid logging sensitive headers/query strings
            path = (self.path or "").split("?")[0]
            if path in ("/api/health", "/api/jobs"):
                return
            print(f"[api] {self.command} {path}")

        def _allowed_cors_origin(self) -> str | None:
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return None
            if state.allowed_origin:
                allowed = [o.strip().rstrip("/") for o in state.allowed_origin.split(",") if o.strip()]
                if origin.rstrip("/") in allowed:
                    return origin
            host = (self.headers.get("Host") or "").strip()
            try:
                parsed = urllib.parse.urlsplit(origin)
                if host and parsed.netloc.lower() == host.lower():
                    return origin
            except Exception:
                pass
            return None

        def _send_common_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            cors = self._allowed_cors_origin()
            if cors:
                self.send_header("Access-Control-Allow-Origin", cors)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Telegram-Init-Data")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_common_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Некорректный Content-Length") from exc
            if length < 0 or length > MAX_JSON_BODY_BYTES:
                raise ValueError("Слишком большой размер запроса")
            if length == 0:
                return {}
            body = self.rfile.read(length)
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception as exc:
                raise ValueError("Некорректный JSON в теле запроса") from exc
            if not isinstance(parsed, dict):
                raise ValueError("Ожидается JSON-объект")
            return parsed

        def _require_admin(self) -> tuple[bool, str]:
            ok, tok = state.verify_bearer(self.headers.get("Authorization") or "")
            if not ok:
                self._send_json(401, {"error": "Требуется авторизация"})
                return False, ""
            return True, tok

        def _require_admin_or_tg_webapp(self) -> dict[str, Any] | None:
            ok, _ = state.verify_bearer(self.headers.get("Authorization") or "")
            if ok:
                return {"authType": "admin", "updatedBy": "admin"}
            init_data = (self.headers.get("X-Telegram-Init-Data") or "").strip()
            bot_token, _ = state.store.get_telegram_credentials()
            tg_user = verify_telegram_init_data(init_data, bot_token)
            if tg_user is not None:
                uid = tg_user.get("user", {}).get("id")
                uname = tg_user.get("user", {}).get("username") or str(uid or "tg")
                return {"authType": "telegram_webapp", "updatedBy": f"@{uname}" if uname and not uname.startswith("@") else uname, "user": tg_user.get("user")}
            self._send_json(401, {"error": "Требуется авторизация или валидный Telegram initData"})
            return None

        def _serve_static(self, path: str) -> None:
            if not dist_root.exists():
                self._send_json(503, {"error": "Фронтенд (dist/) ещё не собран."})
                return
            rel = urllib.parse.unquote(path).lstrip("/")
            if not rel:
                rel = "index.html"
            candidate = (dist_root / rel).resolve()
            if not candidate.is_relative_to(dist_root):
                self._send_json(403, {"error": "Forbidden"})
                return
            if not candidate.is_file():
                # SPA fallback for client routes
                if "." in Path(rel).name:
                    self._send_json(404, {"error": "Not found"})
                    return
                candidate = (dist_root / "index.html").resolve()
                if not candidate.is_file():
                    self._send_json(404, {"error": "index.html not found"})
                    return
            data = candidate.read_bytes()
            ctype, _ = mimetypes.guess_type(str(candidate))
            self.send_response(200)
            self._send_common_headers()
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}")
            if candidate.name == "index.html":
                self.send_header("Cache-Control", "no-cache")
            else:
                self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _build_bootstrap(self) -> dict[str, Any]:
            settings = state.store.get_settings()
            auto_poll = state.store.get_auto_poll_state()
            yt_cookies = state.store.get_youtube_cookies()
            mc_cookies = state.store.get_mixcloud_cookies()
            feed_cache = state.store.get_feed_cache()
            history = [r.to_dict() for r in state.store.load_history()]
            jobs = [j.to_dict() for j in state.store.load_jobs(120)]
            qstats = state.store.queue_stats()
            tg_meta = state.get_telegram_status(force=False)
            return {
                "settings": settings.to_dict(),
                "autoPollState": auto_poll.to_dict(),
                "youtubeCookies": (
                    {"lineCount": yt_cookies.line_count, "updatedAt": yt_cookies.updated_at}
                    if yt_cookies
                    else None
                ),
                "mixcloudCookies": (
                    {"lineCount": mc_cookies.line_count, "updatedAt": mc_cookies.updated_at}
                    if mc_cookies
                    else None
                ),
                "telegramMeta": tg_meta,
                "feedCache": feed_cache,
                "history": history,
                "jobs": jobs,
                "queueStats": qstats,
                "trackedCount": len(state.store.get_tracked_releases()),
            }

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._send_common_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/health":
                qstats = state.store.queue_stats()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "db": True,
                        "mode": "vps",
                        "queuePending": qstats["pending"],
                        "queueActive": qstats["active"],
                        "queueFailed": qstats["failed"],
                        "workerRunning": state.worker_running,
                    },
                )
                return

            if path == "/api/auth/status":
                self._send_json(
                    200,
                    {
                        "configured": state.is_auth_configured(),
                        "needsSetup": not state.is_auth_configured(),
                        "mode": state.auth_mode(),
                    },
                )
                return

            if path == "/api/genres":
                self._send_json(200, {"genres": GENRE_OPTIONS})
                return

            if path.startswith("/api/cue-points/"):
                actor = self._require_admin_or_tg_webapp()
                if actor is None:
                    return
                tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
                if not _SAFE_TRACKLIST_ID_RE.match(tid):
                    self._send_json(400, {"error": "Некорректный ID треклиста"})
                    return
                cues = state.store.get_cue_points(tid)
                record = state.store.get_history_record(tid)
                if cues:
                    self._send_json(200, {"cuePoints": cues, "title": record.title if record else ""})
                    return
                if record:
                    self._send_json(
                        200,
                        {
                            "cuePoints": {
                                "tracklistId": record.tracklist_id,
                                "tracks": [t.to_dict() for t in (record.tracks or [])],
                                "cueStatus": record.cue_status or compute_cue_status(record.tracks or []),
                                "source": "history",
                                "audioUrl": None,
                                "updatedAt": record.updated_at or record.published_at,
                                "updatedBy": None,
                            },
                            "title": record.title,
                        },
                    )
                    return
                self._send_json(404, {"error": "Треклист не найден"})
                return

            if path.startswith("/api/"):
                ok, _ = self._require_admin()
                if not ok:
                    return

                if path == "/api/bootstrap":
                    self._send_json(200, self._build_bootstrap())
                    return

                if path == "/api/tracklists":
                    genre = (qs.get("genre", [""])[0] or "").strip()
                    only_audio = (qs.get("onlyAudio", ["1"])[0] or "1").lower() in ("1", "true", "yes")
                    refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                    feed_cache = state.store.get_feed_cache()
                    raw_items: list[TracklistSummary] = []
                    if refresh or not feed_cache or not feed_cache.get("items"):
                        try:
                            raw_items = state.scraper.fetch_latest_tracklists(genre_slug=genre, include_ajax_enrichment=True)
                            if not genre and raw_items:
                                feed_cache = state.store.save_feed_cache(raw_items[:60], source="vps")
                        except Exception as exc:
                            if not feed_cache:
                                self._send_json(502, {"error": f"Не удалось загрузить 1001Tracklists: {exc}"})
                                return
                    if not raw_items and feed_cache and isinstance(feed_cache.get("items"), list):
                        raw_items = [TracklistSummary.from_dict(it) for it in feed_cache["items"] if isinstance(it, dict)]

                    published_ids = {r.tracklist_id for r in state.store.load_history()}
                    filtered: list[dict[str, Any]] = []
                    for it in raw_items:
                        if genre and not matches_genre_filter(it, genre):
                            continue
                        if only_audio and not (it.has_downloadable_source or it.audio_status == "unknown"):
                            continue
                        d = it.to_dict()
                        d["published"] = it.id in published_ids
                        filtered.append(d)

                    self._send_json(
                        200,
                        {
                            "items": filtered,
                            "updatedAt": feed_cache.get("updatedAt") if feed_cache else None,
                            "source": feed_cache.get("source") if feed_cache else "vps",
                        },
                    )
                    return

                if path == "/api/jobs":
                    self._send_json(
                        200,
                        {
                            "jobs": [j.to_dict() for j in state.store.load_jobs(120)],
                            "queueStats": state.store.queue_stats(),
                        },
                    )
                    return

                if path == "/api/history":
                    self._send_json(
                        200,
                        {"history": [r.to_dict() for r in state.store.load_history()]},
                    )
                    return

                if path == "/api/telegram/status":
                    force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true")
                    self._send_json(200, {"config": state.get_telegram_status(force=force)})
                    return

                self._send_json(404, {"error": "API endpoint not found"})
                return

            self._serve_static(path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/webhook/telegram":
                self._handle_telegram_webhook()
                return

            if path == "/api/auth/setup":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                with state.setup_lock:
                    if state.is_auth_configured():
                        self._send_json(409, {"error": "Пароль администратора уже задан."})
                        return
                    pw = str(body.get("password") or "")
                    if len(pw) < 8:
                        self._send_json(400, {"error": "Пароль должен содержать минимум 8 символов."})
                        return
                    state.store.set_admin_password_hash(hash_password(pw))
                token, exp = state.sessions.create()
                self._send_json(200, {"token": token, "expiresAt": exp, "mode": "password"})
                return

            if path == "/api/auth/login":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if not state.is_auth_configured():
                    self._send_json(409, {"error": "Требуется первичная настройка пароля администратора."})
                    return
                pw = str(body.get("password") or "")
                if not state.verify_admin_password(pw):
                    time.sleep(0.35)
                    self._send_json(401, {"error": "Неверный пароль"})
                    return
                token, exp = state.sessions.create()
                self._send_json(200, {"token": token, "expiresAt": exp, "mode": state.auth_mode()})
                return

            if path == "/api/auth/logout":
                ok, tok = state.verify_bearer(self.headers.get("Authorization") or "")
                if ok and tok:
                    state.sessions.revoke(tok)
                self._send_json(200, {"ok": True})
                return

            ok, _ = self._require_admin()
            if not ok:
                return

            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/inspect":
                raw_url = str(body.get("url") or "").strip()
                force_refresh = bool(body.get("forceRefresh", False))
                try:
                    safe_url = assert_safe_tracklist_url(raw_url)
                    tid_m = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I)
                    tid = tid_m.group(1) if tid_m else ""
                    cached_details = (
                        None if force_refresh or not tid else state.store.get_cached_tracklist_details(tid)
                    )
                    if cached_details is not None:
                        self._send_json(200, {"details": cached_details.to_dict(), "cached": True})
                    else:
                        details = state.scraper.fetch_tracklist_details(safe_url, force_refresh=force_refresh)
                        state.store.save_tracklist_details(details)
                        self._send_json(200, {"details": details.to_dict(), "cached": False})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/search-audio":
                title = str(body.get("title") or "").strip()
                performer = str(body.get("performer") or "").strip()
                date = str(body.get("date") or "").strip()
                duration = str(body.get("duration") or "").strip()
                if not title and not performer:
                    self._send_json(400, {"error": "Укажите название или исполнителя для поиска."})
                    return
                candidates = search_audio_candidates(
                    title=title,
                    performer=performer,
                    date=date,
                    duration=duration,
                    proxy_url=state.scraper.proxy_url,
                    min_score=25.0,
                    max_results=10,
                    include_ytdlp_search=bool(body.get("includeYtdlp", True)),
                )
                self._send_json(200, {"candidates": candidates})
                return

            if path == "/api/jobs":
                try:
                    raw_url = str(body.get("tracklistUrl") or "").strip()
                    custom_audio = str(body.get("customAudioUrl") or "").strip()
                    if custom_audio:
                        validate_external_media_url(custom_audio)
                    job = state.runner.enqueue_publish_job(
                        tracklist_url=raw_url,
                        tracklist_id=str(body.get("tracklistId") or "").strip(),
                        title=str(body.get("title") or "").strip(),
                        performer=str(body.get("performer") or "").strip(),
                        artwork_url=str(body.get("artworkUrl") or "").strip(),
                        audio_format=str(body.get("format") or "").strip(),
                        publish_mode=str(body.get("publishMode") or "").strip(),
                        send_to_telegram=bool(body.get("sendToTelegram", True)),
                        custom_audio_url=custom_audio,
                        custom_artwork_url=str(body.get("customArtworkUrl") or "").strip(),
                    )
                    state.wake_event.set()
                    self._send_json(200, {"job": job.to_dict(), "queueStats": state.store.queue_stats()})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            retry_m = re.match(r"^/api/jobs/([^/]+)/retry$", path)
            if retry_m:
                job_id = urllib.parse.unquote(retry_m.group(1))
                job = state.runner.retry_job(job_id)
                if not job:
                    self._send_json(404, {"error": "Задача не найдена"})
                    return
                state.wake_event.set()
                self._send_json(200, {"job": job.to_dict(), "queueStats": state.store.queue_stats()})
                return

            if path == "/api/poll/now":
                state.wake_event.set()
                def _run_poll_bg() -> None:
                    try:
                        res = state.runner.run_auto_poll_once(max_enqueue=state.max_per_run)
                        st = state.store.get_auto_poll_state()
                        st.last_poll_at = utc_now_iso()
                        st.last_poll_result = {"scanned": int(res["scanned"]), "enqueued": int(res["enqueued"])}
                        state.store.save_auto_poll_state(st)
                        state.wake_event.set()
                    except Exception as exc:
                        print(f"[api] manual poll error: {exc}")

                threading.Thread(target=_run_poll_bg, daemon=True).start()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "started": True,
                        "lastPollAt": utc_now_iso(),
                        "lastPollResult": {"scanned": 0, "enqueued": 0},
                    },
                )
                return

            if path == "/api/telegram/verify":
                channel_id = str(body.get("channelId") or "").strip()
                if not channel_id:
                    self._send_json(400, {"error": "Укажите Telegram Channel ID или @username."})
                    return
                token, _ = state.store.get_telegram_credentials()
                if not token:
                    self._send_json(400, {"error": "TELEGRAM_BOT_TOKEN не задан в .env на сервере."})
                    return
                try:
                    me = telegram_request(token, "getMe", {}, timeout_s=15.0)
                    chat = telegram_request(token, "getChat", {"chat_id": channel_id}, timeout_s=15.0)
                    state.store.set_telegram_channel_id(channel_id)
                    cfg = state.get_telegram_status(force=True)
                    self._send_json(
                        200,
                        {
                            "config": cfg,
                            "verified": {
                                "botUsername": me.get("username") or "",
                                "channelTitle": chat.get("title") or channel_id,
                            },
                        },
                    )
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/telegram/setup-webhook":
                token, _ = state.store.get_telegram_credentials()
                if not token:
                    self._send_json(400, {"error": "TELEGRAM_BOT_TOKEN не задан в .env."})
                    return
                base = (str(body.get("publicBaseUrl") or "").strip() or state.public_base_url).rstrip("/")
                if not base.startswith("https://"):
                    self._send_json(400, {"error": "Для Telegram webhook нужен HTTPS URL (например https://ictrl.duckdns.org)."})
                    return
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
                    self._send_json(200, {"ok": True, "webhookUrl": webhook_url, "config": cfg})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/telegram/update-post":
                self._handle_update_post(body)
                return

            if path == "/api/telegram/delete-post":
                self._handle_delete_post(body)
                return

            self._send_json(404, {"error": "API endpoint not found"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path.startswith("/api/cue-points/"):
                actor = self._require_admin_or_tg_webapp()
                if actor is None:
                    return
                tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
                if not _SAFE_TRACKLIST_ID_RE.match(tid):
                    self._send_json(400, {"error": "Некорректный ID треклиста"})
                    return
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                tracks = _parse_tracks_from_payload(body.get("tracks"))
                cue_status = str(body.get("cueStatus") or compute_cue_status(tracks) or "manual")
                audio_url_raw = str(body.get("audioUrl") or "").strip()
                safe_audio_url = None
                if audio_url_raw:
                    try:
                        safe_audio_url = validate_external_media_url(audio_url_raw)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                saved = state.store.save_cue_points(
                    tracklist_id=tid,
                    tracks=tracks,
                    cue_status=cue_status,
                    source=actor["authType"],
                    audio_url=safe_audio_url,
                    updated_by=actor["updatedBy"],
                )
                updated_record = state.store.update_history_record(
                    tid,
                    tracks=[t.to_dict() for t in tracks],
                    trackCount=len(tracks),
                    cueStatus=cue_status,
                )
                tg_warning = None
                if body.get("updateTelegram") and updated_record:
                    try:
                        token, ch_id = state.store.get_telegram_credentials()
                        if token and (updated_record.telegram_channel_id or ch_id):
                            settings = state.store.get_settings()
                            _, tl_html, full_html = build_telegram_post_texts(
                                url=updated_record.tracklist_url,
                                date=updated_record.date or "",
                                genres=updated_record.genres,
                                tracks=tracks,
                                settings=settings,
                            )
                            update_published_telegram_post(
                                token=token,
                                channel_id=updated_record.telegram_channel_id or ch_id,
                                record=updated_record,
                                tracklist_html=tl_html,
                                full_caption_html=full_html,
                            )
                    except Exception as exc:
                        tg_warning = str(exc)
                self._send_json(200, {"cuePoints": saved, "telegramWarning": tg_warning})
                return

            ok, _ = self._require_admin()
            if not ok:
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            if path == "/api/settings":
                key = str(body.get("key") or "app_settings")
                val = body.get("value")
                try:
                    if key == "app_settings":
                        settings = AppSettings.from_dict(val if isinstance(val, dict) else body)
                        state.store.save_settings(settings)
                        state.wake_event.set()
                        self._send_json(200, {"ok": True, "settings": settings.to_dict()})
                        return
                    if key == "youtube_cookies":
                        payload = _parse_cookies_payload(val, "youtube")
                        state.store.save_youtube_cookies(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "cookies": (
                                    {"configured": True, "lineCount": payload.line_count, "updatedAt": payload.updated_at}
                                    if payload
                                    else {"configured": False, "lineCount": 0}
                                ),
                            },
                        )
                        return
                    if key == "mixcloud_cookies":
                        payload = _parse_cookies_payload(val, "mixcloud")
                        state.store.save_mixcloud_cookies(payload)
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "cookies": (
                                    {"configured": True, "lineCount": payload.line_count, "updatedAt": payload.updated_at}
                                    if payload
                                    else {"configured": False, "lineCount": 0}
                                ),
                            },
                        )
                        return
                    self._send_json(400, {"error": "Unknown settings key"})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                return

            self._send_json(404, {"error": "API endpoint not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            ok, _ = self._require_admin()
            if not ok:
                return

            if path == "/api/jobs":
                state.store.clear_finished_jobs()
                self._send_json(
                    200,
                    {"ok": True, "jobs": [j.to_dict() for j in state.store.load_jobs(120)]},
                )
                return

            if path.startswith("/api/jobs/"):
                job_id = urllib.parse.unquote(path[len("/api/jobs/") :]).strip()
                state.store.delete_job(job_id)
                self._send_json(
                    200,
                    {"ok": True, "jobs": [j.to_dict() for j in state.store.load_jobs(120)]},
                )
                return

            if path == "/api/history":
                state.store.clear_history()
                self._send_json(200, {"ok": True, "history": []})
                return

            self._send_json(404, {"error": "API endpoint not found"})

        def _handle_update_post(self, body: dict[str, Any]) -> None:
            tracklist_id = str(body.get("tracklistId") or "").strip()
            record = state.store.get_history_record(tracklist_id)
            if not record:
                self._send_json(404, {"error": "Запись не найдена в SQLite."})
                return
            token, channel_id = state.store.get_telegram_credentials()
            if not token or not (record.telegram_channel_id or channel_id):
                self._send_json(400, {"error": "Telegram не настроен на сервере."})
                return
            settings = state.store.get_settings()
            eff_settings = AppSettings(
                audio_format=settings.audio_format,
                publish_mode=settings.publish_mode,
                auto_poll_enabled=settings.auto_poll_enabled,
                auto_poll_interval_minutes=settings.auto_poll_interval_minutes,
                auto_publish_genres=settings.auto_publish_genres,
                include_genres_hashtags=bool(body.get("includeGenresHashtags", settings.include_genres_hashtags)),
                include_source_link=bool(body.get("includeSourceLink", settings.include_source_link)),
                custom_footer=str(body.get("customFooter") if body.get("customFooter") is not None else settings.custom_footer),
            )
            tracks = _parse_tracks_from_payload(body.get("tracks")) if body.get("tracks") else (record.tracks or [])
            genres = str(body.get("genres") if body.get("genres") is not None else record.genres)
            date = str(body.get("date") if body.get("date") is not None else (record.date or ""))
            target_placement = body.get("targetPlacement")
            if target_placement not in ("audio_caption", "messages", None):
                target_placement = None

            _, tl_html, full_html = build_telegram_post_texts(
                url=record.tracklist_url,
                date=date,
                genres=genres,
                tracks=tracks,
                settings=eff_settings,
            )
            try:
                old_target = record.telegram_tracklist_target
                res = update_published_telegram_post(
                    token=token,
                    channel_id=record.telegram_channel_id or channel_id,
                    record=record,
                    tracklist_html=tl_html,
                    full_caption_html=full_html,
                    target_placement=target_placement,
                )
                deleted_cnt = 0
                if (
                    body.get("deleteOldComments")
                    and target_placement == "audio_caption"
                    and old_target
                    and old_target.placement == "messages"
                ):
                    deleted_cnt = len(old_target.message_ids)
                updated = state.store.update_history_record(
                    record.tracklist_id,
                    genres=genres,
                    date=date,
                    tracks=[t.to_dict() for t in tracks],
                    trackCount=len(tracks),
                    cueStatus=compute_cue_status(tracks),
                    telegramChannelId=res["channelId"],
                    telegramPhotoMessageId=res.get("photoMessageId"),
                    telegramAudioMessageId=res.get("audioMessageId"),
                    telegramTracklistTarget=(
                        res["tracklistTarget"].to_dict() if res.get("tracklistTarget") else None
                    ),
                )
                self._send_json(
                    200,
                    {
                        "record": (updated or record).to_dict(),
                        "deletedCommentCount": deleted_cnt,
                    },
                )
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def _handle_delete_post(self, body: dict[str, Any]) -> None:
            tracklist_id = str(body.get("tracklistId") or "").strip()
            delete_tg = bool(body.get("deleteFromTelegram", False))
            record = state.store.get_history_record(tracklist_id)
            deleted_count = 0
            tg_warning = None
            if delete_tg and record:
                token, channel_id = state.store.get_telegram_credentials()
                ch = record.telegram_channel_id or channel_id
                if token and ch:
                    try:
                        ids = [
                            m
                            for m in (
                                record.telegram_photo_message_id,
                                record.telegram_audio_message_id,
                                record.telegram_message_id,
                            )
                            if m and m > 0
                        ]
                        deleted_count += delete_telegram_messages(token, ch, list(dict.fromkeys(ids)))
                        tgt = record.telegram_tracklist_target
                        if tgt and tgt.placement == "messages" and tgt.chat_id and tgt.message_ids:
                            deleted_count += delete_telegram_messages(token, tgt.chat_id, tgt.message_ids)
                    except Exception as exc:
                        tg_warning = str(exc)
            state.store.delete_history_record(tracklist_id)
            self._send_json(
                200,
                {
                    "ok": True,
                    "deletedTelegramCount": deleted_count,
                    "telegramWarning": tg_warning,
                },
            )

        def _handle_telegram_webhook(self) -> None:
            if state.webhook_secret:
                got = (self.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
                if not hmac.compare_digest(got, state.webhook_secret):
                    self._send_json(401, {"error": "Invalid webhook secret"})
                    return
            try:
                update = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            # Acknowledge quickly; persist automatic channel forwards synchronously
            msg = update.get("message")
            if isinstance(msg, dict):
                # 1) Save automatic forward mapping from target channel -> discussion group
                if msg.get("is_automatic_forward"):
                    fwd_chat = msg.get("forward_from_chat") or (msg.get("forward_origin") or {}).get("chat") or {}
                    fwd_msg_id = msg.get("forward_from_message_id") or (msg.get("forward_origin") or {}).get("message_id")
                    disc_chat_id = (msg.get("chat") or {}).get("id")
                    disc_msg_id = msg.get("message_id")
                    if fwd_chat.get("id") and fwd_msg_id and disc_chat_id and disc_msg_id:
                        state.store.save_telegram_forward(
                            channel_id=fwd_chat["id"],
                            channel_message_id=int(fwd_msg_id),
                            discussion_chat_id=int(disc_chat_id),
                            discussion_message_id=int(disc_msg_id),
                        )

                # 2) Handle admin bot commands
                text = str(msg.get("text") or "").strip()
                chat_id = (msg.get("chat") or {}).get("id")
                user_id = (msg.get("from") or {}).get("id")
                if text.startswith("/") and chat_id is not None and state.is_authorized_tg_chat(chat_id, user_id):
                    token, _ = state.store.get_telegram_credentials()
                    cmd = text.split()[0].split("@")[0].lower()
                    if cmd in ("/start", "/help"):
                        notify_telegram_chat(
                            token,
                            str(chat_id),
                            "<b>SetCast VPS Bot</b>\n"
                            "/status — статус очереди и сервера\n"
                            "/queue — последние задачи\n"
                            "/poll — проверить свежие сеты на 1001Tracklists\n"
                            "/publish &lt;url&gt; — поставить сет в очередь",
                        )
                    elif cmd in ("/status", "/queue"):
                        qs = state.store.queue_stats()
                        notify_telegram_chat(
                            token,
                            str(chat_id),
                            f"<b>SetCast очередь</b>\n"
                            f"В очереди: {qs['pending']}\n"
                            f"В работе: {qs['active']}\n"
                            f"Готово: {qs['completed']}\n"
                            f"Ошибки: {qs['failed']}",
                        )
                    elif cmd == "/poll":
                        state.wake_event.set()
                        def _poll() -> None:
                            try:
                                res = state.runner.run_auto_poll_once(max_enqueue=state.max_per_run)
                                notify_telegram_chat(
                                    token,
                                    str(chat_id),
                                    f"Проверка завершена: найдено {res['scanned']}, добавлено в очередь {res['enqueued']}.",
                                )
                                state.wake_event.set()
                            except Exception as exc:
                                notify_telegram_chat(token, str(chat_id), f"Ошибка проверки: {escape_html(str(exc))}")
                        threading.Thread(target=_poll, daemon=True).start()
                    elif cmd == "/publish":
                        m_url = _URL_IN_TEXT_RE.search(text)
                        if not m_url:
                            notify_telegram_chat(token, str(chat_id), "Укажите ссылку на 1001tracklists.com после /publish")
                        else:
                            try:
                                job = state.runner.enqueue_publish_job(
                                    tracklist_url=m_url.group(0),
                                    send_to_telegram=True,
                                )
                                state.wake_event.set()
                                notify_telegram_chat(
                                    token,
                                    str(chat_id),
                                    f"Поставлено в очередь (#{job.queue_order}): {escape_html(job.tracklist_url)}",
                                )
                            except Exception as exc:
                                notify_telegram_chat(token, str(chat_id), f"Ошибка: {escape_html(str(exc))}")

            self._send_json(200, {"ok": True})

    return SetCastHandler


def create_http_server(host: str, port: int, state: SetCastServerState) -> ThreadingHTTPServer:
    handler_cls = _make_handler(state)
    return ThreadingHTTPServer((host, port), handler_cls)
