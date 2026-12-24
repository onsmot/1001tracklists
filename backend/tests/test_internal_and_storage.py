"""Unit tests covering remaining branches of internal_handlers, settings_repo, and schema."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.api import internal_handlers as ih
from backend.api.state import SetCastServerState
from backend.core import AppSettings, CookiesPayload, TrackedRelease
from backend.storage import LocalStore
from backend.storage.schema import cleanup_ghost_history, init_schema


class InternalHandlersFullTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(data_dir=self._tmp.name)
        self.scraper = MagicMock()
        self.scraper.proxy_url = ""
        self.scraper.rate_limit_remaining_seconds.return_value = 0
        self.state = SetCastServerState(
            store=self.store,
            scraper=self.scraper,
            runner=MagicMock(),
            dist_dir=Path(self._tmp.name),
            wake_event=threading.Event(),
            enrich_mode="hybrid",
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_sanitizers_edge_cases(self) -> None:
        self.assertIsNone(ih._sanitize_summary_item("bad"))
        self.assertIsNone(ih._sanitize_summary_item({}))
        self.assertIsNone(
            ih._sanitize_summary_item({"url": "https://www.1001tracklists.com/other/x"})
        )
        self.assertIsNone(
            ih._sanitize_summary_item(
                {
                    "url": "https://www.1001tracklists.com/tracklist/ab12/x.html",
                    "title": "",
                }
            )
        )
        it = ih._sanitize_summary_item(
            {
                "url": "https://www.1001tracklists.com/tracklist/ab12/x.html",
                "title": "T",
                "artworkUrl": "ftp://bad",
            }
        )
        self.assertEqual(it.artwork_url, "")

        with self.assertRaisesRegex(ValueError, "tracklist ID"):
            ih._sanitize_details_payload(
                {"id": "bad!id"},
                "",
                "https://www.1001tracklists.com/tracklist/ab12/x.html",
            )

        det = ih._sanitize_details_payload(
            {
                "id": "ab12",
                "title": "Mix",
                "artworkUrl": "javascript:alert(1)",
                "mediaSources": [
                    "skip",
                    {"url": ""},
                    {"url": "http://127.0.0.1/evil.mp3"},
                    {"url": "https://soundcloud.com/dj/mix", "platform": "soundcloud"},
                ],
                "partialReason": "x",
            },
            "ab12",
            "https://www.1001tracklists.com/tracklist/ab12/x.html",
        )
        self.assertEqual(det.artwork_url, "")
        self.assertEqual(len(det.media_sources), 1)
        self.assertEqual(det.partial_reason, "x")

    def test_feed_ingest_enrich_and_tracked_handlers(self) -> None:
        self.assertEqual(
            ih.handle_internal_feed_ingest(self.state, {"items": "bad"})[0], 400
        )
        self.state.runner.ingest_feed_items.return_value = {
            "scanned": 1,
            "enqueued": 1,
            "job_ids": ["j1"],
            "cursor_count": 1,
        }
        code, payload = ih.handle_internal_feed_ingest(
            self.state,
            {
                "items": [
                    {"url": "https://evil.com/x"},
                    {
                        "url": "https://www.1001tracklists.com/tracklist/ab12/x.html",
                        "title": "",
                    },
                    {
                        "url": "https://www.1001tracklists.com/tracklist/ab12/x.html",
                        "title": "DJ - Mix",
                    },
                ],
                "maxEnqueue": "bad",
            },
        )
        self.assertEqual((code, payload["skipped"], payload["enqueued"]), (200, 2, 1))

        # enrich_next & enrich_result validation/error branches
        code, _ = ih.handle_internal_enrich_next(self.state, limit="bad")  # type: ignore[arg-type]
        self.assertEqual(code, 200)
        self.assertEqual(
            ih.handle_internal_enrich_result(self.state, {"jobId": "bad!"})[0], 400
        )
        self.assertEqual(
            ih.handle_internal_enrich_result(self.state, {"jobId": "missing1"})[0], 404
        )

        from backend.core import PublishJob

        self.store.save_job(
            PublishJob(
                id="job_123",
                tracklist_id="ab12",
                tracklist_url="https://www.1001tracklists.com/tracklist/ab12/x.html",
                title="Mix",
                performer="DJ",
                artwork_url="",
                format="mp3",
                publish_mode="photo_then_audio",
                send_to_telegram=True,
                status="discovered",
                progress_text="",
                created_at="2026-12-20T00:00:00Z",
                updated_at="2026-12-20T00:00:00Z",
            )
        )
        self.assertEqual(
            ih.handle_internal_enrich_result(
                self.state, {"jobId": "job_123", "details": {"id": "bad!"}}
            )[0],
            400,
        )
        self.state.runner.apply_enrich_result.return_value = None
        code, res = ih.handle_internal_enrich_result(
            self.state,
            {"jobId": "job_123", "rateLimited": True, "cooldownSeconds": "bad"},
        )
        self.assertEqual((code, res["handedOffToLocal"]), (200, False))
        self.assertEqual(
            ih.handle_internal_enrich_result(
                self.state, {"jobId": "job_123", "error": "fail"}
            )[0],
            200,
        )

        # tracked_next disabled / limit <= 0
        s = self.store.get_settings()
        s.tracked_enabled = False
        self.store.save_settings(s)
        self.assertEqual(ih.handle_internal_tracked_next(self.state)[1]["releases"], [])
        s.tracked_enabled = True
        self.store.save_settings(s)
        self.assertEqual(
            ih.handle_internal_tracked_next(self.state, limit=0)[1]["releases"], []
        )

        # tracked_result branches
        self.assertEqual(
            ih.handle_internal_tracked_result(self.state, {"tracklistId": "!"})[0], 400
        )
        self.assertEqual(
            ih.handle_internal_tracked_result(self.state, {"tracklistId": "missing1"})[
                0
            ],
            404,
        )
        self.store.save_tracked_release(
            TrackedRelease(
                tracklist_id="tr1",
                url="https://www.1001tracklists.com/tracklist/tr1/x.html",
                title="Mix",
                performer="DJ",
                artwork_url="",
                has_audio=False,
                has_timecodes=False,
                updated_at="2026-12-20T00:00:00Z",
            )
        )
        code, res = ih.handle_internal_tracked_result(
            self.state,
            {
                "tracklistId": "tr1",
                "rateLimited": True,
                "setGlobalCooldown": True,
                "cooldownSeconds": "bad",
            },
        )
        self.assertEqual((code, res["status"]), (200, "rate_limited"))
        self.assertEqual(
            ih.handle_internal_tracked_result(
                self.state, {"tracklistId": "tr1", "details": "bad"}
            )[0],
            400,
        )
        self.assertEqual(
            ih.handle_internal_tracked_result(
                self.state, {"tracklistId": "tr1", "details": {"id": "!"}}
            )[0],
            400,
        )
        self.state.runner.process_tracked_release.return_value = "updated"
        code, res = ih.handle_internal_tracked_result(
            self.state,
            {
                "tracklistId": "tr1",
                "details": {"id": "tr1", "title": "Mix"},
                "sync": True,
            },
        )
        self.assertEqual((code, res["status"]), (200, "updated"))

        with patch.object(ih.threading, "Thread") as mock_thread:
            code, res = ih.handle_internal_tracked_result(
                self.state,
                {
                    "tracklistId": "tr1",
                    "details": {"id": "tr1", "title": "Mix"},
                    "sync": False,
                },
            )
            self.assertEqual((code, res["status"]), (200, "scheduled"))
            bg_target = mock_thread.call_args.kwargs["target"]
            bg_target()
            self.state.runner.process_tracked_release.side_effect = RuntimeError(
                "bg fail"
            )
            bg_target()


class SettingsRepoAndSchemaTests(unittest.TestCase):
    def test_settings_repo_cookies_cooldown_and_mtproto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                # Corrupt JSON falls back to defaults
                store.settings_repo.set_setting_raw("app_settings", "{bad")
                store.settings_repo.set_setting_raw("autopoll_state", "{bad")
                self.assertIsInstance(store.get_settings(), AppSettings)
                self.assertEqual(store.get_auto_poll_state().last_poll_at, None)

                # Cooldown source filter
                store.set_enrich_cooldown(120, reason="rl", source="gha")
                self.assertEqual(
                    store.get_enrich_cooldown_remaining_seconds(source="local"), 0
                )
                store.settings_repo.set_setting_json(
                    "enrich_cooldown_state", {"until": "bad", "source": "gha"}
                )
                self.assertEqual(
                    store.get_enrich_cooldown_remaining_seconds(source="gha"), 0
                )

                # Feed cursor empty & cap > 40
                store.save_feed_cursor(["", " "])
                store.save_feed_cursor([f"id{i}" for i in range(50)])
                self.assertEqual(len(store.get_feed_cursor()), 40)

                # Cookies env parsing + corrupt stored + delete + sync error
                with patch.dict(
                    os.environ,
                    {"YOUTUBE_COOKIES": ".youtube.com\tTRUE\t/\tTRUE\t0\ta\tb\n"},
                    clear=False,
                ):
                    ck = store.get_youtube_cookies()
                    self.assertIsNotNone(ck)
                    self.assertEqual(ck.line_count, 1)
                store.settings_repo.set_setting_json("youtube_cookies", "bad")
                with patch.dict(os.environ, {"YOUTUBE_COOKIES": ""}, clear=False):
                    self.assertIsNone(store.get_youtube_cookies())

                payload = CookiesPayload(
                    content="# Netscape\n.youtube.com\tTRUE\n", line_count=1
                )
                store.save_youtube_cookies(payload)
                self.assertTrue(Path(store.get_youtube_cookies_path()).exists())
                store.save_youtube_cookies(None)
                self.assertIsNone(
                    store.settings_repo.sync_cookie_file(None, Path(tmp) / "x.txt")
                )
                with patch.object(Path, "write_text", side_effect=OSError("ro")):
                    self.assertIsNone(
                        store.settings_repo.sync_cookie_file(
                            payload, Path(tmp) / "ro.txt"
                        )
                    )

                # Telegram override & MTProto
                store.set_telegram_channel_id("@override")
                with patch.dict(
                    os.environ,
                    {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHANNEL_ID": "@env"},
                    clear=False,
                ):
                    self.assertEqual(
                        store.get_telegram_credentials(), ("t", "@override")
                    )

                store.update_mtproto_session("")
                with patch.dict(
                    os.environ,
                    {"TELEGRAM_API_ID": "bad", "TELEGRAM_API_HASH": ""},
                    clear=False,
                ):
                    store.update_mtproto_session("sess")
                    self.assertIsNone(store.get_mtproto_credentials())
                store.settings_repo.set_setting_json(
                    "mtproto_config",
                    {"apiId": 123, "apiHash": "h", "sessionString": "s1"},
                )
                store.update_mtproto_session("s2")
                self.assertEqual(
                    store.get_mtproto_credentials()["session_string"], "s2"
                )
            finally:
                store.close()

    def test_schema_migration_and_ghost_history_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                # Recreate legacy jobs table missing migration columns
                with store.ctx.lock:
                    store.ctx.conn.execute("DROP TABLE jobs")
                    store.ctx.conn.execute(
                        "CREATE TABLE jobs (id TEXT PRIMARY KEY, tracklist_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                    )
                    store.ctx.conn.commit()
                init_schema(store.ctx)
                cols = {
                    r["name"]
                    for r in store.ctx.conn.execute(
                        "PRAGMA table_info(jobs)"
                    ).fetchall()
                }
                self.assertIn("queue_order", cols)
                self.assertIn("lease_until", cols)

                # Ghost record (no tg msg ids), corrupt JSON, and valid record backfilled to seen_tracklists
                with store.ctx.lock:
                    store.ctx.conn.execute(
                        "INSERT INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
                        ("bad_json", "{oops", "2026-12-20T00:00:00Z"),
                    )
                    store.ctx.conn.execute(
                        "INSERT INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
                        ("ghost1", '{"title":"Ghost"}', "2026-12-20T00:00:00Z"),
                    )
                    store.ctx.conn.execute(
                        "INSERT INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
                        (
                            "ok1",
                            '{"title":"OK","tracklistUrl":"u","telegramMessageId":10}',
                            "2026-12-20T00:00:00Z",
                        ),
                    )
                    store.ctx.conn.commit()
                cleanup_ghost_history(store.ctx)
                self.assertIsNone(store.get_history_record("ghost1"))
                self.assertTrue(store.is_tracklist_seen_or_handled("ok1"))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
