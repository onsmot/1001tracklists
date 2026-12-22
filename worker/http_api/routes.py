"""REST API, Telegram webhook, and SPA route dispatching for SetCast."""

from __future__ import annotations

import re
import urllib.parse

from ..job_runner import compute_cue_status
from ..models import GENRE_OPTIONS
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
from .post_handlers import (
    handle_delete_post,
    handle_save_cue_points,
    handle_save_settings,
    handle_update_post,
)
from .responses import SAFE_TRACKLIST_ID_RE, BaseApiHandler


class SetCastHandler(BaseApiHandler):
    """Concrete HTTP handler mapping SetCast REST endpoints and Telegram webhook."""

    def do_OPTIONS(self) -> None:  # noqa: N802
        """Respond to CORS preflight requests."""
        self.send_response(204)
        self.send_common_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        """Route GET requests for health, auth, cue points, tracklists, jobs, history, and SPA assets."""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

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

        if path.startswith("/api/cue-points/"):
            if self.require_admin_or_tg_webapp() is None:
                return
            tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
            if not SAFE_TRACKLIST_ID_RE.match(tid):
                self.send_json(400, {"error": "Некорректный ID треклиста"})
                return
            cues = self.state.store.get_cue_points(tid)
            record = self.state.store.get_history_record(tid)
            if cues:
                self.send_json(200, {"cuePoints": cues, "title": record.title if record else ""})
                return
            if record:
                self.send_json(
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
            self.send_json(404, {"error": "Треклист не найден"})
            return

        if path.startswith("/api/internal/"):
            status_code, err = self.state.verify_ingest_bearer(self.headers.get("Authorization") or "")
            if status_code != 200:
                self.send_json(status_code, {"error": err})
                return
            if path == "/api/internal/status":
                code, payload = handle_internal_status(self.state)
            elif path == "/api/internal/config":
                code, payload = handle_internal_config(self.state)
            elif path == "/api/internal/enrich/next":
                default_enrich = self.state.store.get_settings().enrich_max_per_run
                raw_lim = (qs.get("limit", [""])[0] or "").strip()
                try:
                    limit = int(raw_lim) if raw_lim else default_enrich
                except ValueError:
                    limit = default_enrich
                code, payload = handle_internal_enrich_next(self.state, limit=limit)
            elif path == "/api/internal/tracked/next":
                raw_lim = (qs.get("limit", [""])[0] or "").strip()
                try:
                    limit_opt: int | None = int(raw_lim) if raw_lim else None
                except ValueError:
                    limit_opt = None
                code, payload = handle_internal_tracked_next(self.state, limit=limit_opt)
            else:
                self.send_json(404, {"error": "Internal API endpoint not found"})
                return
            self.send_json(code, payload)
            return

        if path.startswith("/api/"):
            ok, _ = self.require_admin()
            if not ok:
                return
            if path == "/api/bootstrap":
                self.send_json(200, self.state.build_bootstrap())
                return
            if path == "/api/tracklists":
                code, payload = handle_get_tracklists(self.state, qs)
                self.send_json(code, payload)
                return
            if path == "/api/jobs":
                self.send_json(
                    200,
                    {
                        "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)],
                        "queueStats": self.state.store.queue_stats(),
                    },
                )
                return
            if path == "/api/history":
                self.send_json(200, {"history": [r.to_dict() for r in self.state.store.load_history()]})
                return
            if path == "/api/telegram/status":
                force = (qs.get("force", ["0"])[0] or "0").lower() in ("1", "true")
                self.send_json(200, {"config": self.state.get_telegram_status(force=force)})
                return
            self.send_json(404, {"error": "API endpoint not found"})
            return

        self.serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        """Route POST requests for Telegram webhook, auth, inspect, search, jobs, and polling."""
        path = urllib.parse.urlsplit(self.path).path

        if path == "/webhook/telegram":
            if not verify_telegram_webhook_secret(
                self.state, self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
            ):
                self.send_json(401, {"error": "Invalid webhook secret"})
                return
            try:
                update = self.read_json_body()
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return
            code, payload = dispatch_telegram_webhook(self.state, update)
            self.send_json(code, payload)
            return

        if path in ("/api/auth/setup", "/api/auth/login", "/api/auth/logout"):
            body = None
            if path != "/api/auth/logout":
                try:
                    body = self.read_json_body()
                except ValueError as exc:
                    self.send_json(400, {"error": str(exc)})
                    return
            code, payload = handle_auth_post(
                self.state, path, self.headers.get("Authorization") or "", body
            )
            self.send_json(code, payload)
            return

        if path.startswith("/api/internal/"):
            status_code, err = self.state.verify_ingest_bearer(self.headers.get("Authorization") or "")
            if status_code != 200:
                self.send_json(status_code, {"error": err})
                return
            try:
                body = self.read_json_body()
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return
            internal_routes = {
                "/api/internal/feed/ingest": handle_internal_feed_ingest,
                "/api/internal/enrich/result": handle_internal_enrich_result,
                "/api/internal/tracked/result": handle_internal_tracked_result,
            }
            handler = internal_routes.get(path)
            if handler is None:
                self.send_json(404, {"error": "Internal API endpoint not found"})
                return
            code, payload = handler(self.state, body)
            self.send_json(code, payload)
            return

        ok, _ = self.require_admin()
        if not ok:
            return
        try:
            body = self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        retry_m = re.match(r"^/api/jobs/([^/]+)/retry$", path)
        if retry_m:
            job_id = urllib.parse.unquote(retry_m.group(1))
            job = self.state.runner.retry_job(job_id)
            if not job:
                self.send_json(404, {"error": "Задача не найдена"})
                return
            self.state.wake_event.set()
            self.send_json(200, {"job": job.to_dict(), "queueStats": self.state.store.queue_stats()})
            return

        details_m = re.match(r"^/api/jobs/([^/]+)/details$", path)
        if details_m:
            job_id = urllib.parse.unquote(details_m.group(1))
            code, payload = handle_submit_job_details(self.state, job_id, body)
            self.send_json(code, payload)
            return

        if path == "/api/poll/now":
            code, payload = handle_poll_now(self.state)
            self.send_json(code, payload)
            return

        post_routes = {
            "/api/inspect": handle_inspect,
            "/api/search-audio": handle_search_audio,
            "/api/jobs": handle_enqueue_job,
            "/api/telegram/verify": handle_telegram_verify,
            "/api/telegram/setup-webhook": handle_telegram_setup_webhook,
            "/api/telegram/update-post": handle_update_post,
            "/api/telegram/delete-post": handle_delete_post,
        }
        handler = post_routes.get(path)
        if handler is None:
            self.send_json(404, {"error": "API endpoint not found"})
            return
        code, payload = handler(self.state, body)
        self.send_json(code, payload)

    def do_PUT(self) -> None:  # noqa: N802
        """Route PUT requests for cue-point updates and settings."""
        path = urllib.parse.urlsplit(self.path).path

        if path.startswith("/api/cue-points/"):
            actor = self.require_admin_or_tg_webapp()
            if actor is None:
                return
            tid = urllib.parse.unquote(path[len("/api/cue-points/") :]).strip()
            if not SAFE_TRACKLIST_ID_RE.match(tid):
                self.send_json(400, {"error": "Некорректный ID треклиста"})
                return
            try:
                body = self.read_json_body()
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return
            status, payload = handle_save_cue_points(self.state, tid, actor, body)
            self.send_json(status, payload)
            return

        ok, _ = self.require_admin()
        if not ok:
            return
        try:
            body = self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/settings":
            status, payload = handle_save_settings(self.state, body)
            self.send_json(status, payload)
            return

        self.send_json(404, {"error": "API endpoint not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        """Route DELETE requests for clearing or removing jobs and history."""
        path = urllib.parse.urlsplit(self.path).path
        ok, _ = self.require_admin()
        if not ok:
            return

        if path == "/api/jobs":
            self.state.store.clear_finished_jobs()
            self.send_json(200, {"ok": True, "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)]})
            return
        if path.startswith("/api/jobs/"):
            job_id = urllib.parse.unquote(path[len("/api/jobs/") :]).strip()
            self.state.store.delete_job(job_id)
            self.send_json(200, {"ok": True, "jobs": [j.to_dict() for j in self.state.store.load_jobs(120)]})
            return
        if path == "/api/history":
            self.state.store.clear_history()
            self.send_json(200, {"ok": True, "history": []})
            return

        self.send_json(404, {"error": "API endpoint not found"})
