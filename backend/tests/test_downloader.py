"""Unit tests for backend.modules.audio.download.downloader."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.core import MediaSource
from backend.modules.audio.download import downloader


class DownloaderUnitTests(unittest.TestCase):
    def test_retryable_errors_and_error_formatting(self) -> None:
        self.assertTrue(
            downloader._is_retryable_strategy_error("HTTP Error 403: Forbidden")
        )
        self.assertTrue(
            downloader._is_retryable_strategy_error(
                "Sign in to confirm you're not a bot"
            )
        )
        self.assertFalse(downloader._is_retryable_strategy_error("codec crash"))

        self.assertIn(
            "bgutil",
            downloader._format_download_error("Sign in to confirm", "youtube", None),
        )
        with patch.object(
            downloader,
            "inspect_youtube_cookies_file",
            return_value={"total_rows": 3, "has_auth_cookies": False},
        ):
            self.assertIn(
                "отсутствуют авторизованные",
                downloader._format_download_error(
                    "LOGIN_REQUIRED", "youtube", "/tmp/c.txt"
                ),
            )
        with patch.object(
            downloader,
            "inspect_youtube_cookies_file",
            return_value={"total_rows": 3, "has_auth_cookies": True},
        ):
            self.assertIn(
                "отклонил сессию",
                downloader._format_download_error(
                    "LOGIN_REQUIRED", "youtube", "/tmp/c.txt"
                ),
            )
        self.assertIn(
            "BBC", downloader._format_download_error("geo-restricted", "bbc", None)
        )
        self.assertIn(
            "Mixcloud",
            downloader._format_download_error("mixcloud HTTP 403", "mixcloud", None),
        )
        self.assertIn(
            "премьера",
            downloader._format_download_error("Premieres in 2 hours", "youtube", None),
        )
        self.assertIn(
            "приватное",
            downloader._format_download_error("Private video", "youtube", None),
        )
        self.assertIn(
            "недоступно",
            downloader._format_download_error("Video unavailable", "youtube", None),
        )
        self.assertEqual(
            downloader._format_download_error("plain error", "soundcloud", None),
            "plain error",
        )

    def test_build_yt_dlp_args_platforms(self) -> None:
        with patch.dict(
            os.environ, {"BGUTIL_BASE_URL": "http://127.0.0.1:4416/"}, clear=False
        ):
            yt_args = downloader._build_yt_dlp_args(
                yt_dlp_base=["yt-dlp"],
                plugins_dir=Path("/plugins"),
                has_plugins_dir=True,
                is_youtube=True,
                is_mixcloud=False,
                is_bbc=False,
                strat={"clients": "mweb", "use_proxy": True},
                eff_proxy="http://127.0.0.1:8080",
                isolated_ck=Path("/tmp/ck.txt"),
                allow_large_mtproto=False,
                out_template="/tmp/out.%(ext)s",
                yt_target="https://youtube.com/watch?v=abc",
            )
            self.assertIn("--plugin-dirs", yt_args)
            self.assertIn(
                "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416", yt_args
            )
            self.assertIn("--proxy", yt_args)
            self.assertIn("--cookies", yt_args)

        mc_args = downloader._build_yt_dlp_args(
            yt_dlp_base=["yt-dlp"],
            plugins_dir=Path("/p"),
            has_plugins_dir=False,
            is_youtube=False,
            is_mixcloud=True,
            is_bbc=False,
            strat={"clients": None, "use_proxy": False},
            eff_proxy="",
            isolated_ck=None,
            allow_large_mtproto=True,
            out_template="/tmp/o.%(ext)s",
            yt_target="https://mixcloud.com/a/b/",
        )
        self.assertIn("Referer:https://www.mixcloud.com/", mc_args)
        self.assertIn("bestaudio/best", mc_args)

        bbc_args = downloader._build_yt_dlp_args(
            yt_dlp_base=["yt-dlp"],
            plugins_dir=Path("/p"),
            has_plugins_dir=False,
            is_youtube=False,
            is_mixcloud=False,
            is_bbc=True,
            strat={"clients": None, "use_proxy": False},
            eff_proxy="",
            isolated_ck=None,
            allow_large_mtproto=True,
            out_template="/tmp/o.%(ext)s",
            yt_target="https://bbc.co.uk/programmes/m001abcd",
        )
        self.assertIn("Referer:https://www.bbc.co.uk/", bbc_args)

    def test_try_hearthis_direct_and_bbc_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            src_ht = MediaSource(
                platform="hearthis",
                url="https://hearthis.at/dj/mix/",
                label="HearThis",
                downloadable=True,
            )
            with (
                patch.object(
                    downloader,
                    "resolve_hearthis_audio_candidates",
                    return_value=(
                        ["https://cdn.hearthis.at/1.mp3"],
                        "https://hearthis.at/dj/mix/",
                    ),
                ),
                patch.object(downloader, "download_direct_audio_stream"),
            ):
                p, canon, err = downloader._try_hearthis_direct(
                    safe_media_url=src_ht.url,
                    dl_dir=dl_dir,
                    safe_id="j1",
                    source=src_ht,
                    allow_large_mtproto=False,
                    on_stage=None,
                )
                self.assertIsNotNone(p)
                self.assertEqual(canon, "https://hearthis.at/dj/mix/")
                self.assertEqual(err, "")

            with (
                patch.object(
                    downloader,
                    "resolve_hearthis_audio_candidates",
                    return_value=(["https://cdn.hearthis.at/bad.mp3"], None),
                ),
                patch.object(
                    downloader,
                    "download_direct_audio_stream",
                    side_effect=RuntimeError("403"),
                ),
            ):
                p, _, err = downloader._try_hearthis_direct(
                    safe_media_url=src_ht.url,
                    dl_dir=dl_dir,
                    safe_id="j1",
                    source=src_ht,
                    allow_large_mtproto=False,
                    on_stage=None,
                )
                self.assertIsNone(p)
                self.assertEqual(err, "403")

            src_bbc = MediaSource(
                platform="bbc",
                url="https://www.bbc.co.uk/programmes/m001abcd",
                label="BBC",
                downloadable=True,
            )
            with (
                patch.object(
                    downloader,
                    "resolve_bbc_audio_stream",
                    return_value={"ext": "m4a", "mediaset": "ms", "kind": "hls"},
                ),
                patch.object(downloader, "download_bbc_stream_fallback"),
            ):
                p, err = downloader._try_bbc_fallback(
                    bbc_pid="m001abcd",
                    eff_proxy="",
                    dl_dir=dl_dir,
                    safe_id="j2",
                    source=src_bbc,
                    allow_large_mtproto=False,
                    on_stage=lambda s, m: None,
                )
                self.assertIsNotNone(p)
                self.assertEqual(err, "")

            with patch.object(
                downloader, "resolve_bbc_audio_stream", side_effect=RuntimeError("geo")
            ):
                p, err = downloader._try_bbc_fallback(
                    bbc_pid="m001abcd",
                    eff_proxy="http://127.0.0.1:8080",
                    dl_dir=dl_dir,
                    safe_id="j2",
                    source=src_bbc,
                    allow_large_mtproto=False,
                    on_stage=None,
                )
                self.assertIsNone(p)
                self.assertEqual(err, "geo")

    def test_run_yt_dlp_strategies_and_cookie_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            ck = dl_dir / "yt.txt"
            ck.write_text("# cookie", encoding="utf-8")
            src = MediaSource(
                platform="youtube",
                url="https://www.youtube.com/watch?v=abc12345678",
                label="YouTube",
                downloadable=True,
            )

            def _fake_run(args, timeout_s, on_stdout_line):
                if on_stdout_line:
                    on_stdout_line("[download]  42.0% of 10.0MiB at 1.0MiB/s")
                if "--cookies" not in args:
                    raise RuntimeError("HTTP Error 403")
                (dl_dir / "j3_src.m4a").write_bytes(b"audio")

            stages: list[tuple[str, str]] = []
            with patch.object(downloader, "run_cmd", side_effect=_fake_run):
                found, err = downloader._run_yt_dlp_strategies(
                    source=src,
                    yt_target=src.url,
                    platform_kind="youtube",
                    is_youtube=True,
                    is_mixcloud=False,
                    is_bbc=False,
                    yt_ck=str(ck),
                    mc_ck=None,
                    eff_proxy="",
                    yt_dlp_base=["yt-dlp"],
                    plugins_dir=dl_dir,
                    has_plugins_dir=False,
                    allow_large_mtproto=False,
                    dl_dir=dl_dir,
                    safe_id="j3",
                    out_template=str(dl_dir / "j3_src.%(ext)s"),
                    on_stage=lambda s, m: stages.append((s, m)),
                )
                self.assertIsNotNone(found)
                self.assertEqual(err, "")
                self.assertTrue(any("42.0%" in m for _, m in stages))
            # Isolated cookies cleaned up
            self.assertEqual(list(dl_dir.glob("*cookies*.txt")), [])

    def test_transcode_audio_and_download_and_prepare_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            dl_dir = data_dir / "downloads"
            dl_dir.mkdir()

            # No sources error
            with self.assertRaisesRegex(RuntimeError, "не найдены ссылки"):
                downloader.download_and_prepare_audio(
                    job_id="j0",
                    media_sources=[],
                    audio_format="mp3",
                    title="T",
                    performer="P",
                    album="A",
                    genre="G",
                    date="2026-01-01",
                    artwork_url="",
                    data_dir=data_dir,
                )

            # Successful MP3 transcode via download_and_prepare_audio
            raw_m4a = dl_dir / "j4_src.m4a"
            raw_m4a.write_bytes(b"0" * 1024)
            cover = dl_dir / "j4_cover.jpg"
            cover.write_bytes(b"img")

            def _fake_ffmpeg(args, timeout_s, on_stdout_line):
                if on_stdout_line:
                    on_stdout_line("out_time_us=1800000000")
                Path(args[-1]).write_bytes(b"mp3data")

            src = MediaSource(
                platform="soundcloud",
                url="https://soundcloud.com/dj/set",
                label="SoundCloud",
                downloadable=True,
            )
            with (
                patch.object(
                    downloader,
                    "_download_single_source",
                    return_value=(raw_m4a, "soundcloud", ""),
                ),
                patch.object(downloader, "probe_duration_seconds", return_value=3600),
                patch.object(
                    downloader, "prepare_artwork_files", return_value=(str(cover), None)
                ),
                patch.object(downloader, "run_cmd", side_effect=_fake_ffmpeg),
            ):
                stages: list[tuple[str, str]] = []
                res = downloader.download_and_prepare_audio(
                    job_id="j4",
                    media_sources=[src],
                    audio_format="mp3",
                    title="T",
                    performer="P",
                    album="A",
                    genre="House",
                    date="2026-01-01",
                    artwork_url="https://example.com/art.jpg",
                    data_dir=data_dir,
                    on_stage=lambda s, m: stages.append((s, m)),
                )
                self.assertEqual(res.source_platform, "soundcloud")
                self.assertEqual(res.total_size_bytes, 7)
                self.assertFalse(raw_m4a.exists())

            # M4A stream copy path
            raw_m4a_copy = dl_dir / "j5_src.m4a"
            raw_m4a_copy.write_bytes(b"0" * 1024)
            with (
                patch.object(downloader, "probe_duration_seconds", return_value=3600),
                patch.object(
                    downloader, "prepare_artwork_files", return_value=(None, None)
                ),
                patch.object(
                    downloader, "run_cmd", side_effect=_fake_ffmpeg
                ) as mock_ff,
            ):
                res2 = downloader._transcode_audio(
                    downloaded_raw=raw_m4a_copy,
                    used_platform="direct",
                    dl_dir=dl_dir,
                    safe_id="j5",
                    audio_format="m4a",
                    title="T",
                    performer="P",
                    album="A",
                    genre="",
                    date="",
                    artwork_url="",
                    allow_large_mtproto=True,
                    on_stage=None,
                )
                self.assertIn("copy", mock_ff.call_args.args[0])
                self.assertTrue(res2.audio_paths[0].endswith(".m4a"))

            # All sources fail -> formatted error
            with patch.object(
                downloader,
                "_download_single_source",
                side_effect=RuntimeError("Private video"),
            ):
                with self.assertRaisesRegex(RuntimeError, "приватное"):
                    downloader.download_and_prepare_audio(
                        job_id="j6",
                        media_sources=[src],
                        audio_format="mp3",
                        title="T",
                        performer="P",
                        album="A",
                        genre="G",
                        date="",
                        artwork_url="",
                        data_dir=data_dir,
                    )

    def test_download_single_source_log_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            src_ht = MediaSource(
                platform="hearthis",
                url="https://hearthis.at/dj/mix/",
                label="HearThis",
                downloadable=True,
            )
            with patch.object(
                downloader,
                "_try_hearthis_direct",
                return_value=(dl_dir / "x.mp3", src_ht.url, ""),
            ):
                p, plat, _ = downloader._download_single_source(
                    source=src_ht,
                    dl_dir=dl_dir,
                    safe_id="s1",
                    yt_dlp_base=["yt-dlp"],
                    plugins_dir=dl_dir,
                    has_plugins_dir=False,
                    allow_large_mtproto=False,
                    youtube_cookies_path=None,
                    mixcloud_cookies_path=None,
                    proxy_url="",
                    on_stage=None,
                )
                self.assertEqual(plat, "hearthis")
                self.assertIsNotNone(p)

            src_bbc = MediaSource(
                platform="bbc",
                url="https://www.bbc.co.uk/programmes/m001abcd",
                label="BBC",
                downloadable=True,
            )
            with (
                patch.object(
                    downloader, "_run_yt_dlp_strategies", return_value=(None, "403")
                ),
                patch.object(
                    downloader, "_try_bbc_fallback", return_value=(dl_dir / "b.m4a", "")
                ),
            ):
                p, plat, _ = downloader._download_single_source(
                    source=src_bbc,
                    dl_dir=dl_dir,
                    safe_id="s2",
                    yt_dlp_base=["yt-dlp"],
                    plugins_dir=dl_dir,
                    has_plugins_dir=False,
                    allow_large_mtproto=False,
                    youtube_cookies_path=None,
                    mixcloud_cookies_path=None,
                    proxy_url="",
                    on_stage=None,
                )
                self.assertEqual(plat, "bbc")
                self.assertIsNotNone(p)

            # Log target helper branches
            with self.assertLogs("audioPipeline", level="INFO") as logs_ctx:
                downloader._log_download_target(
                    source=src_bbc,
                    yt_target=src_bbc.url,
                    is_youtube=False,
                    is_mixcloud=False,
                    is_bbc=True,
                    yt_ck=None,
                    mc_ck=None,
                    bbc_pid="m001abcd",
                    eff_proxy="",
                )
                downloader._log_download_target(
                    source=src_ht,
                    yt_target=src_ht.url,
                    is_youtube=False,
                    is_mixcloud=True,
                    is_bbc=False,
                    yt_ck=None,
                    mc_ck="/tmp/mc.txt",
                    bbc_pid=None,
                    eff_proxy="http://p:8080",
                )
                downloader._log_download_target(
                    source=src_ht,
                    yt_target=src_ht.url,
                    is_youtube=False,
                    is_mixcloud=False,
                    is_bbc=False,
                    yt_ck=None,
                    mc_ck=None,
                    bbc_pid=None,
                    eff_proxy="",
                )
            joined = "\n".join(logs_ctx.output)
            self.assertIn("m001abcd", joined)
            self.assertIn("mixcloud", joined.lower())
            self.assertEqual(len(logs_ctx.output), 3)


if __name__ == "__main__":
    unittest.main()
