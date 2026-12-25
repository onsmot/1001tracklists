"""Unit tests for API admin, job, and post handlers."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from backend.api import admin_handlers, job_handlers, post_handlers
from backend.core import (
    PublishedRecord,
    SessionManager,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
    TracklistSummary,
    verify_password,
)
from backend.modules.pipeline import JobRunner
from backend.storage import LocalStore


def _make_state(tmp_dir: str) -> MagicMock:
    store = LocalStore(data_dir=tmp_dir)
    state = MagicMock()
    state.store = store
    state.sessions = SessionManager()
    state.setup_lock = threading.Lock()
    state.wake_event = threading.Event()
    state.webhook_secret = "wh-secret"
    state.public_base_url = "https://setcast.example.com"
    state.env_proxy_url = ""
    state.max_per_run = 3
    state.scraper = MagicMock()
    state.scraper.proxy_url = ""
    state.scraper.role_scope.return_value.__enter__ = MagicMock(return_value=None)
    state.scraper.role_scope.return_value.__exit__ = MagicMock(return_value=False)
    state.runner = JobRunner(store=store, scraper=state.scraper)
    state.is_auth_configured.side_effect = lambda: bool(store.get_admin_password_hash())
    state.verify_admin_password.side_effect = lambda pw: verify_password(
        pw, store.get_admin_password_hash()
    )
    state.auth_mode.return_value = "password"
    state.effective_enrich_mode.return_value = "local"
    state.verify_bearer.side_effect = lambda hdr: (
        (True, hdr[7:])
        if hdr.startswith("Bearer ") and state.sessions.is_valid(hdr[7:])
        else (False, "")
    )
    state.get_telegram_status.return_value = {"configured": True}
    state.build_pipeline_runtime.return_value = {"enrichMode": "local"}
    return state


def _sample_record(tid: str = "tl1") -> PublishedRecord:
    return PublishedRecord(
        id="rec1",
        tracklist_id=tid,
        tracklist_url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title="DJ - Test Set",
        performer="DJ",
        genres="House",
        artwork_url="",
        format="mp3",
        bitrate_kbps=192,
        file_size_bytes=2048,
        duration_seconds=3600,
        track_count=1,
        source_platform="soundcloud",
        published_at="2026-01-01T00:00:00Z",
        tracks=[
            TrackItem(
                position="01", cue_seconds=0, cue_formatted="00:00", title="Intro"
            )
        ],
        telegram_channel_id="-100123",
        telegram_photo_message_id=10,
        telegram_audio_message_id=11,
        telegram_message_id=11,
        telegram_tracklist_target=TelegramTracklistTarget(
            chat_id="-100999",
            placement="messages",
            message_ids=[20, 21],
            reply_to_message_id=5,
        ),
    )


def _sample_details(tid: str = "tl1") -> TracklistDetails:
    return TracklistDetails(
        id=tid,
        url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title="DJ - Test Set",
        performer="DJ",
        set_title="Test Set",
        date="2026-01-01",
        duration="01:00:00",
        genres="House",
        artwork_url="",
        tracks=[
            TrackItem(
                position="01", cue_seconds=0, cue_formatted="00:00", title="Intro"
            )
        ],
        media_sources=[],
    )


class AdminHandlersTests(unittest.TestCase):
    def test_auth_setup_login_logout_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = _make_state(tmp)
            try:
                code, _ = admin_handlers.handle_auth_post(
                    state, "/api/auth/login", "", {"password": "x"}
                )
                self.assertEqual(code, 409)

                code, _ = admin_handlers.handle_auth_post(
                    state, "/api/auth/setup", "", {"password": "short"}
                )
                self.assertEqual(code, 400)

                code, body = admin_handlers.handle_auth_post(
                    state, "/api/auth/setup", "", {"password": "strongpassword"}
                )
                self.assertEqual(code, 200)
                tok = body["token"]

                code, _ = admin_handlers.handle_auth_post(
                    state, "/api/auth/setup", "", {"password": "anotherpassword"}
                )
                self.assertEqual(code, 409)

                with patch("time.sleep"):
                    code, _ = admin_handlers.handle_auth_post(
                        state, "/api/auth/login", "", {"password": "wrong"}
                    )
                self.assertEqual(code, 401)

                code, body2 = admin_handlers.handle_auth_post(
                    state, "/api/auth/login", "", {"password": "strongpassword"}
                )
                self.assertEqual(code, 200)
                self.assertTrue(state.sessions.is_valid(body2["token"]))

                code, _ = admin_handlers.handle_auth_post(
                    state, "/api/auth/logout", f"Bearer {tok}", {}
                )
                self.assertEqual(code, 200)
                self.assertFalse(state.sessions.is_valid(tok))
            finally:
                state.store.close()

    def test_telegram_verify_webhook_and_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = _make_state(tmp)
            try:
                self.assertTrue(
                    admin_handlers.verify_telegram_webhook_secret(state, "wh-secret")
                )
                self.assertFalse(
                    admin_handlers.verify_telegram_webhook_secret(state, "wrong")
                )
                state.webhook_secret = ""
                self.assertFalse(
                    admin_handlers.verify_telegram_webhook_secret(state, "")
                )
                state.webhook_secret = "wh-secret"

                code, _ = admin_handlers.handle_telegram_verify(state, {})
                self.assertEqual(code, 400)
                code, _ = admin_handlers.handle_telegram_verify(
                    state, {"channelId": "@chan"}
                )
                self.assertEqual(code, 400)
                code, _ = admin_handlers.handle_telegram_setup_webhook(state, {})
                self.assertEqual(code, 400)

                with patch.object(
                    state.store,
                    "get_telegram_credentials",
                    return_value=("tok", "@chan"),
                ):
                    code, _ = admin_handlers.handle_telegram_setup_webhook(
                        state, {"publicBaseUrl": "http://insecure"}
                    )
                    self.assertEqual(code, 400)

                    with patch.object(
                        admin_handlers,
                        "telegram_request",
                        side_effect=[
                            {"username": "setcast_bot"},
                            {"title": "My Channel"},
                        ],
                    ):
                        code, body = admin_handlers.handle_telegram_verify(
                            state, {"channelId": "@mychan"}
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(body["verified"]["botUsername"], "setcast_bot")

                    with patch.object(
                        admin_handlers, "telegram_request", return_value=True
                    ):
                        code, body = admin_handlers.handle_telegram_setup_webhook(
                            state, {}
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(
                            body["webhookUrl"],
                            "https://setcast.example.com/webhook/telegram",
                        )

                    with patch.object(
                        admin_handlers,
                        "telegram_request",
                        side_effect=RuntimeError("tg err"),
                    ):
                        self.assertEqual(
                            admin_handlers.handle_telegram_verify(
                                state, {"channelId": "@c"}
                            )[0],
                            400,
                        )
                        self.assertEqual(
                            admin_handlers.handle_telegram_setup_webhook(state, {})[0],
                            400,
                        )

                with patch.object(admin_handlers, "handle_telegram_update") as mock_upd:
                    code, body = admin_handlers.dispatch_telegram_webhook(
                        state, {"update_id": 1}
                    )
                    self.assertEqual((code, body), (200, {"ok": True}))
                    mock_upd.assert_called_once()
            finally:
                state.store.close()


class JobHandlersTests(unittest.TestCase):
    def test_tracklists_inspect_search_enqueue_submit_and_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = _make_state(tmp)
            try:
                summary = TracklistSummary(
                    id="tl1",
                    url="https://www.1001tracklists.com/tracklist/tl1/set.html",
                    title="DJ - House Set",
                    date="2026-01-01",
                    genres="House",
                    audio_status="available",
                    has_downloadable_source=True,
                )
                state.scraper.fetch_latest_tracklists.side_effect = RuntimeError(
                    "blocked"
                )
                code, _ = job_handlers.handle_get_tracklists(state, {"refresh": ["1"]})
                self.assertEqual(code, 502)

                state.scraper.fetch_latest_tracklists.side_effect = None
                state.scraper.fetch_latest_tracklists.return_value = [summary]
                code, body = job_handlers.handle_get_tracklists(
                    state, {"refresh": ["1"], "genre": [""]}
                )
                self.assertEqual(code, 200)
                self.assertEqual(len(body["items"]), 1)

                # Cache-backed filter
                code, body2 = job_handlers.handle_get_tracklists(
                    state, {"genre": ["techno"]}
                )
                self.assertEqual(code, 200)
                self.assertEqual(body2["items"], [])

                # Inspect fresh then cached + invalid
                details = _sample_details("tl1")
                state.scraper.fetch_tracklist_details.return_value = details
                code, body = job_handlers.handle_inspect(state, {"url": details.url})
                self.assertEqual(code, 200)
                self.assertFalse(body["cached"])

                code, body = job_handlers.handle_inspect(state, {"url": details.url})
                self.assertEqual(code, 200)
                self.assertTrue(body["cached"])

                code, _ = job_handlers.handle_inspect(
                    state, {"url": "https://evil.example.com/"}
                )
                self.assertEqual(code, 400)

                # Audio search validation and execution
                code, _ = job_handlers.handle_search_audio(state, {})
                self.assertEqual(code, 400)
                with patch.object(
                    job_handlers,
                    "search_audio_candidates",
                    return_value=[{"url": "https://x"}],
                ) as mock_s:
                    code, body = job_handlers.handle_search_audio(
                        state, {"title": "House Set"}
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(len(body["candidates"]), 1)
                    mock_s.assert_called_once()

                # Enqueue job with cache -> ready; invalid custom URL -> 400
                code, _ = job_handlers.handle_enqueue_job(
                    state, {"customAudioUrl": "http://127.0.0.1/bad.mp3"}
                )
                self.assertEqual(code, 400)

                code, enq = job_handlers.handle_enqueue_job(
                    state, {"tracklistUrl": details.url, "tracklistId": "tl1"}
                )
                self.assertEqual(code, 200)
                job_id = enq["job"]["id"]
                self.assertEqual(enq["job"]["status"], "ready")

                # Submit job details validation & success
                self.assertEqual(
                    job_handlers.handle_submit_job_details(state, "missing", {})[0], 404
                )
                self.assertEqual(
                    job_handlers.handle_submit_job_details(
                        state, job_id, {"details": "bad"}
                    )[0],
                    400,
                )
                wrong_details = _sample_details("other1")
                self.assertEqual(
                    job_handlers.handle_submit_job_details(
                        state, job_id, {"details": wrong_details.to_dict()}
                    )[0],
                    400,
                )
                code, sub = job_handlers.handle_submit_job_details(
                    state, job_id, {"details": details.to_dict()}
                )
                self.assertEqual(code, 200)
                self.assertEqual(sub["trackCount"], 1)

                # Manual poll background thread
                with patch.object(
                    state.runner,
                    "dispatch_collector_poll",
                    return_value={"scanned": 0, "enqueued": 0},
                ):
                    code, poll_body = job_handlers.handle_poll_now(state)
                    self.assertEqual(code, 200)
                    self.assertTrue(poll_body["started"])
                    time.sleep(0.05)
            finally:
                state.store.close()


class PostHandlersTests(unittest.TestCase):
    def test_update_delete_cue_points_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = _make_state(tmp)
            try:
                self.assertEqual(
                    post_handlers.handle_update_post(state, {"tracklistId": "nope"})[0],
                    404,
                )
                rec = _sample_record("tl1")
                state.store.save_history_record(rec)

                with patch.object(
                    state.store, "get_telegram_credentials", return_value=("", "")
                ):
                    self.assertEqual(
                        post_handlers.handle_update_post(state, {"tracklistId": "tl1"})[
                            0
                        ],
                        400,
                    )

                with (
                    patch.object(
                        state.store,
                        "get_telegram_credentials",
                        return_value=("bot-tok", "-100123"),
                    ),
                    patch.object(
                        post_handlers,
                        "build_telegram_post_texts",
                        wraps=post_handlers.build_telegram_post_texts,
                    ) as mock_build,
                    patch.object(
                        post_handlers,
                        "update_published_telegram_post",
                        return_value={
                            "channelId": "-100123",
                            "photoMessageId": 10,
                            "audioMessageId": 11,
                            "deletedCommentCount": 2,
                            "tracklistTarget": TelegramTracklistTarget(
                                chat_id="-100123",
                                placement="audio_caption",
                                message_ids=[11],
                            ),
                        },
                    ) as mock_upd,
                ):
                    code, upd = post_handlers.handle_update_post(
                        state,
                        {
                            "tracklistId": "tl1",
                            "targetPlacement": "audio_caption",
                            "deleteOldComments": True,
                            "tracks": [
                                {
                                    "position": "01",
                                    "cueSeconds": 0,
                                    "cueFormatted": "00:00",
                                    "title": "Updated",
                                }
                            ],
                        },
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(upd["deletedCommentCount"], 2)
                    self.assertEqual(mock_build.call_args.kwargs["title"], rec.title)
                    self.assertTrue(mock_upd.call_args.kwargs["delete_old_comments"])

                # Cue points validation & save with telegram update warning
                code, _ = post_handlers.handle_save_cue_points(
                    state,
                    "tl1",
                    {"authType": "admin", "updatedBy": "ui"},
                    {"audioUrl": "http://127.0.0.1/ssrf.mp3"},
                )
                self.assertEqual(code, 400)

                with (
                    patch.object(
                        state.store,
                        "get_telegram_credentials",
                        return_value=("bot-tok", "-100123"),
                    ),
                    patch.object(
                        post_handlers,
                        "update_published_telegram_post",
                        side_effect=RuntimeError("tg fail"),
                    ),
                ):
                    code, cp = post_handlers.handle_save_cue_points(
                        state,
                        "tl1",
                        {"authType": "admin", "updatedBy": "ui"},
                        {
                            "tracks": [
                                {
                                    "position": "01",
                                    "cueSeconds": 30,
                                    "cueFormatted": "00:30",
                                    "title": "Drop",
                                }
                            ],
                            "updateTelegram": True,
                        },
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(cp["telegramWarning"], "tg fail")

                # Settings save (app_settings, cookies, unknown key)
                code, s_body = post_handlers.handle_save_settings(
                    state,
                    {"key": "app_settings", "value": {"enrichMode": "hybrid"}},
                )
                self.assertEqual(code, 200)
                self.assertEqual(s_body["settings"]["enrichMode"], "hybrid")

                yt_line = ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tSID\tabc"
                mc_line = ".mixcloud.com\tTRUE\t/\tTRUE\t9999999999\tsess\txyz"
                self.assertEqual(
                    post_handlers.handle_save_settings(
                        state, {"key": "youtube_cookies", "value": yt_line}
                    )[0],
                    200,
                )
                self.assertEqual(
                    post_handlers.handle_save_settings(
                        state, {"key": "mixcloud_cookies", "value": mc_line}
                    )[0],
                    200,
                )
                self.assertEqual(
                    post_handlers.handle_save_settings(state, {"key": "unknown"})[0],
                    400,
                )

                # Delete post from Telegram + SQLite
                state.store.save_history_record(_sample_record("tl_del"))
                with (
                    patch.object(
                        state.store,
                        "get_telegram_credentials",
                        return_value=("bot-tok", "-100123"),
                    ),
                    patch.object(
                        post_handlers, "delete_telegram_messages", side_effect=[2, 2]
                    ),
                ):
                    code, del_res = post_handlers.handle_delete_post(
                        state,
                        {"tracklistId": "tl_del", "deleteFromTelegram": True},
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(del_res["deletedTelegramCount"], 4)
                    self.assertIsNone(state.store.get_history_record("tl_del"))
            finally:
                state.store.close()


if __name__ == "__main__":
    unittest.main()
