"""Unit tests for core.auth, observability.metrics, and observability.alerts."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.core import (
    PublishedRecord,
    SessionManager,
    TrackedRelease,
    hash_password,
    parse_cookies_payload,
    verify_password,
    verify_telegram_init_data,
)
from backend.observability import alerts, metrics
from backend.storage import LocalStore


def _build_signed_init_data(
    bot_token: str, user: dict | str | None = None, auth_date: int | None = None
) -> str:
    params: dict[str, str] = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date)
    }
    if user is not None:
        params["user"] = json.dumps(user) if isinstance(user, dict) else user
    dcs = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(params)


class AuthTests(unittest.TestCase):
    def test_password_hash_and_verify(self) -> None:
        hashed = hash_password("s3cr3t-pass")
        self.assertTrue(hashed.startswith("scrypt$"))
        self.assertTrue(verify_password("s3cr3t-pass", hashed))
        self.assertFalse(verify_password("wrong-pass", hashed))
        self.assertFalse(verify_password("", hashed))
        self.assertFalse(verify_password("pw", None))
        self.assertFalse(verify_password("pw", "bcrypt$abc$def"))
        self.assertFalse(verify_password("pw", "scrypt$nothex$nothex"))

    def test_verify_telegram_init_data(self) -> None:
        token = "123456:ABCDEF"
        self.assertIsNone(verify_telegram_init_data("", token))
        self.assertIsNone(verify_telegram_init_data("auth_date=123", token))
        self.assertIsNone(verify_telegram_init_data("auth_date=bad&hash=abc", token))

        expired = _build_signed_init_data(
            token, user={"id": 42}, auth_date=int(time.time()) - 90000
        )
        self.assertIsNone(verify_telegram_init_data(expired, token))

        future = _build_signed_init_data(
            token, user={"id": 42}, auth_date=int(time.time()) + 3600
        )
        self.assertIsNone(verify_telegram_init_data(future, token))

        valid = _build_signed_init_data(token, user={"id": 42, "username": "dj"})
        self.assertIsNone(verify_telegram_init_data(valid, "wrong:TOKEN"))
        res = verify_telegram_init_data(valid, token)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["user"]["id"], 42)

        bad_user = _build_signed_init_data(token, user="{not-json")
        self.assertIsNone(verify_telegram_init_data(bad_user, token))
        non_dict_user = _build_signed_init_data(token, user="[1,2]")
        self.assertIsNone(verify_telegram_init_data(non_dict_user, token))

    def test_parse_cookies_payload(self) -> None:
        self.assertIsNone(parse_cookies_payload(None, "youtube"))
        self.assertIsNone(parse_cookies_payload("   ", "youtube"))

        with self.assertRaisesRegex(ValueError, "Netscape"):
            parse_cookies_payload("not a cookie file", "youtube")

        yt_line = ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tSID\tabc"
        mc_line = "#HttpOnly_.mixcloud.com\tTRUE\t/\tTRUE\t9999999999\tsess\txyz"

        with self.assertRaisesRegex(ValueError, "youtube.com"):
            parse_cookies_payload(mc_line, "youtube")
        with self.assertRaisesRegex(ValueError, "mixcloud.com"):
            parse_cookies_payload(yt_line, "mixcloud")

        yt_payload = parse_cookies_payload({"content": yt_line}, "youtube")
        assert yt_payload is not None
        self.assertTrue(yt_payload.content.startswith("# Netscape HTTP Cookie File\n"))
        self.assertEqual(yt_payload.line_count, 1)

        mc_payload = parse_cookies_payload(mc_line, "mixcloud")
        assert mc_payload is not None
        self.assertTrue(mc_payload.content.startswith("#HttpOnly_"))
        self.assertEqual(mc_payload.line_count, 1)

    def test_session_manager_lifecycle(self) -> None:
        mgr = SessionManager(ttl_seconds=60)
        self.assertFalse(mgr.is_valid(""))
        self.assertFalse(mgr.is_valid("unknown"))

        tok, exp_iso = mgr.create()
        self.assertTrue(exp_iso.endswith("Z"))
        self.assertTrue(mgr.is_valid(tok))
        mgr.revoke("")
        mgr.revoke(tok)
        self.assertFalse(mgr.is_valid(tok))

        exp_mgr = SessionManager(ttl_seconds=-1)
        expired_tok, _ = exp_mgr.create()
        self.assertFalse(exp_mgr.is_valid(expired_tok))
        exp_mgr.create()  # triggers prune


class ObservabilityMetricsTests(unittest.TestCase):
    def test_loopback_and_helpers(self) -> None:
        self.assertTrue(metrics.is_loopback_client("127.0.0.1"))
        self.assertTrue(metrics.is_loopback_client("::1"))
        self.assertTrue(metrics.is_loopback_client("::ffff:127.0.0.1"))
        self.assertFalse(
            metrics.is_loopback_client("127.0.0.1", forwarded_for="1.2.3.4")
        )
        self.assertFalse(metrics.is_loopback_client("10.0.0.1"))
        self.assertEqual(metrics._prom_label('a\\"b\nc'), 'a\\\\\\"bc')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status = root / "status"
            status.write_text(
                "Name:\tpy\nPPid:\t10\nVmRSS:\t2048 kB\n", encoding="utf-8"
            )
            self.assertEqual(metrics._parse_proc_status_rss(status), (10, 2048 * 1024))
            self.assertEqual(metrics._parse_proc_status_rss(root / "missing"), (0, 0))

            dl = root / "downloads"
            dl.mkdir()
            (dl / "mix.mp3").write_bytes(b"12345")
            (root / "setcast.db").write_bytes(b"123")
            sizes = metrics._measure_storage_bytes(root)
            self.assertEqual(sizes["db"], 3)
            self.assertEqual(sizes["downloads"], 5)
            self.assertEqual(metrics._dir_size_bytes(root / "no_dir"), 0)

    def test_render_prometheus_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                store.save_history_record(
                    PublishedRecord(
                        id="h1",
                        tracklist_id="t1",
                        tracklist_url="https://www.1001tracklists.com/tracklist/t1/a.html",
                        title="Set 1",
                        performer="DJ 1",
                        genres="House",
                        artwork_url="",
                        format="mp3",
                        bitrate_kbps=320,
                        file_size_bytes=1024,
                        duration_seconds=3600,
                        track_count=10,
                        source_platform="soundcloud",
                        published_at="2026-01-01T00:00:00Z",
                        cue_status="complete",
                    )
                )
                store.save_history_record(
                    PublishedRecord(
                        id="h2",
                        tracklist_id="t2",
                        tracklist_url="https://www.1001tracklists.com/tracklist/t2/b.html",
                        title="Set 2",
                        performer="DJ 2",
                        genres="Techno",
                        artwork_url="",
                        format="none",
                        bitrate_kbps=0,
                        file_size_bytes=0,
                        duration_seconds=0,
                        track_count=0,
                        source_platform="",
                        published_at="2026-01-01T00:00:00Z",
                        cue_status="missing",
                    )
                )
                store.save_tracked_release(
                    TrackedRelease(
                        tracklist_id="t2",
                        url="https://www.1001tracklists.com/tracklist/t2/b.html",
                        title="Set 2",
                        performer="DJ 2",
                        artwork_url="",
                        has_audio=False,
                        has_timecodes=False,
                        updated_at="2026-01-01T00:00:00Z",
                    )
                )
                state = MagicMock()
                state.store = store
                state.worker_running = True
                state.scraper.proxy_url = "http://127.0.0.1:8080"
                state.scraper.rate_limit_remaining_seconds.return_value = 30
                state.scraper.metrics_snapshot.return_value = {
                    "requests": {("enricher", "proxy", "ok"): 7},
                    "camoufox": {("enricher", "resolved"): 2},
                }

                metrics._PROXY_PROBE_CACHE.clear()
                with patch(
                    "backend.observability.metrics.socket.create_connection"
                ) as mock_conn:
                    mock_conn.return_value.__enter__.return_value = mock_conn
                    mock_conn.return_value.__exit__.return_value = False
                    text = metrics.render_prometheus_metrics(state)
                    self.assertEqual(mock_conn.call_count, 1)
                    self.assertIn("setcast_worker_running 1", text)
                    self.assertIn("setcast_proxy_configured 1", text)
                    self.assertIn("setcast_proxy_reachable 1", text)
                    # Second call within TTL uses cache without opening a new socket
                    cached_text = metrics.render_prometheus_metrics(state)
                    self.assertEqual(mock_conn.call_count, 1)
                    self.assertIn("setcast_proxy_reachable 1", cached_text)

                metrics._PROXY_PROBE_CACHE.clear()
                with patch(
                    "backend.observability.metrics.socket.create_connection",
                    side_effect=OSError("timed out"),
                ):
                    down_text = metrics.render_prometheus_metrics(state)
                    self.assertIn("setcast_proxy_configured 1", down_text)
                    self.assertIn("setcast_proxy_reachable 0", down_text)

                self.assertIn("setcast_history_total 2", text)
                self.assertIn("setcast_history_missing_audio 1", text)
                self.assertIn("setcast_tracked_missing_both 1", text)
                self.assertIn(
                    'setcast_history_by_platform{platform="soundcloud"} 1', text
                )
                self.assertIn('setcast_history_by_platform{platform="direct"} 1', text)
                self.assertIn(
                    'setcast_scraper_requests_total{role="enricher",route="proxy",outcome="ok"} 7',
                    text,
                )
                self.assertIn(
                    'setcast_camoufox_total{role="enricher",outcome="resolved"} 2', text
                )

                state.scraper.metrics_snapshot.return_value = {
                    "requests": {},
                    "camoufox": {},
                }
                empty_text = metrics.render_prometheus_metrics(state)
                self.assertIn(
                    'setcast_scraper_requests_total{role="enricher",route="proxy",outcome="ok"} 0',
                    empty_text,
                )
                self.assertIn(
                    'setcast_camoufox_total{role="enricher",outcome="overuse"} 0',
                    empty_text,
                )
            finally:
                store.close()


class ObservabilityAlertsTests(unittest.TestCase):
    def test_format_and_handle_grafana_alerts(self) -> None:
        self.assertIn(
            "🔴 <b>SetCast Alert</b>", alerts.format_grafana_alert_telegram_html({})
        )
        self.assertIn(
            "✅ <b>Recovered</b>",
            alerts.format_grafana_alert_telegram_html(
                {"status": "resolved", "title": "Recovered"}
            ),
        )
        self.assertEqual(
            alerts.format_grafana_alert_telegram_html({"alerts": ["bad"]}),
            "🔴 <b>SetCast Alert</b>",
        )

        formatted = alerts.format_grafana_alert_telegram_html(
            {
                "alerts": [
                    {
                        "status": "firing",
                        "labels": {"alertname": "High <RAM>"},
                        "annotations": {"summary": "95% used"},
                    },
                    {
                        "status": "resolved",
                        "labels": {"alertname": "API Down"},
                        "annotations": {"description": "Back up"},
                    },
                ]
            }
        )
        self.assertIn("High &lt;RAM&gt;", formatted)
        self.assertIn("95% used", formatted)
        self.assertIn("✅ Восстановлено: API Down", formatted)

        state = MagicMock()
        state.store.get_telegram_credentials.return_value = ("", "")
        state.admin_chat_id = ""
        with patch.dict("os.environ", {"TELEGRAM_ADMIN_CHAT_ID": ""}, clear=False):
            code, body = alerts.handle_grafana_alert(state, {})
            self.assertEqual(code, 200)
            self.assertEqual(body["skipped"], "telegram_admin_unconfigured")

        state.store.get_telegram_credentials.return_value = ("bot-tok", "@chan")
        state.admin_chat_id = "111, 222"
        with patch.object(alerts, "notify_telegram_chat") as mock_notify:
            code, body = alerts.handle_grafana_alert(
                state, {"status": "firing", "title": "Disk Full"}
            )
            self.assertEqual(code, 200)
            self.assertEqual(body, {"ok": True, "delivered": 2})
            self.assertEqual(mock_notify.call_count, 2)


if __name__ == "__main__":
    unittest.main()
