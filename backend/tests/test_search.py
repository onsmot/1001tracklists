"""Unit tests for polymorphic :mod:`backend.modules.audio` providers and ranking engine."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import patch

from backend.modules.audio import (
    DEFAULT_PROVIDERS,
    AudioSearchProvider,
    SearchContext,
    YtDlpSearchProvider,
    build_mixcloud_query_variants,
    build_search_query,
    score_audio_candidate,
    search_audio_candidates,
    search_external_media_sources,
)


class _FakeProvider(AudioSearchProvider):
    """Custom test subclass proving open/closed polymorphism via DI."""

    platform = "mixcloud"
    label = "FakeMixcloud"
    platform_bonus = 1.0

    def __init__(self, rows: list[dict[str, Any]], *, uses_ytdlp: bool = False) -> None:
        self._rows = rows
        self.uses_ytdlp = uses_ytdlp
        self.calls = 0

    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        self.calls += 1
        return list(self._rows)


class SearchPolymorphismTests(unittest.TestCase):
    """Verify AudioSearchProvider ABC, DI injection, scoring, and URL filtering."""

    def test_default_providers_implement_abc_and_reuse_ytdlp_provider(self) -> None:
        """All default providers inherit AudioSearchProvider; SC & YT reuse YtDlpSearchProvider."""
        for provider in DEFAULT_PROVIDERS:
            self.assertIsInstance(provider, AudioSearchProvider)
        ytdlp_providers = [
            p for p in DEFAULT_PROVIDERS if isinstance(p, YtDlpSearchProvider)
        ]
        self.assertEqual(
            {p.platform for p in ytdlp_providers}, {"soundcloud", "youtube"}
        )

    def test_search_engine_dependency_injection_and_url_filtering(self) -> None:
        """Custom providers plug into the engine, respect include_ytdlp, and drop unsafe URLs."""
        http_provider = _FakeProvider(
            [
                {
                    "platform": "mixcloud",
                    "label": "FakeMixcloud",
                    "url": "https://www.mixcloud.com/solomun/pacha-ibiza-2026/",
                    "title": "Solomun - Live Pacha Ibiza 2026",
                    "uploader": "Solomun",
                    "durationSeconds": 7100,
                },
                {
                    "platform": "mixcloud",
                    "label": "FakeMixcloud",
                    "url": "http://127.0.0.1/evil.mp3",
                    "title": "Solomun - Live Pacha Ibiza 2026",
                    "uploader": "Solomun",
                    "durationSeconds": 7100,
                },
            ]
        )
        slow_provider = _FakeProvider(
            [
                {
                    "platform": "youtube",
                    "label": "FakeYT",
                    "url": "https://www.youtube.com/watch?v=abcdefghijk",
                    "title": "Solomun - Live Pacha Ibiza 2026 Full",
                    "uploader": "Solomun",
                    "durationSeconds": 7200,
                }
            ],
            uses_ytdlp=True,
        )

        # include_ytdlp_search=False skips slow_provider
        fast_hits = search_audio_candidates(
            title="Live @ Pacha Ibiza",
            performer="Solomun",
            date="2026-08-10",
            duration="2:00:00",
            min_score=30.0,
            include_ytdlp_search=False,
            providers=[http_provider, slow_provider],
        )
        self.assertEqual(len(fast_hits), 1)
        self.assertEqual(
            fast_hits[0]["url"], "https://www.mixcloud.com/solomun/pacha-ibiza-2026/"
        )
        self.assertEqual(http_provider.calls, 1)
        self.assertEqual(slow_provider.calls, 0)

        # search_external_media_sources respects existing_urls deduplication
        ext = search_external_media_sources(
            title="Live @ Pacha Ibiza",
            performer="Solomun",
            date="2026-08-10",
            duration="2:00:00",
            existing_urls={"https://www.mixcloud.com/solomun/pacha-ibiza-2026/"},
            providers=[http_provider, slow_provider],
        )
        self.assertEqual(len(ext), 1)
        self.assertEqual(ext[0].platform, "youtube")
        self.assertEqual(slow_provider.calls, 1)

    def test_ytdlp_provider_normalizes_youtube_ids_and_passes_proxy(self) -> None:
        """YtDlpSearchProvider converts bare YouTube IDs to watch URLs and applies proxy."""
        provider = YtDlpSearchProvider(
            platform="youtube",
            label="YouTube",
            search_prefix="ytsearch5",
            use_proxy=True,
        )
        fake_stdout = json.dumps(
            {"entries": [{"url": "dQw4w9WgXcQ", "title": "Set", "duration": 3600}]}
        )

        class _Proc:
            returncode = 0
            stdout = fake_stdout

        with (
            patch(
                "backend.modules.audio.search.providers._find_yt_dlp",
                return_value=["yt-dlp"],
            ),
            patch(
                "backend.modules.audio.search.providers.subprocess.run",
                return_value=_Proc(),
            ) as mock_run,
        ):
            hits = provider.search(
                SearchContext(
                    query="dj set", title="Set", proxy_url="http://p.example:8080"
                )
            )
        self.assertEqual(hits[0]["url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        cmd = mock_run.call_args.args[0]
        self.assertIn("--proxy", cmd)
        self.assertIn("http://p.example:8080", cmd)

    def test_build_query_scoring_and_mixcloud_variants(self) -> None:
        """Scoring favors matching duration/date; Mixcloud variants include compact fallback."""
        q = build_search_query("Solomun", "Live @ Pacha Ibiza", "2026-08-10")
        high = score_audio_candidate(
            q,
            "Solomun - Live Pacha Ibiza 2026 Full Set",
            performer="Solomun",
            candidate_duration_s=7100,
            target_duration_s=7200,
            target_date="2026-08-10",
        )
        low = score_audio_candidate(
            q,
            "Random Artist - Short Track",
            performer="Solomun",
            candidate_duration_s=180,
            target_duration_s=7200,
            target_date="2026-08-10",
        )
        self.assertGreater(high, 75.0)
        self.assertLess(low, 10.0)

        variants = build_mixcloud_query_variants(
            "ADDICTIVE SOUNDS",
            "ADDICTIVE SOUNDS - Addictive Sounds Podcast (Best of 2026, Part 1) 856 2026-12-18",
            "2026-12-18",
        )
        self.assertGreaterEqual(len(variants), 2)
        self.assertNotIn("2026-12-18", variants[0])
        self.assertTrue(any("Best of 2026" not in v and "856" in v for v in variants))


if __name__ == "__main__":
    unittest.main()
