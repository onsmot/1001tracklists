"""Unit tests for HearThis.at resolver and direct HTTP audio stream downloader."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.modules.audio.download import hearthis


def _fake_resp(
    body: bytes | list[bytes], status: int = 200, headers: dict[str, str] | None = None
) -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    if isinstance(body, list):
        resp.read.side_effect = body
    else:
        resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class HearThisTests(unittest.TestCase):
    def test_extract_hearthis_attrs(self) -> None:
        html = (
            '<div data-src="https://stream.hearthis.at/track.mp3?s=1&amp;x=2" '
            'data-detail="/dj-one/mix-one/" data-trackid="4242"></div>'
        )
        s_url, det, tid = hearthis.extract_hearthis_attrs(html)
        self.assertEqual(s_url, "https://stream.hearthis.at/track.mp3?s=1&x=2")
        self.assertEqual(det, "/dj-one/mix-one/")
        self.assertEqual(tid, "4242")

        preview_html = '<div data-src="https://preview.hearthis.at/30s.mp3"></div>'
        self.assertEqual(
            hearthis.extract_hearthis_attrs(preview_html), (None, None, None)
        )

    def test_fetch_embed_and_api(self) -> None:
        self.assertEqual(
            hearthis.fetch_hearthis_embed("http://127.0.0.1/bad"), (None, None)
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_fake_resp(
                b'<div data-src="https://s.hearthis.at/a.mp3" data-detail="/a/b/"></div>'
            ),
        ):
            self.assertEqual(
                hearthis.fetch_hearthis_embed("https://app.hearthis.at/embed/1/"),
                ("https://s.hearthis.at/a.mp3", "/a/b/"),
            )
        with patch("urllib.request.urlopen", return_value=_fake_resp(b"", status=404)):
            self.assertEqual(
                hearthis.fetch_hearthis_embed("https://app.hearthis.at/embed/1/"),
                (None, None),
            )
        with patch("urllib.request.urlopen", side_effect=OSError("net err")):
            self.assertEqual(
                hearthis.fetch_hearthis_embed("https://app.hearthis.at/embed/1/"),
                (None, None),
            )

        self.assertEqual(hearthis.fetch_hearthis_api("onlyone"), ([], None, None))
        payload = json.dumps(
            {
                "id": 99,
                "downloadable": 1,
                "download_url": "https://cdn.hearthis.at/dl.mp3",
                "stream_url": "https://preview.hearthis.at/prev.mp3",
                "permalink_url": "https://hearthis.at/a/b/",
            }
        ).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=_fake_resp(payload)):
            urls, perm, tid = hearthis.fetch_hearthis_api("/a/b/")
            self.assertEqual(urls, ["https://cdn.hearthis.at/dl.mp3"])
            self.assertEqual(perm, "https://hearthis.at/a/b/")
            self.assertEqual(tid, "99")

        with patch(
            "urllib.request.urlopen", return_value=_fake_resp(b"<html>err</html>")
        ):
            self.assertEqual(hearthis.fetch_hearthis_api("/a/b/"), ([], None, None))

    def test_resolve_hearthis_audio_candidates(self) -> None:
        with (
            patch.object(
                hearthis,
                "fetch_hearthis_embed",
                side_effect=[
                    (None, None),
                    ("https://cdn.hearthis.at/e.mp3", "/dj/set/"),
                ],
            ),
            patch.object(
                hearthis,
                "fetch_hearthis_api",
                return_value=(
                    ["https://cdn.hearthis.at/api.mp3"],
                    "https://hearthis.at/dj/set/",
                    "123",
                ),
            ),
        ):
            urls, canon = hearthis.resolve_hearthis_audio_candidates(
                "https://hearthis.at/embed/123/"
            )
            self.assertEqual(
                urls,
                ["https://cdn.hearthis.at/e.mp3", "https://cdn.hearthis.at/api.mp3"],
            )
            self.assertEqual(canon, "https://hearthis.at/dj/set/")

        with (
            patch.object(hearthis, "fetch_hearthis_api", return_value=([], None, "55")),
            patch.object(
                hearthis,
                "fetch_hearthis_embed",
                return_value=("https://cdn.hearthis.at/t55.mp3", None),
            ),
        ):
            urls, canon = hearthis.resolve_hearthis_audio_candidates(
                "https://hearthis.at/dj-two/night-mix/"
            )
            self.assertEqual(urls, ["https://cdn.hearthis.at/t55.mp3"])
            self.assertEqual(canon, "https://hearthis.at/dj-two/night-mix/")

        with (
            patch(
                "urllib.request.urlopen",
                return_value=_fake_resp(b'<div data-trackid="77"></div>'),
            ),
            patch.object(
                hearthis,
                "fetch_hearthis_embed",
                return_value=("https://cdn.hearthis.at/fb77.mp3", None),
            ),
        ):
            urls, _ = hearthis.resolve_hearthis_audio_candidates(
                "https://hearthis.at/categories/house/"
            )
            self.assertEqual(urls, ["https://cdn.hearthis.at/fb77.mp3"])

    def test_download_direct_audio_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out.mp3"
            with self.assertRaises(ValueError):
                hearthis.download_direct_audio_stream(
                    "http://127.0.0.1/bad.mp3", dest, "Direct", 10
                )

            opener = MagicMock()
            opener.open.return_value = _fake_resp(b"", status=404)
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                    hearthis.download_direct_audio_stream(
                        "https://cdn.example.com/a.mp3", dest, "Direct", 10
                    )

            opener.open.return_value = _fake_resp(
                b"", headers={"content-type": "text/html"}
            )
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, "text/html"):
                    hearthis.download_direct_audio_stream(
                        "https://cdn.example.com/a.mp3", dest, "Direct", 10
                    )

            opener.open.return_value = _fake_resp(
                [b"<!DOCTYPE html><html>", b""], headers={"content-type": "audio/mpeg"}
            )
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, "HTML"):
                    hearthis.download_direct_audio_stream(
                        "https://cdn.example.com/a.mp3", dest, "Direct", 10
                    )

            opener.open.return_value = _fake_resp(
                [b"short", b""], headers={"content-type": "audio/mpeg"}
            )
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, "слишком мал"):
                    hearthis.download_direct_audio_stream(
                        "https://cdn.example.com/a.mp3", dest, "Direct", 10
                    )

            stages: list[tuple[str, str]] = []
            payload = b"ID3" + b"\x00" * (70 * 1024)
            opener.open.return_value = _fake_resp(
                [payload, b""],
                headers={
                    "content-type": "audio/mpeg",
                    "content-length": str(len(payload)),
                },
            )
            with patch("urllib.request.build_opener", return_value=opener):
                hearthis.download_direct_audio_stream(
                    "https://cdn.example.com/a.mp3",
                    dest,
                    "HearThis",
                    10,
                    on_stage=lambda s, m: stages.append((s, m)),
                    proxy_url="http://127.0.0.1:8080",
                )
            self.assertEqual(dest.stat().st_size, len(payload))
            self.assertTrue(any("HearThis" in m for _, m in stages))


if __name__ == "__main__":
    unittest.main()
