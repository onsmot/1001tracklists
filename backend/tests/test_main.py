"""Unit tests for backend.main loops, webhook registration, and startup/shutdown."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend import main as backend_main
from backend.core import AppSettings
from backend.storage import LocalStore


class MainModuleTests(unittest.TestCase):
    def test_auto_register_webhook(self) -> None:
        state = MagicMock()
        state.public_base_url = "http://insecure.local"
        with patch.object(backend_main, "telegram_request") as mock_tg:
            backend_main._auto_register_webhook(state)
            mock_tg.assert_not_called()

        state.public_base_url = "https://setcast.example.com/"
        state.store.get_telegram_credentials.return_value = ("", "")
        with patch.object(backend_main, "telegram_request") as mock_tg:
            backend_main._auto_register_webhook(state)
            mock_tg.assert_not_called()

        state.store.get_telegram_credentials.return_value = ("bot-tok", "@chan")
        state.webhook_secret = "sec1"
        with patch.object(backend_main, "telegram_request") as mock_tg:
            backend_main._auto_register_webhook(state)
            mock_tg.assert_called_once()
            self.assertEqual(mock_tg.call_args.args[2]["secret_token"], "sec1")

        with patch.object(
            backend_main, "telegram_request", side_effect=RuntimeError("tg down")
        ):
            backend_main._auto_register_webhook(state)  # swallowed gracefully

    def test_publisher_loop_runs_job_and_tracked_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                settings = store.get_settings()
                settings.tracked_enabled = True
                settings.tracked_max_per_run = 2
                store.save_settings(settings)

                state = MagicMock()
                state.store = store
                state.wake_event = threading.Event()
                state.effective_enrich_mode.return_value = "local"
                state.scraper.rate_limit_remaining_seconds.return_value = 0
                state.scraper.had_recent_anti_bot.return_value = False
                stop = threading.Event()

                def _side_effect_run() -> bool:
                    # First call did work, second call idle -> runs tracked check -> stop
                    if state.runner.run_next_job.call_count == 1:
                        return True
                    return False

                def _side_effect_tracked(**kwargs) -> None:
                    stop.set()

                state.runner.run_next_job.side_effect = _side_effect_run
                state.runner.run_tracked_releases_check_once.side_effect = (
                    _side_effect_tracked
                )

                with patch.object(stop, "wait"):
                    backend_main._publisher_loop(state, stop)
                self.assertEqual(state.runner.run_next_job.call_count, 2)
                state.runner.run_tracked_releases_check_once.assert_called_once()
                self.assertFalse(state.worker_running)

                # Deferred when recent anti-bot event occurred within 1 hour
                state.runner.reset_mock()
                state.runner.run_next_job.side_effect = None
                state.runner.run_next_job.return_value = False
                state.scraper.had_recent_anti_bot.return_value = True
                stop_ab = threading.Event()
                with patch.object(
                    state.wake_event, "wait", side_effect=lambda **_: stop_ab.set()
                ):
                    backend_main._publisher_loop(state, stop_ab)
                state.runner.run_tracked_releases_check_once.assert_not_called()

                # Deferred when discovered jobs are waiting in queue
                state.scraper.had_recent_anti_bot.return_value = False
                with patch.object(
                    store, "queue_stats", return_value={"discovered": 2, "pending": 2}
                ):
                    stop_disc = threading.Event()
                    with patch.object(
                        state.wake_event,
                        "wait",
                        side_effect=lambda **_: stop_disc.set(),
                    ):
                        backend_main._publisher_loop(state, stop_disc)
                state.runner.run_tracked_releases_check_once.assert_not_called()
            finally:
                store.close()

    def test_collector_enricher_loop_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                settings = AppSettings(
                    auto_poll_enabled=True, tracked_enabled=True, tracked_max_per_run=2
                )
                store.save_settings(settings)

                state = MagicMock()
                state.store = store
                state.max_per_run = 5
                state.wake_event = threading.Event()
                state.scraper.rate_limit_remaining_seconds.return_value = 0

                # Hybrid mode with GHA configured
                state.effective_enrich_mode.return_value = "hybrid"
                stop = threading.Event()
                with (
                    patch.object(
                        backend_main,
                        "get_gha_dispatch_config",
                        return_value={"token": "t", "repo": "o/r"},
                    ),
                    patch.object(
                        backend_main, "trigger_gha_collector", return_value=True
                    ) as mock_c,
                    patch.object(
                        backend_main, "trigger_gha_enricher", return_value=True
                    ) as mock_e,
                    patch.object(stop, "wait", side_effect=lambda *_: stop.set()),
                ):
                    backend_main._collector_enricher_loop(state, stop)
                    mock_c.assert_called_once()
                    mock_e.assert_called_once()

                # Local mode polls collector & runs enricher with calm 75-135s wait
                auto_state = store.get_auto_poll_state()
                auto_state.last_poll_at = ""
                store.save_auto_poll_state(auto_state)
                state.effective_enrich_mode.return_value = "local"
                state.runner.run_auto_poll_once.return_value = {
                    "scanned": 4,
                    "enqueued": 2,
                }
                state.runner.enrich_next_discovered_job.return_value = True
                stop2 = threading.Event()
                waited: list[float] = []

                def _record_wait(sec: float) -> bool:
                    waited.append(sec)
                    stop2.set()
                    return True

                with (
                    patch.object(
                        backend_main, "get_gha_dispatch_config", return_value=None
                    ),
                    patch.object(stop2, "wait", side_effect=_record_wait),
                ):
                    backend_main._collector_enricher_loop(state, stop2)
                    state.runner.run_auto_poll_once.assert_called_once()
                    state.runner.enrich_next_discovered_job.assert_called_once()
                    self.assertTrue(state.wake_event.is_set())
                    self.assertEqual(len(waited), 1)
                    self.assertGreaterEqual(waited[0], 75.0)
                    self.assertLessEqual(waited[0], 135.0)

                # External mode without GHA waits passively
                state.effective_enrich_mode.return_value = "external"
                state.runner.reset_mock()
                stop3 = threading.Event()
                with (
                    patch.object(
                        backend_main, "get_gha_dispatch_config", return_value=None
                    ),
                    patch.object(stop3, "wait", side_effect=lambda *_: stop3.set()),
                ):
                    backend_main._collector_enricher_loop(state, stop3)
                    state.runner.run_auto_poll_once.assert_not_called()
            finally:
                store.close()

    def test_main_startup_and_clean_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_server = MagicMock()
            env = {
                "HOST": "127.0.0.1",
                "PORT": "8009",
                "DATA_DIR": tmp,
                "DIST_DIR": str(Path(tmp) / "missing_dist"),
                "ENRICH_MODE": "invalid_fallback",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(backend_main, "configure_logging"),
                patch.object(backend_main, "_auto_register_webhook") as mock_wh,
                patch.object(
                    backend_main, "create_http_server", return_value=fake_server
                ) as mock_srv,
                patch.object(backend_main, "_publisher_loop"),
                patch.object(backend_main, "_collector_enricher_loop"),
                patch("signal.signal"),
            ):
                rc = backend_main.main()
                self.assertEqual(rc, 0)
                mock_wh.assert_called_once()
                mock_srv.assert_called_once()
                fake_server.serve_forever.assert_called_once()
                fake_server.server_close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
