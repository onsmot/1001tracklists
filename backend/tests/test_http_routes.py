"""End-to-end HTTP routing tests for SetCastHandler (routes.py, responses.py, state.py)."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.api import SetCastServerState, create_http_server
from backend.core import PublishedRecord, TrackItem, TracklistDetails
from backend.modules.pipeline import JobRunner
from backend.storage import LocalStore


def _req(
    port: int,
    method: str,
    path: str,
    body: dict | str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict | str, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = dict(headers or {})
    data: bytes | None = None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(body, str):
        data = body.encode("utf-8")
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    try:
        return resp.status, json.loads(raw), resp_headers
    except ValueError:
        return resp.status, raw, resp_headers


def _make_tg_init_data(
    bot_token: str, user_id: int = 7, username: str = "djuser"
) -> str:
    params = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "username": username}),
    }
    dcs = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(params)


class HttpRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.dist = root / "dist"
        self.dist.mkdir()
        (self.dist / "index.html").write_text(
            "<html><body>SPA</body></html>", encoding="utf-8"
        )
        (self.dist / "app.js").write_text("console.log('ok');", encoding="utf-8")

        self.store = LocalStore(data_dir=root / "data")
        self.scraper = MagicMock()
        self.scraper.proxy_url = ""
        self.scraper.rate_limit_remaining_seconds.return_value = 0
        self.scraper.metrics_snapshot.return_value = {"requests": {}, "camoufox": {}}
        self.runner = JobRunner(store=self.store, scraper=self.scraper)
        self.wake = threading.Event()
        self.state = SetCastServerState(
            store=self.store,
            scraper=self.scraper,
            runner=self.runner,
            dist_dir=self.dist,
            wake_event=self.wake,
            admin_secret="admin-secret-123",
            ingest_secret="ingest-secret-456",
            enrich_mode="hybrid",
            allowed_origin="https://panel.example.com",
            webhook_secret="wh-sec",
            admin_chat_id="7",
        )
        self.server = create_http_server("127.0.0.1", 0, self.state)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.admin_tok, _ = self.state.sessions.create()
        self.admin_hdr = {"Authorization": f"Bearer {self.admin_tok}"}
        self.ingest_hdr = {"Authorization": "Bearer ingest-secret-456"}

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self.store.close()
        self._tmp.cleanup()

    def test_public_cors_metrics_and_static_routes(self) -> None:
        code, _, hdrs = _req(
            self.port,
            "OPTIONS",
            "/api/health",
            headers={"Origin": "https://panel.example.com"},
        )
        self.assertEqual(code, 204)
        self.assertEqual(
            hdrs.get("access-control-allow-origin"), "https://panel.example.com"
        )

        code, _, hdrs = _req(
            self.port,
            "OPTIONS",
            "/api/health",
            headers={"Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(code, 204)
        self.assertEqual(
            hdrs.get("access-control-allow-origin"), f"http://127.0.0.1:{self.port}"
        )

        code, body, _ = _req(self.port, "GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

        code, body, _ = _req(self.port, "GET", "/api/auth/status")
        self.assertEqual(code, 200)
        self.assertTrue(body["configured"])

        code, body, _ = _req(self.port, "GET", "/api/genres")
        self.assertEqual(code, 200)
        self.assertTrue(len(body["genres"]) > 0)

        # Metrics allowed on loopback, denied when proxied
        code, body, _ = _req(self.port, "GET", "/metrics")
        self.assertEqual(code, 200)
        self.assertIn("setcast_up 1", body)
        code, _, _ = _req(
            self.port, "GET", "/metrics", headers={"X-Forwarded-For": "1.2.3.4"}
        )
        self.assertEqual(code, 403)

        # Static assets + SPA fallback + missing file extension
        code, body, _ = _req(self.port, "GET", "/app.js")
        self.assertEqual(code, 200)
        self.assertIn("console.log", body)
        code, body, _ = _req(self.port, "GET", "/queue/details")
        self.assertEqual(code, 200)
        self.assertIn("SPA", body)
        code, _, _ = _req(self.port, "GET", "/missing.js")
        self.assertEqual(code, 404)

    def test_admin_internal_cue_points_and_error_paths(self) -> None:
        # Internal GET routes
        self.assertEqual(_req(self.port, "GET", "/api/internal/status")[0], 401)
        self.assertEqual(
            _req(self.port, "GET", "/api/internal/status", headers=self.ingest_hdr)[0],
            200,
        )
        self.assertEqual(
            _req(self.port, "GET", "/api/internal/config", headers=self.ingest_hdr)[0],
            200,
        )
        self.assertEqual(
            _req(
                self.port,
                "GET",
                "/api/internal/enrich/next?limit=2",
                headers=self.ingest_hdr,
            )[0],
            200,
        )
        self.assertEqual(
            _req(
                self.port,
                "GET",
                "/api/internal/tracked/next?limit=abc",
                headers=self.ingest_hdr,
            )[0],
            200,
        )
        self.assertEqual(
            _req(self.port, "GET", "/api/internal/nope", headers=self.ingest_hdr)[0],
            404,
        )

        # Internal POST unknown & invalid JSON & Grafana alert
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/internal/unknown",
                body={},
                headers=self.ingest_hdr,
            )[0],
            404,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/internal/feed/ingest",
                body="{bad",
                headers=self.ingest_hdr,
            )[0],
            400,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/internal/feed/ingest",
                body="[1,2]",
                headers=self.ingest_hdr,
            )[0],
            400,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/internal/alerts/grafana",
                body={"title": "Test"},
            )[0],
            200,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/internal/alerts/grafana",
                body={},
                headers={"X-Forwarded-For": "5.6.7.8"},
            )[0],
            403,
        )

        # Admin GET routes
        self.assertEqual(_req(self.port, "GET", "/api/bootstrap")[0], 401)
        self.assertEqual(
            _req(self.port, "GET", "/api/bootstrap", headers=self.admin_hdr)[0], 200
        )
        self.assertEqual(
            _req(self.port, "GET", "/api/jobs", headers=self.admin_hdr)[0], 200
        )
        self.assertEqual(
            _req(self.port, "GET", "/api/history", headers=self.admin_hdr)[0], 200
        )
        with patch.object(
            self.state, "get_telegram_status", return_value={"configured": False}
        ):
            self.assertEqual(
                _req(self.port, "GET", "/api/telegram/status", headers=self.admin_hdr)[
                    0
                ],
                200,
            )
        self.assertEqual(
            _req(self.port, "GET", "/api/nope", headers=self.admin_hdr)[0], 404
        )

        # Cue points GET/PUT via admin & Telegram initData
        self.assertEqual(
            _req(self.port, "GET", "/api/cue-points/bad!id", headers=self.admin_hdr)[0],
            400,
        )
        self.assertEqual(
            _req(self.port, "GET", "/api/cue-points/missing1", headers=self.admin_hdr)[
                0
            ],
            404,
        )

        rec = PublishedRecord(
            id="r1",
            tracklist_id="tlcue1",
            tracklist_url="https://www.1001tracklists.com/tracklist/tlcue1/set.html",
            title="DJ - Cue Set",
            performer="DJ",
            genres="House",
            artwork_url="",
            format="mp3",
            bitrate_kbps=192,
            file_size_bytes=1024,
            duration_seconds=3600,
            track_count=1,
            source_platform="soundcloud",
            published_at="2026-01-01T00:00:00Z",
            tracks=[
                TrackItem(
                    position="01", cue_seconds=0, cue_formatted="00:00", title="Intro"
                )
            ],
        )
        self.store.save_history_record(rec)
        code, body, _ = _req(
            self.port, "GET", "/api/cue-points/tlcue1", headers=self.admin_hdr
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["cuePoints"]["source"], "history")

        with patch.object(
            self.store, "get_telegram_credentials", return_value=("123:ABC", "@chan")
        ):
            init_data = _make_tg_init_data("123:ABC")
            code, _, _ = _req(
                self.port,
                "PUT",
                "/api/cue-points/tlcue1",
                body={
                    "tracks": [
                        {
                            "position": "01",
                            "cueSeconds": 10,
                            "cueFormatted": "00:10",
                            "title": "Intro",
                        }
                    ]
                },
                headers={"X-Telegram-Init-Data": init_data},
            )
            self.assertEqual(code, 200)
            unauth_init = _make_tg_init_data("123:ABC", user_id=999, username="stranger")
            code_unauth, _, _ = _req(
                self.port,
                "PUT",
                "/api/cue-points/tlcue1",
                body={"tracks": []},
                headers={"X-Telegram-Init-Data": unauth_init},
            )
            self.assertEqual(code_unauth, 403)

        code, body, _ = _req(
            self.port, "GET", "/api/cue-points/tlcue1", headers=self.admin_hdr
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["cuePoints"]["source"], "telegram_webapp")

        # PUT settings & unknown
        self.assertEqual(
            _req(
                self.port,
                "PUT",
                "/api/settings",
                body={"key": "app_settings", "value": {"enrichMode": "local"}},
                headers=self.admin_hdr,
            )[0],
            200,
        )
        self.assertEqual(
            _req(self.port, "PUT", "/api/unknown", body={}, headers=self.admin_hdr)[0],
            404,
        )

        # POST jobs, retry, details, poll, unknown, webhook
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/webhook/telegram",
                body={},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )[0],
            401,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/webhook/telegram",
                body={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wh-sec"},
            )[0],
            200,
        )
        code, enq, _ = _req(
            self.port,
            "POST",
            "/api/jobs",
            body={
                "tracklistUrl": "https://www.1001tracklists.com/tracklist/jobrt1/set.html",
                "title": "Set",
            },
            headers=self.admin_hdr,
        )
        self.assertEqual(code, 200)
        jid = enq["job"]["id"]
        self.assertEqual(
            _req(
                self.port,
                "POST",
                "/api/jobs/missing/retry",
                body={},
                headers=self.admin_hdr,
            )[0],
            404,
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                f"/api/jobs/{jid}/retry",
                body={},
                headers=self.admin_hdr,
            )[0],
            200,
        )
        det = TracklistDetails(
            id="jobrt1",
            url="https://www.1001tracklists.com/tracklist/jobrt1/set.html",
            title="DJ - Set",
            performer="DJ",
            set_title="Set",
            date="2026-01-01",
            duration="01:00:00",
            genres="House",
            artwork_url="",
            tracks=[],
            media_sources=[],
        )
        self.assertEqual(
            _req(
                self.port,
                "POST",
                f"/api/jobs/{jid}/details",
                body={"details": det.to_dict()},
                headers=self.admin_hdr,
            )[0],
            200,
        )
        with patch.object(
            self.runner,
            "dispatch_collector_poll",
            return_value={"scanned": 0, "enqueued": 0},
        ):
            self.assertEqual(
                _req(
                    self.port, "POST", "/api/poll/now", body={}, headers=self.admin_hdr
                )[0],
                200,
            )
            time.sleep(0.05)
        self.assertEqual(
            _req(self.port, "POST", "/api/nope", body={}, headers=self.admin_hdr)[0],
            404,
        )

        # DELETE routes
        self.assertEqual(
            _req(self.port, "DELETE", f"/api/jobs/{jid}", headers=self.admin_hdr)[0],
            200,
        )
        self.assertEqual(
            _req(self.port, "DELETE", "/api/jobs", headers=self.admin_hdr)[0], 200
        )
        self.assertEqual(
            _req(self.port, "DELETE", "/api/history", headers=self.admin_hdr)[0], 200
        )
        self.assertEqual(
            _req(self.port, "DELETE", "/api/nope", headers=self.admin_hdr)[0], 404
        )


if __name__ == "__main__":
    unittest.main()
