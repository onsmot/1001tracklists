"""Concrete polymorphic implementations of :class:`AudioSearchProvider`."""

from __future__ import annotations

import json
import logging
import subprocess
import urllib.parse
from typing import Any

from backend.core import redact_secrets

from .base import (
    AudioSearchProvider,
    SearchContext,
    build_mixcloud_query_variants,
    fetch_json,
    parse_duration_text_to_seconds,
)

logger = logging.getLogger("audio_search")


def _find_yt_dlp() -> list[str]:
    from ..download import find_yt_dlp_cmd

    return find_yt_dlp_cmd()


class HearThisProvider(AudioSearchProvider):
    """Search DJ mixes via the public HearThis.at v2 JSON API."""

    platform = "hearthis"
    label = "HearThis.at"
    platform_bonus = 3.0

    def __init__(self, timeout_s: float = 10.0) -> None:
        self.timeout_s = timeout_s

    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        """Query HearThis.at search endpoint and normalize up to 6 results."""
        url = f"https://api-v2.hearthis.at/search/?t={urllib.parse.quote_plus(ctx.query)}&count=6"
        try:
            data = fetch_json(url, timeout_s=self.timeout_s)
        except Exception as exc:
            logger.warning("hearthis search error for %r: %s", ctx.query, exc)
            return []
        if not isinstance(data, list):
            return []
        out: list[dict[str, Any]] = []
        for item in data[:6]:
            if not isinstance(item, dict):
                continue
            raw_url = str(item.get("permalink_url") or item.get("uri") or "").strip()
            if not raw_url:
                continue
            user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
            out.append(
                {
                    "platform": self.platform,
                    "label": self.label,
                    "url": raw_url,
                    "title": str(item.get("title") or "").strip(),
                    "uploader": str(user_obj.get("username") or "").strip(),
                    "durationSeconds": parse_duration_text_to_seconds(
                        item.get("duration")
                    ),
                }
            )
        return out


class MixcloudProvider(AudioSearchProvider):
    """Search Mixcloud cloudcasts using ordered fallback query variants."""

    platform = "mixcloud"
    label = "Mixcloud"
    platform_bonus = 1.0

    def __init__(self, timeout_s: float = 10.0) -> None:
        self.timeout_s = timeout_s

    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        """Query Mixcloud cloudcast search across up to 3 progressively shorter queries."""
        queries = (
            build_mixcloud_query_variants(ctx.performer, ctx.title, ctx.date)
            if ctx.title
            else [ctx.query]
        )
        if ctx.query and ctx.query.lower() not in {q.lower() for q in queries}:
            queries.insert(0, ctx.query)

        results: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for q in queries[:3]:
            url = f"https://api.mixcloud.com/search/?q={urllib.parse.quote_plus(q)}&type=cloudcast&limit=10"
            try:
                data = fetch_json(
                    url, timeout_s=self.timeout_s, proxy_url=ctx.proxy_url
                )
            except Exception as exc:
                logger.warning("mixcloud search error for %r: %s", q, exc)
                continue
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                continue
            for item in rows[:10]:
                if not isinstance(item, dict):
                    continue
                raw_url = str(item.get("url") or "").strip()
                if not raw_url or raw_url in seen_urls:
                    continue
                seen_urls.add(raw_url)
                user_obj = (
                    item.get("user") if isinstance(item.get("user"), dict) else {}
                )
                results.append(
                    {
                        "platform": self.platform,
                        "label": self.label,
                        "url": raw_url,
                        "title": str(item.get("name") or "").strip(),
                        "uploader": str(user_obj.get("name") or "").strip(),
                        "durationSeconds": parse_duration_text_to_seconds(
                            item.get("audio_length")
                        ),
                    }
                )
            if len(results) >= 6:
                break
        return results


class ApplePodcastsProvider(AudioSearchProvider):
    """Search radio-show episodes via the public iTunes / Apple Podcasts Search API."""

    platform = "apple"
    label = "Apple Podcasts"
    platform_bonus = 2.0

    def __init__(self, timeout_s: float = 10.0) -> None:
        self.timeout_s = timeout_s

    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        """Query Apple Podcasts episodes, preferring direct MP3 enclosure URLs."""
        url = f"https://itunes.apple.com/search?media=podcast&entity=podcastEpisode&limit=6&term={urllib.parse.quote_plus(ctx.query)}"
        try:
            data = fetch_json(url, timeout_s=self.timeout_s)
        except Exception as exc:
            logger.warning("apple podcasts search error for %r: %s", ctx.query, exc)
            return []
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for item in rows[:6]:
            if not isinstance(item, dict):
                continue
            raw_url = str(
                item.get("episodeUrl") or item.get("trackViewUrl") or ""
            ).strip()
            if not raw_url:
                continue
            dur_ms = item.get("trackTimeMillis")
            dur_s = (
                int(dur_ms / 1000)
                if isinstance(dur_ms, (int, float)) and dur_ms > 0
                else None
            )
            is_direct = bool(item.get("episodeUrl"))
            out.append(
                {
                    "platform": "direct" if is_direct else "apple",
                    "label": "Apple Podcasts (MP3)" if is_direct else "Apple Podcasts",
                    "url": raw_url,
                    "title": str(item.get("trackName") or "").strip(),
                    "uploader": str(
                        item.get("collectionName") or item.get("artistName") or ""
                    ).strip(),
                    "durationSeconds": dur_s,
                }
            )
        return out


class YtDlpSearchProvider(AudioSearchProvider):
    """Reusable ``yt-dlp`` search provider parameterized by extractor prefix.

    Used polymorphically for both SoundCloud (``scsearch5:``) and YouTube
    (``ytsearch5:``) without duplicating subprocess logic.
    """

    uses_ytdlp = True

    def __init__(
        self,
        *,
        platform: str,
        label: str,
        search_prefix: str,
        platform_bonus: float = 0.0,
        use_proxy: bool = False,
        timeout_s: int = 25,
    ) -> None:
        self.platform = platform
        self.label = label
        self.search_prefix = search_prefix
        self.platform_bonus = platform_bonus
        self.use_proxy = use_proxy
        self.timeout_s = timeout_s

    def search(self, ctx: SearchContext) -> list[dict[str, Any]]:
        """Execute ``yt-dlp --flat-playlist`` search and normalize up to 6 entries."""
        cmd = [
            *_find_yt_dlp(),
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            "--quiet",
        ]
        if self.use_proxy and ctx.proxy_url:
            cmd.extend(["--proxy", ctx.proxy_url])
        cmd.append(f"{self.search_prefix}:{ctx.query}")
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout_s, check=False
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                stderr_tail = (getattr(proc, "stderr", None) or "").strip().splitlines()
                if proc.returncode != 0:
                    logger.warning(
                        "%s search exited with code %s for %r: %s",
                        self.platform,
                        proc.returncode,
                        ctx.query,
                        redact_secrets(stderr_tail[-1]) if stderr_tail else "no stderr",
                    )
                return []
            data = json.loads(proc.stdout)
        except Exception as exc:
            logger.warning(
                "%s search error for %r: %s",
                self.platform,
                ctx.query,
                redact_secrets(str(exc)),
            )
            return []
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        out: list[dict[str, Any]] = []
        for entry in entries[:6]:
            if not isinstance(entry, dict):
                continue
            raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
            if not raw_url:
                continue
            if self.platform == "youtube" and not raw_url.startswith("http"):
                raw_url = f"https://www.youtube.com/watch?v={raw_url}"
            out.append(
                {
                    "platform": self.platform,
                    "label": self.label,
                    "url": raw_url,
                    "title": str(entry.get("title") or "").strip(),
                    "uploader": str(
                        entry.get("uploader") or entry.get("channel") or ""
                    ).strip(),
                    "durationSeconds": parse_duration_text_to_seconds(
                        entry.get("duration")
                    ),
                }
            )
        return out
