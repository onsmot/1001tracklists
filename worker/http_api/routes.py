"""REST API, Telegram webhook, and SPA route dispatching for SetCast."""

from __future__ import annotations

import hmac
import re
import threading
import time
import urllib.parse
from typing import Any

from ..auth import hash_password
from ..job_runner import compute_cue_status
from ..media import validate_external_media_url
from ..models import GENRE_OPTIONS, TracklistSummary
from ..parsing import assert_safe_tracklist_url, matches_genre_filter
from ..search import search_audio_candidates
from ..telegram import telegram_request
from ..telegram_webhook import handle_telegram_update
from ..utils import utc_now_iso
from .internal_handlers import (
    _sanitize_details_payload,
    handle_internal_config,
    handle_internal_enrich_next,
    handle_internal_enrich_result,
    handle_internal_feed_ingest,
    handle_internal_status,
    handle_internal_tracked_next,
    handle_internal_tracked_result,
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
                self.send_json(code, payload)
                return
            if path == "/api/internal/config":
                code, payload = handle_internal_config(self.state)
                self.send_json(code, payload)
                return
            if path == "/api/internal/enrich/next":
                default_enrich = self.state.store.get_settings().enrich_max_per_run
                raw_lim = (qs.get("limit", [""])[0] or "").strip()
                try:
                    limit = int(raw_lim) if raw_lim else default_enrich
                except ValueError:
                    limit = default_enrich
                code, payload = handle_internal_enrich_next(self.state, limit=limit)
                self.send_json(code, payload)
                return
            if path == "/api/internal/tracked/next":
                raw_lim = (qs.get("limit", [""])[0] or "").strip()
                limit: int | None
                try:
                    limit = int(raw_lim) if raw_lim else None
                except ValueError:
                    limit = None
                code, payload = handle_internal_tracked_next(self.state, limit=limit)
                self.send_json(code, payload)
                return
            self.send_json(404, {"error": "Internal API endpoint not found"})
            return

        if path.startswith("/api/"):
            ok, _ = self.require_admin()
            if not ok:
                return
            if path == "/api/bootstrap":
                self.send_json(200, self.state.build_bootstrap())
                return
            if path == "/api/tracklists":
                self._handle_get_tracklists(qs)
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

    def _handle_get_tracklists(self, qs: dict[str, list[str]]) -> None:
        genre = (qs.get("genre", [""])[0] or "").strip()
        only_audio = (qs.get("onlyAudio", ["1"])[0] or "1").lower() in ("1", "true", "yes")
        refresh = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
        feed_cache = self.state.store.get_feed_cache()
        raw_items: list[TracklistSummary] = []
        if refresh or not feed_cache or not feed_cache.get("items"):
            try:
                raw_items = self.state.scraper.fetch_latest_tracklists(genre_slug=genre, include_ajax_enrichment=True)
                if not genre and raw_items:
                    feed_cache = self.state.store.save_feed_cache(raw_items[:60], source="vps")
            except Exception as exc:
                if not feed_cache:
                    self.send_json(502, {"error": f"Не удалось загрузить 1001Tracklists: {exc}"})
                    return
        if not raw_items and feed_cache and isinstance(feed_cache.get("items"), list):
            raw_items = [TracklistSummary.from_dict(it) for it in feed_cache["items"] if isinstance(it, dict)]

        published_ids = {r.tracklist_id for r in self.state.store.load_history()}
        filtered: list[dict[str, Any]] = []
        for it in raw_items:
            if genre and not matches_genre_filter(it, genre):
                continue
            if only_audio and not (it.has_downloadable_source or it.audio_status == "unknown"):
                continue
            d = it.to_dict()
            d["published"] = it.id in published_ids
            filtered.append(d)

        self.send_json(
            200,
            {
                "items": filtered,
                "updatedAt": feed_cache.get("updatedAt") if feed_cache else None,
                "source": feed_cache.get("source") if feed_cache else "vps",
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        """Route POST requests for Telegram webhook, auth, inspect, search, jobs, and polling."""
        path = urllib.parse.urlsplit(self.path).path

        if path == "/webhook/telegram":
            self._handle_telegram_webhook()
            return
        if path in ("/api/auth/setup", "/api/auth/login", "/api/auth/logout"):
            self._handle_auth_post(path)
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
            if path == "/api/internal/feed/ingest":
                code, payload = handle_internal_feed_ingest(self.state, body)
                self.send_json(code, payload)
                return
            if path == "/api/internal/enrich/result":
                code, payload = handle_internal_enrich_result(self.state, body)
                self.send_json(code, payload)
                return
            if path == "/api/internal/tracked/result":
                code, payload = handle_internal_tracked_result(self.state, body)
                self.send_json(code, payload)
                return
            self.send_json(404, {"error": "Internal API endpoint not found"})
            return

        ok, _ = self.require_admin()
        if not ok:
            return
        try:
            body = self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/inspect":
            self._handle_inspect(body)
            return
        if path == "/api/search-audio":
            self._handle_search_audio(body)
            return
        if path == "/api/jobs":
            self._handle_enqueue_job(body)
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
            self._handle_submit_job_details(job_id, body)
            return

        if path == "/api/poll/now":
            self._handle_poll_now()
            return
        if path == "/api/telegram/verify":
            self._handle_telegram_verify(body)
            return
        if path == "/api/telegram/setup-webhook":
            self._handle_telegram_setup_webhook(body)
            return
        if path == "/api/telegram/update-post":
            status, payload = handle_update_post(self.state, body)
            self.send_json(status, payload)
            return
        if path == "/api/telegram/delete-post":
            status, payload = handle_delete_post(self.state, body)
            self.send_json(status, payload)
            return

        self.send_json(404, {"error": "API endpoint not found"})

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

    def _handle_auth_post(self, path: str) -> None:
        if path == "/api/auth/logout":
            ok, tok = self.state.verify_bearer(self.headers.get("Authorization") or "")
            if ok and tok:
                self.state.sessions.revoke(tok)
            self.send_json(200, {"ok": True})
            return
        try:
            body = self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        if path == "/api/auth/setup":
            with self.state.setup_lock:
                if self.state.is_auth_configured():
                    self.send_json(409, {"error": "Пароль администратора уже задан."})
                    return
                pw = str(body.get("password") or "")
                if len(pw) < 8:
                    self.send_json(400, {"error": "Пароль должен содержать минимум 8 символов."})
                    return
                self.state.store.set_admin_password_hash(hash_password(pw))
            token, exp = self.state.sessions.create()
            self.send_json(200, {"token": token, "expiresAt": exp, "mode": "password"})
            return
        if not self.state.is_auth_configured():
            self.send_json(409, {"error": "Требуется первичная настройка пароля администратора."})
            return
        if not self.state.verify_admin_password(str(body.get("password") or "")):
            time.sleep(0.35)
            self.send_json(401, {"error": "Неверный пароль"})
            return
        token, exp = self.state.sessions.create()
        self.send_json(200, {"token": token, "expiresAt": exp, "mode": self.state.auth_mode()})

    def _handle_inspect(self, body: dict[str, Any]) -> None:
        raw_url = str(body.get("url") or "").strip()
        force_refresh = bool(body.get("forceRefresh", False))
        try:
            safe_url = assert_safe_tracklist_url(raw_url)
            tid_m = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I)
            tid = tid_m.group(1) if tid_m else ""
            cached = None if force_refresh or not tid else self.state.store.get_cached_tracklist_details(tid)
            if cached is not None:
                self.send_json(200, {"details": cached.to_dict(), "cached": True})
            else:
                details = self.state.scraper.fetch_tracklist_details(safe_url, force_refresh=force_refresh)
                self.state.store.save_tracklist_details(details)
                self.send_json(200, {"details": details.to_dict(), "cached": False})
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_search_audio(self, body: dict[str, Any]) -> None:
        title = str(body.get("title") or "").strip()
        performer = str(body.get("performer") or "").strip()
        if not title and not performer:
            self.send_json(400, {"error": "Укажите название или исполнителя для поиска."})
            return
        candidates = search_audio_candidates(
            title=title,
            performer=performer,
            date=str(body.get("date") or "").strip(),
            duration=str(body.get("duration") or "").strip(),
            proxy_url=self.state.scraper.proxy_url,
            min_score=25.0,
            max_results=10,
            include_ytdlp_search=bool(body.get("includeYtdlp", True)),
        )
        self.send_json(200, {"candidates": candidates})

    def _handle_enqueue_job(self, body: dict[str, Any]) -> None:
        try:
            custom_audio = str(body.get("customAudioUrl") or "").strip()
            if custom_audio:
                validate_external_media_url(custom_audio)
            raw_url = str(body.get("tracklistUrl") or "").strip()
            raw_tid = str(body.get("tracklistId") or "").strip()
            m_tid = re.search(r"/tracklist/([a-z0-9]+)/", raw_url, re.I)
            cid = raw_tid or (m_tid.group(1) if m_tid else "")
            has_cache = bool(cid and self.state.store.get_cached_tracklist_details(cid) is not None)
            init_status = "ready" if (custom_audio or has_cache) else "discovered"
            job = self.state.runner.enqueue_publish_job(
                tracklist_url=raw_url,
                tracklist_id=raw_tid,
                title=str(body.get("title") or "").strip(),
                performer=str(body.get("performer") or "").strip(),
                artwork_url=str(body.get("artworkUrl") or "").strip(),
                audio_format=str(body.get("format") or "").strip(),
                publish_mode=str(body.get("publishMode") or "").strip(),
                send_to_telegram=bool(body.get("sendToTelegram", True)),
                custom_audio_url=custom_audio,
                custom_artwork_url=str(body.get("customArtworkUrl") or "").strip(),
                initial_status=init_status,
            )
            self.state.wake_event.set()
            self.send_json(200, {"job": job.to_dict(), "queueStats": self.state.store.queue_stats()})
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_submit_job_details(self, job_id: str, body: dict[str, Any]) -> None:
        job = self.state.store.get_job(job_id)
        if not job:
            self.send_json(404, {"error": "Задача не найдена"})
            return
        raw_details = body.get("details")
        if not isinstance(raw_details, dict):
            self.send_json(400, {"error": "Поле details должно быть объектом."})
            return
        try:
            details = _sanitize_details_payload(raw_details, job.tracklist_id, job.tracklist_url)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        if details.id != job.tracklist_id:
            self.send_json(
                400,
                {
                    "error": (
                        f"HTML относится к другому треклисту: получен {details.id}, "
                        f"ожидался {job.tracklist_id}."
                    )
                },
            )
            return
        updated = self.state.runner.apply_enrich_result(job_id, details=details, source="manual")
        if not updated:
            self.send_json(404, {"error": "Задача не найдена"})
            return
        self.state.wake_event.set()
        self.send_json(
            200,
            {
                "job": updated.to_dict(),
                "queueStats": self.state.store.queue_stats(),
                "trackCount": len(details.tracks),
                "mediaSourceCount": len(details.media_sources),
            },
        )

    def _handle_poll_now(self) -> None:
        self.state.wake_event.set()
        eff_mode = self.state.effective_enrich_mode()

        def _run_poll_bg() -> None:
            try:
                res = self.state.runner.dispatch_collector_poll(
                    effective_mode=eff_mode,
                    fallback_max_per_run=self.state.max_per_run,
                )
                print(f"[api] manual poll finished: {res}")
                self.state.wake_event.set()
            except Exception as exc:
                print(f"[api] manual poll error: {exc}")

        threading.Thread(target=_run_poll_bg, daemon=True).start()
        self.send_json(
            200,
            {
                "ok": True,
                "started": True,
                "mode": eff_mode,
                "lastPollAt": utc_now_iso(),
                "lastPollResult": {"scanned": 0, "enqueued": 0},
            },
        )

    def _handle_telegram_verify(self, body: dict[str, Any]) -> None:
        channel_id = str(body.get("channelId") or "").strip()
        if not channel_id:
            self.send_json(400, {"error": "Укажите Telegram Channel ID или @username."})
            return
        token, _ = self.state.store.get_telegram_credentials()
        if not token:
            self.send_json(400, {"error": "TELEGRAM_BOT_TOKEN не задан в .env на сервере."})
            return
        try:
            me = telegram_request(token, "getMe", {}, timeout_s=15.0)
            chat = telegram_request(token, "getChat", {"chat_id": channel_id}, timeout_s=15.0)
            self.state.store.set_telegram_channel_id(channel_id)
            cfg = self.state.get_telegram_status(force=True)
            self.send_json(
                200,
                {
                    "config": cfg,
                    "verified": {"botUsername": me.get("username") or "", "channelTitle": chat.get("title") or channel_id},
                },
            )
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_telegram_setup_webhook(self, body: dict[str, Any]) -> None:
        token, _ = self.state.store.get_telegram_credentials()
        if not token:
            self.send_json(400, {"error": "TELEGRAM_BOT_TOKEN не задан в .env."})
            return
        base = (str(body.get("publicBaseUrl") or "").strip() or self.state.public_base_url).rstrip("/")
        if not base.startswith("https://"):
            self.send_json(400, {"error": "Для Telegram webhook нужен HTTPS URL (например https://ictrl.duckdns.org)."})
            return
        webhook_url = f"{base}/webhook/telegram"
        req_body: dict[str, Any] = {"url": webhook_url, "allowed_updates": ["message", "channel_post"]}
        if self.state.webhook_secret:
            req_body["secret_token"] = self.state.webhook_secret
        try:
            telegram_request(token, "setWebhook", req_body, timeout_s=20.0)
            cfg = self.state.get_telegram_status(force=True)
            self.send_json(200, {"ok": True, "webhookUrl": webhook_url, "config": cfg})
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def _handle_telegram_webhook(self) -> None:
        if self.state.webhook_secret:
            got = (self.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
            if not hmac.compare_digest(got, self.state.webhook_secret):
                self.send_json(401, {"error": "Invalid webhook secret"})
                return
        try:
            update = self.read_json_body()
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
            return
        handle_telegram_update(
            update,
            store=self.state.store,
            runner=self.state.runner,
            wake_event=self.state.wake_event,
            max_per_run=self.state.max_per_run,
            is_authorized_chat=self.state.is_authorized_tg_chat,
            effective_enrich_mode=self.state.effective_enrich_mode(),
        )
        self.send_json(200, {"ok": True})
