"""Final targeted unit tests covering remaining edge branches in main, responses, engine, metrics, tracked, history_repo, post_manager, post_handlers, and webhook."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend import main as main_mod
from backend.api import post_handlers
from backend.api.responses import BaseApiHandler
from backend.api.state import SetCastServerState
from backend.core import (
    AppSettings,
    AutoPollState,
    MediaSource,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
)
from backend.modules.audio.download.downloader import PreparedAudioResult
from backend.modules.audio.search import engine as search_engine
from backend.modules.catalog import RateLimitError
from backend.modules.delivery import post_manager, webhook
from backend.modules.pipeline import JobRunner
from backend.observability import metrics
from backend.storage import LocalStore


def _make_record(
    tid: str = "t1",
    *,
    publish_mode: str = "photo_then_audio",
    placement: str | None = "messages",
    msg_ids: list[int] | None = None,
    file_size_bytes: int = 1024,
    audio_msg_id: int | None = 11,
) -> PublishedRecord:
    tgt = (
        TelegramTracklistTarget(
            chat_id="-100999",
            placement=placement,
            message_ids=msg_ids if msg_ids is not None else [20],
            reply_to_message_id=5,
        )
        if placement is not None
        else None
    )
    return PublishedRecord(
        id=f"r_{tid}",
        tracklist_id=tid,
        tracklist_url=f"https://www.1001tracklists.com/tracklist/{tid}/set.html",
        title="DJ - Set",
        performer="DJ",
        genres="House",
        artwork_url="",
        format="mp3",
        bitrate_kbps=192,
        file_size_bytes=file_size_bytes,
        duration_seconds=3600,
        track_count=1,
        source_platform="soundcloud",
        published_at="2026-01-01T00:00:00Z",
        publish_mode=publish_mode,
        telegram_channel_id="-100123",
        telegram_photo_message_id=10,
        telegram_audio_message_id=audio_msg_id,
        telegram_message_id=audio_msg_id or 10,
        telegram_tracklist_target=tgt,
    )


def _make_handler(
    *,
    state: SetCastServerState,
    dist_root: Path,
    command: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[BaseApiHandler, list[tuple[int, dict]]]:
    handler = BaseApiHandler.__new__(BaseApiHandler)
    handler.state = state
    handler.dist_root = dist_root
    handler.command = command
    handler.path = "/test"
    handler.headers = headers or {}  # type: ignore[assignment]
    handler.rfile = io.BytesIO(body)  # type: ignore[assignment]
    handler.wfile = io.BytesIO()  # type: ignore[assignment]
    handler.close_connection = False
    handler._body_read = False
    sent: list[tuple[int, dict]] = []
    handler.send_json = lambda code, payload: sent.append((code, payload))  # type: ignore[method-assign]
    handler.send_response = MagicMock()  # type: ignore[method-assign]
    handler.send_header = MagicMock()  # type: ignore[method-assign]
    handler.end_headers = MagicMock()  # type: ignore[method-assign]
    return handler, sent


class MainLoopsEdgeTests(unittest.TestCase):
    def test_publisher_and_collector_loops_edge_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                store.save_settings(
                    AppSettings(
                        auto_poll_enabled=True,
                        tracked_enabled=True,
                        tracked_max_per_run=2,
                        tracked_interval_minutes=10,
                    )
                )
                scraper = MagicMock()
                scraper.proxy_url = ""
                scraper.rate_limit_remaining_seconds.return_value = 0
                runner = MagicMock()
                state = SetCastServerState(
                    store=store,
                    scraper=scraper,
                    runner=runner,
                    dist_dir=Path(tmp),
                    wake_event=threading.Event(),
                    enrich_mode="hybrid",
                )

                # Publisher loop: tracked check warning, then outer loop error
                stop = threading.Event()
                runner.run_next_job.side_effect = [False, RuntimeError("loop boom")]
                runner.run_tracked_releases_check_once.side_effect = RuntimeError(
                    "trk boom"
                )
                orig_wait = state.wake_event.wait
                calls = [0]

                def _stop_after_two(timeout: float | None = None) -> bool:
                    calls[0] += 1
                    if calls[0] >= 2:
                        stop.set()
                    return False

                with patch.object(
                    state.wake_event, "wait", side_effect=_stop_after_two
                ):
                    main_mod._publisher_loop(state, stop)
                self.assertFalse(state.worker_running)

                # Collector loop: GHA cooldown skip + hybrid local-preferred enrich
                stop2 = threading.Event()
                with (
                    patch.object(
                        main_mod,
                        "get_gha_dispatch_config",
                        return_value={"token": "t", "repo": "r"},
                    ),
                    patch.object(
                        store, "get_enrich_cooldown_remaining_seconds", return_value=120
                    ),
                    patch.object(
                        store, "has_eligible_discovered_job", return_value=True
                    ),
                    patch.object(
                        store, "has_local_preferred_discovered_job", return_value=True
                    ),
                    patch.object(
                        runner, "enrich_next_discovered_job", return_value=True
                    ),
                    patch.object(main_mod, "trigger_gha_collector", return_value=False),
                    patch.object(stop2, "wait", side_effect=lambda _t: stop2.set()),
                ):
                    main_mod._collector_enricher_loop(state, stop2)
                self.assertTrue(state.wake_event.is_set())

                # Collector loop: local collector raises error, then outer error
                state.enrich_mode = "local"
                store.save_settings(
                    AppSettings(
                        enrich_mode="local",
                        auto_poll_enabled=True,
                        tracked_enabled=False,
                    )
                )
                stop3 = threading.Event()
                runner.run_auto_poll_once.side_effect = RuntimeError("poll fail")
                runner.enrich_next_discovered_job.side_effect = RuntimeError(
                    "enrich boom"
                )
                with (
                    patch.object(
                        store,
                        "get_auto_poll_state",
                        return_value=AutoPollState(last_poll_at="2020-01-01T00:00:00Z"),
                    ),
                    patch.object(stop3, "wait", side_effect=lambda _t: stop3.set()),
                ):
                    main_mod._collector_enricher_loop(state, stop3)
                runner.run_auto_poll_once.assert_called_once()

                # Collector loop: local poll succeeds with enqueued > 0
                stop4 = threading.Event()
                state.wake_event.clear()
                runner.run_auto_poll_once.side_effect = None
                runner.run_auto_poll_once.return_value = {"scanned": 3, "enqueued": 2}
                runner.enrich_next_discovered_job.side_effect = None
                runner.enrich_next_discovered_job.return_value = False
                with (
                    patch.object(
                        store,
                        "get_auto_poll_state",
                        return_value=AutoPollState(last_poll_at="2020-01-01T00:00:00Z"),
                    ),
                    patch.object(stop4, "wait", side_effect=lambda _t: stop4.set()),
                ):
                    main_mod._collector_enricher_loop(state, stop4)
                self.assertTrue(state.wake_event.is_set())

                # main() requeues interrupted jobs and handles signal shutdown cleanly
                captured_handlers: dict[int, object] = {}
                fake_server = MagicMock()

                def _fake_serve() -> None:
                    sig_fn = captured_handlers.get(main_mod.signal.SIGTERM)
                    if callable(sig_fn):
                        sig_fn(main_mod.signal.SIGTERM, None)

                fake_server.serve_forever.side_effect = _fake_serve
                with (
                    patch.dict(
                        "os.environ",
                        {"DATA_DIR": tmp, "DIST_DIR": tmp, "ADMIN_SECRET": "sec"},
                        clear=False,
                    ),
                    patch.object(
                        LocalStore, "requeue_interrupted_jobs", return_value=2
                    ),
                    patch.object(
                        main_mod, "create_http_server", return_value=fake_server
                    ),
                    patch.object(main_mod, "_auto_register_webhook"),
                    patch.object(
                        main_mod.signal,
                        "signal",
                        side_effect=lambda sig, fn: captured_handlers.__setitem__(
                            sig, fn
                        ),
                    ),
                    patch.object(main_mod, "_publisher_loop"),
                    patch.object(main_mod, "_collector_enricher_loop"),
                ):
                    self.assertEqual(main_mod.main(), 0)
                self.assertIsNotNone(orig_wait)
            finally:
                store.close()


class ResponsesEdgeTests(unittest.TestCase):
    def test_cors_drain_json_auth_and_static_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                runner = JobRunner(store, scraper)
                state = SetCastServerState(
                    store=store,
                    scraper=scraper,
                    runner=runner,
                    dist_dir=Path(tmp),
                    wake_event=threading.Event(),
                )
                dist = Path(tmp) / "dist"
                dist.mkdir()

                # Invalid origin triggers ValueError in urlsplit
                h, _ = _make_handler(
                    state=state,
                    dist_root=dist,
                    headers={"Origin": "http://[bad", "Host": "h"},
                )
                with patch(
                    "backend.api.responses.urllib.parse.urlsplit",
                    side_effect=ValueError("bad"),
                ):
                    self.assertIsNone(h.allowed_cors_origin())

                # _drain_unread_body invalid int and oversized body
                h2, _ = _make_handler(
                    state=state, dist_root=dist, headers={"Content-Length": "abc"}
                )
                h2._drain_unread_body()
                h3, _ = _make_handler(
                    state=state, dist_root=dist, headers={"Content-Length": "999999"}
                )
                h3._drain_unread_body()
                self.assertTrue(h3.close_connection)

                # read_json_body invalid length, oversized, and empty body
                h4, _ = _make_handler(
                    state=state, dist_root=dist, headers={"Content-Length": "nope"}
                )
                with self.assertRaises(ValueError):
                    h4.read_json_body()
                h5, _ = _make_handler(
                    state=state, dist_root=dist, headers={"Content-Length": "-1"}
                )
                with self.assertRaises(ValueError):
                    h5.read_json_body()
                h6, _ = _make_handler(
                    state=state, dist_root=dist, headers={"Content-Length": "0"}
                )
                self.assertEqual(h6.read_json_body(), {})

                # require_admin_or_tg_webapp rejects when neither bearer nor initData is valid
                h7, sent7 = _make_handler(state=state, dist_root=dist, headers={})
                self.assertIsNone(h7.require_admin_or_tg_webapp())
                self.assertEqual(sent7[0][0], 401)

                # serve_static when dist_root does not exist -> 503
                h8, sent8 = _make_handler(state=state, dist_root=Path(tmp) / "missing")
                h8.serve_static("/")
                self.assertEqual(sent8[0][0], 503)

                # serve_static SPA fallback when index.html missing -> 404
                h9, sent9 = _make_handler(state=state, dist_root=dist)
                h9.serve_static("/dashboard")
                self.assertEqual(sent9[0][0], 404)
            finally:
                store.close()


class SearchEngineAndMetricsEdgeTests(unittest.TestCase):
    def test_search_engine_empty_dedupe_min_score_and_break(self) -> None:
        self.assertEqual(search_engine.search_audio_candidates(title=""), [])

        class _FakeProvider(search_engine.AudioSearchProvider):
            platform = "hearthis"
            label = "HearThis"

            def search(self, ctx: search_engine.SearchContext) -> list[dict]:
                return [
                    {"platform": "hearthis", "label": "H", "url": "", "title": "Skip"},
                    {
                        "platform": "hearthis",
                        "label": "H",
                        "url": "https://hearthis.at/dj/set/",
                        "title": "Solomun Live",
                    },
                    {
                        "platform": "hearthis",
                        "label": "H",
                        "url": "https://hearthis.at/dj/set/",
                        "title": "Solomun Live",
                    },
                    {
                        "platform": "hearthis",
                        "label": "H",
                        "url": "https://hearthis.at/dj/other/",
                        "title": "Unrelated",
                    },
                    {
                        "platform": "hearthis",
                        "label": "H",
                        "url": "https://hearthis.at/dj/set2/",
                        "title": "Solomun Live 2",
                    },
                ]

        found = search_engine.search_external_media_sources(
            title="Solomun Live",
            performer="Solomun",
            max_results=1,
            min_score=30.0,
            providers=[_FakeProvider()],
        )
        self.assertEqual(len(found), 1)

    def test_metrics_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # No /proc dir
            with patch.object(Path, "is_dir", return_value=False):
                self.assertEqual(metrics._read_process_memory_bytes(), (0, 0))

            # OSError while iterating /proc
            with (
                patch.object(Path, "is_dir", return_value=True),
                patch.object(metrics, "_parse_proc_status_rss", return_value=(0, 1024)),
                patch.object(Path, "iterdir", side_effect=OSError("perm")),
            ):
                self.assertEqual(metrics._read_process_memory_bytes(), (1024, 0))

            # Child RSS traversal through fake /proc entries
            fake_entries = [Path("/proc/10"), Path("/proc/20"), Path("/proc/30")]
            pid_map = {
                str(metrics.os.getpid()): (1, 100),
                "10": (metrics.os.getpid(), 200),
                "20": (10, 300),
                "30": (20, 400),
            }

            def _fake_parse(p: Path) -> tuple[int, int]:
                return pid_map.get(p.parent.name, (0, 0))

            with (
                patch.object(Path, "is_dir", return_value=True),
                patch.object(Path, "iterdir", return_value=fake_entries),
                patch.object(
                    metrics, "_parse_proc_status_rss", side_effect=_fake_parse
                ),
            ):
                self_rss, child_rss = metrics._read_process_memory_bytes()
                self.assertEqual((self_rss, child_rss), (100, 900))

            # _dir_size_bytes handles per-file OSError and outer rglob OSError
            dl = base / "dl"
            dl.mkdir()
            (dl / "a.bin").write_bytes(b"123")
            with (
                patch.object(Path, "exists", return_value=True),
                patch.object(Path, "is_file", return_value=True),
                patch.object(Path, "stat", side_effect=OSError("gone")),
            ):
                self.assertEqual(metrics._dir_size_bytes(dl), 0)
            with patch.object(Path, "rglob", side_effect=OSError("denied")):
                self.assertEqual(metrics._dir_size_bytes(dl), 0)
            with patch.object(Path, "is_file", side_effect=OSError("io")):
                self.assertEqual(metrics._file_size_bytes(dl / "a.bin"), 0)


class HistoryRepoAndPostManagerEdgeTests(unittest.TestCase):
    def test_history_repo_corrupt_rows_and_empty_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                store.ctx.conn.execute(
                    "INSERT INTO history (tracklist_id, data, published_at) VALUES (?, ?, ?)",
                    ("bad_hist", "{broken", "2026-01-01T00:00:00Z"),
                )
                rec = _make_record("leg1")
                store.save_history_record(rec)
                store.ctx.conn.execute(
                    "INSERT INTO tracked_releases (tracklist_id, data, updated_at) VALUES (?, ?, ?)",
                    ("bad_trk", "{broken", "2026-01-01T00:00:00Z"),
                )
                store.ctx.conn.commit()

                self.assertEqual(len(store.load_history()), 1)
                self.assertIsNone(store.get_history_record(""))
                self.assertEqual(
                    store.get_history_record("r_leg1").tracklist_id, "leg1"
                )  # type: ignore[union-attr]
                self.assertFalse(store.has_history_record(""))
                self.assertFalse(store.is_tracklist_seen_or_handled(""))

                store.mark_tracklist_seen("", "https://x", "X", "queued")
                store.mark_tracklist_seen("seen_pub", "https://x", "X", "published")
                self.assertTrue(store.is_tracklist_seen_or_handled("seen_pub"))
                self.assertEqual(store.get_tracked_releases(), [])
            finally:
                store.close()

    def test_post_manager_and_post_handlers_and_webhook_edges(self) -> None:
        # post_manager fallback targets & missing chat/audio guards
        rec_no_target = _make_record("p1", placement=None, audio_msg_id=11)
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            patch.object(post_manager, "safe_edit_caption") as mock_cap,
        ):
            res = post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=rec_no_target,
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                target_placement="audio_caption",
            )
            mock_cap.assert_called_once()
            self.assertEqual(res["tracklistTarget"].placement, "audio_caption")

        rec_no_audio = _make_record(
            "p2", placement="audio_caption", msg_ids=[], audio_msg_id=None
        )
        rec_no_audio.telegram_message_id = None
        with (
            patch.object(
                post_manager,
                "fetch_channel_chat_info",
                return_value=("-100123", "-100999"),
            ),
            self.assertRaises(RuntimeError),
        ):
            post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=rec_no_audio,
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                target_placement="audio_caption",
            )

        rec_no_linked = _make_record(
            "p3", placement="audio_caption", msg_ids=[11], audio_msg_id=11
        )
        rec_no_linked.telegram_tracklist_target.chat_id = "-100123"  # type: ignore[union-attr]
        with (
            patch.object(
                post_manager, "fetch_channel_chat_info", return_value=("-100123", None)
            ),
            self.assertRaises(RuntimeError),
        ):
            post_manager.update_published_telegram_post(
                token="tok",
                channel_id="@c",
                record=rec_no_linked,
                tracklist_html="<b>tl</b>",
                full_caption_html="<b>full</b>",
                target_placement="messages",
            )

        # reply_to_resolver invoked in handle_update_post + error branch + delete_post tg warning
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                runner = JobRunner(store, scraper)
                state = SetCastServerState(
                    store=store,
                    scraper=scraper,
                    runner=runner,
                    dist_dir=Path(tmp),
                    wake_event=threading.Event(),
                )
                store.save_history_record(_make_record("ph1"))
                store.save_telegram_forward("-100123", 11, -100999, 55)

                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("tok", "-100123"),
                    ),
                    patch.object(
                        post_handlers, "update_published_telegram_post"
                    ) as mock_upd,
                ):
                    mock_upd.return_value = {
                        "channelId": "-100123",
                        "tracklistTarget": None,
                    }
                    code, _ = post_handlers.handle_update_post(
                        state, {"tracklistId": "ph1", "targetPlacement": "invalid_val"}
                    )
                    self.assertEqual(code, 200)
                    resolver = mock_upd.call_args.kwargs["reply_to_resolver"]
                    self.assertEqual(resolver("-100123", 11), 55)

                    mock_upd.side_effect = RuntimeError("upd fail")
                    self.assertEqual(
                        post_handlers.handle_update_post(state, {"tracklistId": "ph1"})[
                            0
                        ],
                        500,
                    )

                with (
                    patch.object(
                        store,
                        "get_telegram_credentials",
                        return_value=("tok", "-100123"),
                    ),
                    patch.object(
                        post_handlers,
                        "delete_telegram_messages",
                        side_effect=RuntimeError("del warn"),
                    ),
                ):
                    code, body = post_handlers.handle_delete_post(
                        state, {"tracklistId": "ph1", "deleteFromTelegram": True}
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(body["telegramWarning"], "del warn")

                # webhook /poll and /publish exception branches
                mock_runner = MagicMock()
                mock_runner.store = store
                mock_runner.dispatch_collector_poll.side_effect = RuntimeError(
                    "poll err"
                )
                mock_runner.enqueue_publish_job.side_effect = RuntimeError("pub err")
                with patch.object(webhook, "notify_telegram_chat") as mock_notify:
                    webhook._dispatch_poll_command(
                        "tok", "1", mock_runner, threading.Event(), 5
                    )
                    webhook._dispatch_publish_command(
                        "tok",
                        "1",
                        "/publish https://www.1001tracklists.com/tracklist/abc123/s.html",
                        mock_runner,
                        threading.Event(),
                    )
                    import time as _t

                    _t.sleep(0.05)
                    self.assertEqual(mock_notify.call_count, 2)
            finally:
                store.close()


class TrackedReleasesEdgeTests(unittest.TestCase):
    def test_tracked_remaining_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                scraper = MagicMock()
                scraper.proxy_url = ""
                scraper.rate_limit_remaining_seconds.return_value = 0
                runner = JobRunner(store, scraper)

                # Limit cap break in get_due_tracked_releases
                for tid in ("d1", "d2"):
                    store.save_history_record(_make_record(tid))
                    rel = TrackedRelease(
                        tracklist_id=tid,
                        url=f"https://www.1001tracklists.com/tracklist/{tid}/s.html",
                        title=tid,
                        performer="DJ",
                        artwork_url="",
                        has_audio=False,
                        has_timecodes=False,
                        created_at="2026-12-20T00:00:00Z",
                        updated_at="2026-12-20T00:00:00Z",
                    )
                    store.save_tracked_release(rel)
                    store.ctx.conn.execute(
                        "UPDATE tracked_releases SET data = ? WHERE tracklist_id = ?",
                        (
                            json.dumps(
                                {**rel.to_dict(), "updatedAt": "2026-12-20T00:00:00Z"}
                            ),
                            tid,
                        ),
                    )
                store.ctx.conn.commit()
                self.assertEqual(
                    len(runner.get_due_tracked_releases(limit=1, min_age_seconds=60)), 1
                )

                # Cached fallback when allow_remote_scrape=False, rate_limit_remaining>0, RateLimitError, Exception
                details_no_tc = TracklistDetails(
                    id="d1",
                    url="https://www.1001tracklists.com/tracklist/d1/s.html",
                    title="DJ - Set",
                    performer="DJ",
                    set_title="Set",
                    tracks=[
                        TrackItem(
                            position="01",
                            cue_seconds=None,
                            cue_formatted="",
                            title="A - B",
                        )
                    ],
                )
                store.save_tracklist_details(details_no_tc)
                rel1 = TrackedRelease(
                    tracklist_id="d1",
                    url=details_no_tc.url,
                    title="DJ - Set",
                    performer="DJ",
                    artwork_url="",
                    has_audio=True,
                    has_timecodes=False,
                    updated_at="2026-12-20T00:00:00Z",
                )
                with patch.object(
                    store, "get_telegram_credentials", return_value=("tok", "-100123")
                ):
                    self.assertEqual(
                        runner.process_tracked_release(rel1, allow_remote_scrape=False),
                        "updated",
                    )

                    scraper.rate_limit_remaining_seconds.return_value = 60
                    self.assertEqual(
                        runner.process_tracked_release(rel1, allow_remote_scrape=True),
                        "updated",
                    )

                    scraper.rate_limit_remaining_seconds.return_value = 0
                    scraper.fetch_tracklist_details.side_effect = RateLimitError("429")
                    self.assertEqual(
                        runner.process_tracked_release(rel1, allow_remote_scrape=True),
                        "updated",
                    )

                    scraper.fetch_tracklist_details.side_effect = RuntimeError("net")
                    self.assertEqual(
                        runner.process_tracked_release(rel1, allow_remote_scrape=True),
                        "updated",
                    )

                    # Audio attached but still missing timecodes -> keeps tracked release updated
                    details_audio_no_tc = TracklistDetails(
                        id="d2",
                        url="https://www.1001tracklists.com/tracklist/d2/s.html",
                        title="DJ - Set 2",
                        performer="DJ",
                        set_title="Set 2",
                        tracks=[
                            TrackItem(
                                position="01",
                                cue_seconds=None,
                                cue_formatted="",
                                title="No TC",
                            )
                        ],
                        media_sources=[
                            MediaSource(
                                platform="soundcloud",
                                url="https://soundcloud.com/a/b",
                                label="SC",
                                downloadable=True,
                            )
                        ],
                    )
                    rel2 = TrackedRelease(
                        tracklist_id="d2",
                        url=details_audio_no_tc.url,
                        title="DJ - Set 2",
                        performer="DJ",
                        artwork_url="",
                        has_audio=False,
                        has_timecodes=False,
                        updated_at="2026-12-20T00:00:00Z",
                    )
                    audio_f = Path(tmp) / "fake.mp3"
                    audio_f.write_bytes(b"mp3")
                    prep = PreparedAudioResult(
                        audio_paths=[str(audio_f)],
                        total_size_bytes=3,
                        bitrate_kbps=192,
                        duration_seconds=3600,
                        source_platform="soundcloud",
                        cover_hq_path=None,
                        thumb_path=None,
                    )
                    with (
                        patch(
                            "backend.modules.pipeline.tracked.download_and_prepare_audio",
                            return_value=prep,
                        ),
                        patch(
                            "backend.modules.pipeline.tracked.attach_audio_to_published_post",
                            return_value={
                                "channelId": "-100123",
                                "audioMessageId": 22,
                                "tracklistTarget": TelegramTracklistTarget(
                                    chat_id="-100999",
                                    placement="messages",
                                    message_ids=[30],
                                ),
                            },
                        ),
                    ):
                        self.assertEqual(
                            runner.process_tracked_release(
                                rel2, details_override=details_audio_no_tc
                            ),
                            "updated",
                        )

                    # Non-photo mode timecode update chooses audio_caption (short) and messages (too long)
                    rec_short = _make_record("sc1", publish_mode="audio_with_tracklist")
                    rec_long = _make_record("lg1", publish_mode="audio_with_tracklist")
                    store.save_history_record(rec_short)
                    store.save_history_record(rec_long)
                    short_tc = TracklistDetails(
                        id="sc1",
                        url=rec_short.tracklist_url,
                        title="Short",
                        performer="DJ",
                        set_title="Short",
                        tracks=[
                            TrackItem(
                                position="01",
                                cue_seconds=60,
                                cue_formatted="01:00",
                                title="A",
                            )
                        ],
                    )
                    long_tc = TracklistDetails(
                        id="lg1",
                        url=rec_long.tracklist_url,
                        title="Long",
                        performer="DJ",
                        set_title="Long",
                        tracks=[
                            TrackItem(
                                position=f"{i:02d}",
                                cue_seconds=i * 60,
                                cue_formatted=f"{i:02d}:00",
                                title="Very Long Track Title " * 4,
                            )
                            for i in range(1, 25)
                        ],
                    )
                    rel_s = TrackedRelease(
                        tracklist_id="sc1",
                        url=rec_short.tracklist_url,
                        title="Short",
                        performer="DJ",
                        artwork_url="",
                        has_audio=True,
                        has_timecodes=False,
                        updated_at="2026-12-20T00:00:00Z",
                    )
                    rel_l = TrackedRelease(
                        tracklist_id="lg1",
                        url=rec_long.tracklist_url,
                        title="Long",
                        performer="DJ",
                        artwork_url="",
                        has_audio=True,
                        has_timecodes=False,
                        updated_at="2026-12-20T00:00:00Z",
                    )
                    with patch(
                        "backend.modules.pipeline.tracked.update_published_telegram_post",
                        return_value={"channelId": "-100123", "tracklistTarget": None},
                    ) as mock_upd:
                        self.assertEqual(
                            runner.process_tracked_release(
                                rel_s, details_override=short_tc
                            ),
                            "resolved",
                        )
                        self.assertEqual(
                            mock_upd.call_args.kwargs["target_placement"],
                            "audio_caption",
                        )
                        with patch(
                            "backend.modules.pipeline.tracked.compact_tracks_text",
                            return_value=("x" * 1100, 0),
                        ):
                            self.assertEqual(
                                runner.process_tracked_release(
                                    rel_l, details_override=long_tc
                                ),
                                "resolved",
                            )
                            self.assertEqual(
                                mock_upd.call_args.kwargs["target_placement"],
                                "messages",
                            )

                    # run_tracked_releases_check_once stops immediately when should_stop() turns True
                    calls = [0]

                    def _stop_on_second() -> bool:
                        calls[0] += 1
                        return calls[0] >= 2

                    with (
                        patch.object(
                            runner,
                            "get_due_tracked_releases",
                            return_value=[rel_s, rel_l],
                        ),
                        patch.object(
                            runner, "process_tracked_release", return_value="updated"
                        ),
                    ):
                        runner.run_tracked_releases_check_once(
                            limit=2, should_stop=_stop_on_second
                        )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
