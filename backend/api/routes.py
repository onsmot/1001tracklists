"""REST API, Telegram webhook, and SPA route dispatching for SetCast."""

from __future__ import annotations

import logging
import re
import urllib.parse
from typing import Any
from collections.abc import Callable

from backend.core import GENRE_OPTIONS, parse_bool
from backend.modules.pipeline import compute_cue_status
from backend.observability import (
    handle_grafana_alert,
    is_loopback_client,
    render_prometheus_metrics,
)

logger = logging.getLogger("api")

from .admin_handlers import (
    dispatch_telegram_webhook,
    handle_auth_post,
    handle_telegram_setup_webhook,
    handle_telegram_verify,
    verify_telegram_webhook_secret,
)
from .internal_handlers import (
    handle_internal_config,
    handle_internal_enrich_next,
    handle_internal_enrich_result,
    handle_internal_feed_ingest,
    handle_internal_status,
    handle_internal_tracked_next,
    handle_internal_tracked_result,
)
from .job_handlers import (
    handle_enqueue_job,
    handle_get_tracklists,
    handle_inspect,
    handle_poll_now,
    handle_search_audio,
    handle_submit_job_details,
)
from .cue_editor_handlers import (
    handle_delete_cue_analysis_entry,
    handle_get_cue_analysis_job,
    handle_get_cue_media,
    handle_list_cue_analysis_history,
    handle_start_cue_analysis,
    resolve_cached_audio_path,
    verify_cue_audio_token,
)
from .post_handlers import (
    handle_delete_post,
    handle_save_cue_points,
    handle_save_settings,
    handle_update_post,
)
from .responses import SAFE_TRACKLIST_ID_RE, BaseApiHandler

_INTERNAL_POST_ROUTES: dict[str, Callable[..., tuple[int, dict[str, Any]]]] = {
    "/api/internal/feed/ingest": handle_internal_feed_ingest,
    "/api/internal/enrich/result": handle_internal_enrich_result,
    "/api/internal/tracked/result": handle_internal_tracked_result,
}

_ADMIN_POST_ROUTES: dict[str, Callable[..., tuple[int, dict[str, Any]]]] = {
    "/api/inspect": handle_inspect,
    "/api/search-audio": handle_search_audio,
    "/api/jobs": handle_enqueue_job,
    "/api/cue-editor/analyze": handle_start_cue_analysis,
    "/api/telegram/verify": handle_telegram_verify,
    "/api/telegram/setup-webhook": handle_telegram_setup_webhook,
    "/api/telegram/update-post": handle_update_post,
    "/api/telegram/delete-post": handle_delete_post,
}

_JOB_RETRY_RE = re.compile(r"^/api/jobs/([^/]+)/retry$")
_JOB_DETAILS_RE = re.compile(r"^/api/jobs/([^/]+)/details$")
_CUE_JOB_RE = re.compile(r"^/api/cue-editor/jobs/([^/]+)$")
_CUE_MEDIA_RE = re.compile(r"^/api/cue-editor/media/([^/]+)$")
_CUE_AUDIO_RE = re.compile(r"^/api/cue-editor/audio/([^/]+)$")
_CUE_HISTORY_DEL_RE = re.compile(r"^/api/cue-editor/history/([^/]+)$")
_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_int_query(
    qs: dict[str, list[str]], key: str, default: int | None = None
) -> int | None:
    raw = (qs.get(key, [""])[0] or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class SetCastHandler(BaseApiHandler):
    """Concrete HTTP handler mapping SetCast REST endpoints and Telegram webhook."""

    def _read_json_or_respond(self) -> dict[str, Any] | None:
        try:
            return self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return None

    def _require_internal_auth(self) -> bool:
        status_code, err = self.state.verify_ingest_bearer(
            self.headers.get("Authorization") or ""
        )
        if status_code != 200:
            self.send_json(status_code, {"error": err})
            return False
        return True

    def _handle_get_cue_points(self, path: str) -> None:
        if self.require_admin_or_tg_webapp() is None:
            return
        tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
        if not SAFE_TRACKLIST_ID_RE.match(tid):
            self.send_json(400, {"error": "Invalid tracklist ID"})
            return
        cues = self.state.store.get_cue_points(tid)
        record = self.state.store.get_history_record(tid)
        if cues:
            self.send_json(
                200, {"cuePoints": cues, "title": record.title if record else ""}
            )
            return
        if record:
            self.send_json(
                200,
                {
                    "cuePoints": {
                        "tracklistId": record.tracklist_id,
                        "tracks": [t.to_dict() for t in (record.tracks or [])],
                        "cueStatus": record.cue_status
                        or compute_cue_status(record.tracks or []),
                        "source": "history",
                        "audioUrl": None,
                        "updatedAt": record.updated_at or record.published_at,
                        "updatedBy": None,
                    },
                    "title": record.title,
                },
            )
            return
        self.send_json(404, {"error": "Tracklist not found"})

    def _handle_stream_cue_audio(self, tid: str, qs: dict[str, list[str]]) -> None:
        token = (qs.get("token", [""])[0] or "").strip()
        if not verify_cue_audio_token(self.state, tid, token):
            self.send_json(403, {"error": "Invalid or expired audio token"})
            return
        audio_path = resolve_cached_audio_path(tid)
        if audio_path is None:
            self.send_json(404, {"error": "Cached audio not found"})
            return
        file_size = audio_path.stat().st_size
        ctype = "audio/mp4" if audio_path.suffix.lower() == ".m4a" else "audio/mpeg"
        start = 0
        end = file_size - 1
        status = 200
        range_hdr = (self.headers.get("Range") or "").strip()
        if range_hdr:
            m = _RANGE_HEADER_RE.match(range_hdr)
            if not m:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            raw_start, raw_end = m.group(1), m.group(2)
            if raw_start == "" and raw_end != "":
                length = int(raw_end)
                start = max(0, file_size - length)
            else:
                start = int(raw_start) if raw_start else 0
                end = int(raw_end) if raw_end else file_size - 1
            if start >= file_size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return
            end = min(end, file_size - 1)
            status = 206

        content_len = end - start + 1
        self.send_response(status)
        self.send_common_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=3600")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(content_len))
        self.end_headers()

        remaining = content_len
        with audio_path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def _handle_internal_get(self, path: str, qs: dict[str, list[str]]) -> None:
        if not self._require_internal_auth():
            return
        internal_get_routes: dict[str, Callable[[], tuple[int, dict[str, Any]]]] = {
            "/api/internal/status": lambda: handle_internal_status(self.state),
            "/api/internal/config": lambda: handle_internal_config(self.state),
            "/api/internal/enrich/next": lambda: handle_internal_enrich_next(
                self.state,
                limit=_parse_int_query(
                    qs, "limit", self.state.store.get_settings().enrich_max_per_run
                )
                or 1,
            ),
            "/api/internal/tracked/next": lambda: handle_internal_tracked_next(
                self.state,
                limit=_parse_int_query(qs, "limit", None),
            ),
        }
        handler = internal_get_routes.get(path)
        if handler is None:
            self.send_json(404, {"error": "Internal API endpoint not found"})
            return
        code, payload = handler()
        self.send_json(code, payload)

    def _handle_admin_get(self, path: str, qs: dict[str, list[str]]) -> None:
        ok, _ = self.require_admin()
        if not ok:
            return
        admin_get_routes: dict[str, Callable[[], tuple[int, dict[str, Any]]]] = {
            "/api/bootstrap": lambda: (200, self.state.build_bootstrap()),
            "/api/tracklists": lambda: handle_get_tracklists(self.state, qs),
            "/api/jobs": lambda: (
                200,
                {
                    "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)],
                    "queueStats": self.state.store.queue_stats(),
                },
            ),
            "/api/history": lambda: (
                200,
                {"history": [r.to_dict() for r in self.state.store.load_history()]},
            ),
            "/api/cue-editor/history": lambda: handle_list_cue_analysis_history(
                self.state
            ),
            "/api/telegram/status": lambda: (
                200,
                {
                    "config": self.state.get_telegram_status(
                        force=parse_bool(qs.get("force", ["0"])[0], False)
                    )
                },
            ),
        }
        cue_job_m = _CUE_JOB_RE.match(path)
        if cue_job_m:
            job_id = urllib.parse.unquote(cue_job_m.group(1)).strip()
            code, payload = handle_get_cue_analysis_job(self.state, job_id)
            self.send_json(code, payload)
            return
        cue_media_m = _CUE_MEDIA_RE.match(path)
        if cue_media_m:
            tid = urllib.parse.unquote(cue_media_m.group(1)).strip()
            code, payload = handle_get_cue_media(self.state, tid)
            self.send_json(code, payload)
            return
        handler = admin_get_routes.get(path)
        if handler is None:
            self.send_json(404, {"error": "API endpoint not found"})
            return
        code, payload = handler()
        self.send_json(code, payload)

    def do_OPTIONS(self) -> None:
        """Respond to CORS preflight requests."""
        self.send_response(204)
        self.send_common_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Route GET requests for health, auth, cue points, tracklists, jobs, history, and SPA assets."""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/metrics":
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_loopback_client(
                client_ip, self.headers.get("X-Forwarded-For") or ""
            ):
                self.send_json(
                    403, {"error": "Metrics endpoint is restricted to localhost"}
                )
                return
            payload = render_prometheus_metrics(self.state).encode("utf-8")
            self.send_response(200)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/api/health":
            qstats = self.state.store.queue_stats()
            self.send_json(
                200,
                {
                    "ok": True,
                    "db": True,
                    "mode": "vps",
                    "queuePending": qstats["pending"],
                    "queueActive": qstats["active"],
                    "queueFailed": qstats["failed"],
                    "workerRunning": self.state.worker_running,
                },
            )
            return
        if path == "/api/auth/status":
            self.send_json(
                200,
                {
                    "configured": self.state.is_auth_configured(),
                    "needsSetup": not self.state.is_auth_configured(),
                    "mode": self.state.auth_mode(),
                },
            )
            return
        if path == "/api/genres":
            self.send_json(200, {"genres": GENRE_OPTIONS})
            return
        cue_audio_m = _CUE_AUDIO_RE.match(path)
        if cue_audio_m:
            tid = urllib.parse.unquote(cue_audio_m.group(1)).strip()
            self._handle_stream_cue_audio(tid, qs)
            return
        if path.startswith("/api/cue-points/"):
            self._handle_get_cue_points(path)
            return
        if path.startswith("/api/internal/"):
            self._handle_internal_get(path, qs)
            return
        if path.startswith("/api/"):
            self._handle_admin_get(path, qs)
            return

        self.serve_static(path)

    def do_POST(self) -> None:
        """Route POST requests for Telegram webhook, auth, inspect, search, jobs, and polling."""
        path = urllib.parse.urlsplit(self.path).path

        if path == "/webhook/telegram":
            if not verify_telegram_webhook_secret(
                self.state, self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
            ):
                client_ip = self.client_address[0] if self.client_address else ""
                logger.warning(
                    "Rejected /webhook/telegram: invalid secret token ip=%s", client_ip
                )
                self.send_json(401, {"error": "Invalid webhook secret"})
                return
            update = self._read_json_or_respond()
            if update is None:
                return
            code, payload = dispatch_telegram_webhook(self.state, update)
            self.send_json(code, payload)
            return

        if path in ("/api/auth/setup", "/api/auth/login", "/api/auth/logout"):
            body = None if path == "/api/auth/logout" else self._read_json_or_respond()
            if path != "/api/auth/logout" and body is None:
                return
            code, payload = handle_auth_post(
                self.state, path, self.headers.get("Authorization") or "", body
            )
            self.send_json(code, payload)
            return

        if path == "/api/internal/alerts/grafana":
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_loopback_client(
                client_ip, self.headers.get("X-Forwarded-For") or ""
            ):
                logger.warning(
                    "Rejected /api/internal/alerts/grafana: non-loopback client ip=%s",
                    client_ip,
                )
                self.send_json(
                    403, {"error": "Alerts webhook is restricted to localhost"}
                )
                return
            body = self._read_json_or_respond()
            if body is None:
                return
            code, payload = handle_grafana_alert(self.state, body)
            self.send_json(code, payload)
            return

        if path.startswith("/api/internal/"):
            if not self._require_internal_auth():
                return
            body = self._read_json_or_respond()
            if body is None:
                return
            handler = _INTERNAL_POST_ROUTES.get(path)
            if handler is None:
                self.send_json(404, {"error": "Internal API endpoint not found"})
                return
            code, payload = handler(self.state, body)
            self.send_json(code, payload)
            return

        ok, _ = self.require_admin()
        if not ok:
            return
        body = self._read_json_or_respond()
        if body is None:
            return

        retry_m = _JOB_RETRY_RE.match(path)
        if retry_m:
            job_id = urllib.parse.unquote(retry_m.group(1))
            job = self.state.runner.retry_job(
                job_id,
                external_mode=(self.state.effective_enrich_mode() == "external"),
            )
            if not job:
                self.send_json(404, {"error": "Job not found"})
                return
            self.state.wake_event.set()
            self.send_json(
                200,
                {"job": job.to_dict(), "queueStats": self.state.store.queue_stats()},
            )
            return

        details_m = _JOB_DETAILS_RE.match(path)
        if details_m:
            job_id = urllib.parse.unquote(details_m.group(1))
            code, payload = handle_submit_job_details(self.state, job_id, body)
            self.send_json(code, payload)
            return

        if path == "/api/poll/now":
            code, payload = handle_poll_now(self.state)
            self.send_json(code, payload)
            return

        handler = _ADMIN_POST_ROUTES.get(path)
        if handler is None:
            self.send_json(404, {"error": "API endpoint not found"})
            return
        code, payload = handler(self.state, body)
        self.send_json(code, payload)

    def do_PUT(self) -> None:
        """Route PUT requests for cue-point updates and settings."""
        path = urllib.parse.urlsplit(self.path).path

        if path.startswith("/api/cue-points/"):
            actor = self.require_admin_or_tg_webapp()
            if actor is None:
                return
            tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
            if not SAFE_TRACKLIST_ID_RE.match(tid):
                self.send_json(400, {"error": "Invalid tracklist ID"})
                return
            body = self._read_json_or_respond()
            if body is None:
                return
            status, payload = handle_save_cue_points(self.state, tid, actor, body)
            self.send_json(status, payload)
            return

        ok, _ = self.require_admin()
        if not ok:
            return
        body = self._read_json_or_respond()
        if body is None:
            return

        if path == "/api/settings":
            status, payload = handle_save_settings(self.state, body)
            self.send_json(status, payload)
            return

        self.send_json(404, {"error": "API endpoint not found"})

    def do_DELETE(self) -> None:
        """Route DELETE requests for clearing or removing jobs and history."""
        path = urllib.parse.urlsplit(self.path).path
        ok, _ = self.require_admin()
        if not ok:
            return

        if path == "/api/jobs":
            self.state.store.clear_finished_jobs()
            self.send_json(
                200,
                {
                    "ok": True,
                    "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)],
                },
            )
            return
        if path.startswith("/api/jobs/"):
            job_id = urllib.parse.unquote(path[len("/api/jobs/") :]).strip()
            self.state.store.delete_job(job_id)
            self.send_json(
                200,
                {
                    "ok": True,
                    "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)],
                },
            )
            return
        if path == "/api/history":
            self.state.store.clear_history()
            self.send_json(200, {"ok": True, "history": []})
            return
        cue_hist_del_m = _CUE_HISTORY_DEL_RE.match(path)
        if cue_hist_del_m:
            tid = urllib.parse.unquote(cue_hist_del_m.group(1)).strip()
            code, payload = handle_delete_cue_analysis_entry(self.state, tid)
            self.send_json(code, payload)
            return

        self.send_json(404, {"error": "API endpoint not found"})
