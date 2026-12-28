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

    def test_rejects_wrong_episode_wrong_performer_and_truncated_mix(self) -> None:
        # 1. Same radio show, wrong episode number (225 vs 228)
        q_ep = build_search_query("Alex Iovita", "Late Night Therapy 228", "2026-12-27")
        wrong_ep = score_audio_candidate(
            q_ep,
            "Alex Iovita - Late Night Therapy 225 (2026)",
            performer="Alex Iovita",
            candidate_duration_s=3600,
            target_duration_s=3630,
            target_date="2026-12-27",
        )
        right_ep = score_audio_candidate(
            q_ep,
            "Alex Iovita - Late Night Therapy 228",
            performer="Alex Iovita",
            candidate_duration_s=3630,
            target_duration_s=3630,
            target_date="2026-12-27",
        )
        self.assertLess(wrong_ep, 55.0)
        self.assertGreater(right_ep, 80.0)

        # 2. Same festival/stage, different DJ (missing performer Dean Turnley)
        q_dj = build_search_query(
            "Dean Turnley", "@ neonGARDEN, EDC Thailand", "2026-12-20"
        )
        wrong_dj = score_audio_candidate(
            q_dj,
            "Other DJ @ neonGARDEN, EDC Thailand 2026",
            performer="Dean Turnley",
            uploader="Festival Channel",
            candidate_duration_s=1900,
            target_duration_s=1900,
            target_date="2026-12-20",
        )
        self.assertLess(wrong_dj, 55.0)

        # 3. Same artist/title, half-length mix (30 min vs 60 min target)
        q_dur = build_search_query("Sub Focus", "Sub Culture 2026 (DJ Mix)", "2026-12-26")
        half_mix = score_audio_candidate(
            q_dur,
            "Sub Focus - Sub Culture 2026 (DJ Mix)",
            performer="Sub Focus",
            candidate_duration_s=1800,
            target_duration_s=3600,
            target_date="2026-12-26",
        )
        full_mix = score_audio_candidate(
            q_dur,
            "Sub Focus - Sub Culture 2026 (DJ Mix)",
            performer="Sub Focus",
            candidate_duration_s=3580,
            target_duration_s=3600,
            target_date="2026-12-26",
        )
        self.assertLess(half_mix, 55.0)
        self.assertGreater(full_mix, 90.0)

        # 4. Various Artists festival set extracts DJ name before '@'
        va_provider = _FakeProvider(
            [
                {
                    "platform": "hearthis",
                    "label": "HearThis.at",
                    "url": "https://hearthis.at/random/circuitdreams-edc-china-2026/",
                    "title": "Random DJ @ circuitDREAMS, EDC China 2026",
                    "uploader": "Random Channel",
                    "durationSeconds": 2695,
                },
                {
                    "platform": "youtube",
                    "label": "YouTube",
                    "url": "https://www.youtube.com/watch?v=sk123456789",
                    "title": "Sullivan King @ circuitDREAMS, EDC China 2026",
                    "uploader": "EDC China",
                    "durationSeconds": 2700,
                },
            ]
        )
        va_hits = search_external_media_sources(
            title="Sullivan King @ circuitDREAMS, EDC China",
            performer="Various Artists",
            date="2026-12-27",
            providers=[va_provider],
        )
        self.assertEqual(len(va_hits), 1)
        self.assertIn("sk123456789", va_hits[0].url)


if __name__ == "__main__":
    unittest.main()
