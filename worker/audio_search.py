"""Expanded multi-platform audio search beyond 1001Tracklists pages.

Searches HearThis.at, Mixcloud, Apple Podcasts, SoundCloud, and YouTube
and ranks candidates by title/performer similarity, date match, and duration.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
import urllib.request
from typing import Any

from .audio_pipeline import BROWSER_USER_AGENT, find_yt_dlp_cmd, validate_external_media_url
from .models import MediaSource

_STOP_WORDS = {
    "the",
    "and",
    "with",
    "feat",
    "ft",
    "presents",
    "present",
    "live",
    "radio",
    "show",
    "episode",
    "ep",
    "mix",
    "set",
    "dj",
    "podcast",
    "official",
    "audio",
    "full",
    "bbc",
    "free",
    "download",
}


def _tokenize(text: str) -> set[str]:
    lower = (text or "").lower()
    tokens = re.findall(r"[a-z0-9а-яё]{2,}", lower)
    return {t for t in tokens if t not in _STOP_WORDS}


def parse_duration_text_to_seconds(raw: str | int | float | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    parts = s.split(":")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return int(parts[0]) * 60 + int(parts[1])
    return None


def _dedupe_words(text: str) -> str:
    tokens = text.split()
    out: list[str] = []
    # Remove immediate repeated single words or repeated 2-word phrases (e.g. "Addictive Sounds Addictive Sounds Podcast")
    i = 0
    while i < len(tokens):
        if i + 3 < len(tokens) and [t.lower() for t in tokens[i : i + 2]] == [t.lower() for t in tokens[i + 2 : i + 4]]:
            i += 2
            continue
        if out and out[-1].lower() == tokens[i].lower():
            i += 1
            continue
        out.append(tokens[i])
        i += 1
    return " ".join(out)


def build_search_query(performer: str, title: str, date: str = "") -> str:
    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    clean_perf = re.sub(r"\s+", " ", (performer or "")).strip()
    if clean_perf and clean_perf.lower() not in clean_title.lower():
        base = f"{clean_perf} {clean_title}"
    else:
        base = clean_title or clean_perf
    # Remove ISO dates (2026-12-18) that make strict Mixcloud/HearThis search return 0 results
    base = re.sub(r"\b20\d{2}-\d{2}-\d{2}\b", " ", base)
    if date:
        base = base.replace(date.strip(), " ")
    base = re.sub(r"\s*@\s*", " ", base)
    base = re.sub(r"[()\[\]|,;:–—/]+", " ", base)
    base = re.sub(r"\s+-\s+", " ", base)
    base = re.sub(r"\s+", " ", base).strip()
    base = _dedupe_words(base)
    if date and len(base) < 60:
        year_m = re.search(r"(20\d{2})", date)
        if year_m and year_m.group(1) not in base:
            base = f"{base} {year_m.group(1)}"
    return base[:120].strip()


def build_mixcloud_query_variants(performer: str, title: str, date: str = "") -> list[str]:
    variants: list[str] = []

    def add(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", (q or "")).strip()
        if cleaned and cleaned.lower() not in {v.lower() for v in variants}:
            variants.append(cleaned)

    primary = build_search_query(performer, title, date)
    add(primary)

    # Without parenthetical subtitle, e.g. "Addictive Sounds Podcast 856"
    no_parens = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    add(build_search_query(performer, no_parens, date))

    # Compact: performer/show prefix + episode number (if present)
    ep_match = re.search(r"\b(\d{2,4})\b", re.sub(r"\b20\d{2}\b", "", no_parens))
    if ep_match:
        ep = ep_match.group(1)
        perf_part = re.sub(r"[()\[\]|,;:–—/\-]+", " ", performer or "").strip()
        if perf_part:
            add(f"{perf_part} {ep}")
    return variants[:3]


def score_audio_candidate(
    query: str,
    candidate_title: str,
    *,
    performer: str = "",
    uploader: str = "",
    candidate_duration_s: int | None = None,
    target_duration_s: int | None = None,
    target_date: str = "",
) -> float:
    q_tokens = _tokenize(query)
    if not q_tokens:
        return 0.0
    c_tokens = _tokenize(f"{candidate_title} {uploader}")
    if not c_tokens:
        return 0.0

    overlap = len(q_tokens & c_tokens) / len(q_tokens)
    score = overlap * 70.0

    if performer:
        p_tokens = _tokenize(performer)
        if p_tokens and (p_tokens & c_tokens):
            score += 12.0 * (len(p_tokens & c_tokens) / len(p_tokens))

    if target_date:
        year_m = re.search(r"(20\d{2})", target_date)
        if year_m and year_m.group(1) in candidate_title:
            score += 8.0
        if target_date in candidate_title:
            score += 10.0

    if candidate_duration_s is not None and candidate_duration_s > 0:
        if target_duration_s and target_duration_s >= 900:
            ratio = min(candidate_duration_s, target_duration_s) / max(candidate_duration_s, target_duration_s)
            if ratio >= 0.85:
                score += 18.0
            elif ratio >= 0.65:
                score += 10.0
            elif candidate_duration_s < 600:
                score -= 25.0
        else:
            # DJ sets are usually >= 20 minutes; penalize short single tracks
            if candidate_duration_s >= 1500:
                score += 12.0
            elif candidate_duration_s < 600:
                score -= 20.0

    return round(score, 2)


def _fetch_json(url: str, timeout_s: float = 12.0, proxy_url: str = "") -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "application/json",
        },
    )
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if proxy_url
        else urllib.request.build_opener()
    )
    with opener.open(req, timeout=timeout_s) as resp:
        if resp.status < 200 or resp.status >= 300:
            return None
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _search_hearthis(query: str, timeout_s: float = 10.0) -> list[dict[str, Any]]:
    encoded = urllib.parse.quote_plus(query)
    url = f"https://api-v2.hearthis.at/search/?t={encoded}&count=6"
    try:
        data = _fetch_json(url, timeout_s=timeout_s)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    results: list[dict[str, Any]] = []
    for item in data[:6]:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("permalink_url") or item.get("uri") or "").strip()
        if not raw_url:
            continue
        user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
        results.append(
            {
                "platform": "hearthis",
                "label": "HearThis.at",
                "url": raw_url,
                "title": str(item.get("title") or "").strip(),
                "uploader": str(user_obj.get("username") or "").strip(),
                "durationSeconds": parse_duration_text_to_seconds(item.get("duration")),
            }
        )
    return results


def _search_mixcloud(
    query: str,
    timeout_s: float = 10.0,
    proxy_url: str = "",
    *,
    performer: str = "",
    title: str = "",
    date: str = "",
) -> list[dict[str, Any]]:
    queries = build_mixcloud_query_variants(performer, title, date) if title else [query]
    if query and query.lower() not in {q.lower() for q in queries}:
        queries.insert(0, query)
    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for q in queries[:3]:
        encoded = urllib.parse.quote_plus(q)
        url = f"https://api.mixcloud.com/search/?q={encoded}&type=cloudcast&limit=10"
        try:
            data = _fetch_json(url, timeout_s=timeout_s, proxy_url=proxy_url)
        except Exception as exc:
            print(f"[audio_search] mixcloud search error for {q!r}: {exc}")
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
            user_obj = item.get("user") if isinstance(item.get("user"), dict) else {}
            results.append(
                {
                    "platform": "mixcloud",
                    "label": "Mixcloud",
                    "url": raw_url,
                    "title": str(item.get("name") or "").strip(),
                    "uploader": str(user_obj.get("name") or "").strip(),
                    "durationSeconds": parse_duration_text_to_seconds(item.get("audio_length")),
                }
            )
        if len(results) >= 6:
            break
    return results


def _search_apple_podcasts(query: str, timeout_s: float = 10.0) -> list[dict[str, Any]]:
    encoded = urllib.parse.quote_plus(query)
    url = f"https://itunes.apple.com/search?media=podcast&entity=podcastEpisode&limit=6&term={encoded}"
    try:
        data = _fetch_json(url, timeout_s=timeout_s)
    except Exception:
        return []
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    results: list[dict[str, Any]] = []
    for item in rows[:6]:
        if not isinstance(item, dict):
            continue
        # Prefer direct episode audio URL if exposed, else Apple Podcasts track page
        raw_url = str(item.get("episodeUrl") or item.get("trackViewUrl") or "").strip()
        if not raw_url:
            continue
        dur_ms = item.get("trackTimeMillis")
        dur_s = int(dur_ms / 1000) if isinstance(dur_ms, (int, float)) and dur_ms > 0 else None
        is_direct_audio = bool(item.get("episodeUrl"))
        results.append(
            {
                "platform": "direct" if is_direct_audio else "apple",
                "label": "Apple Podcasts (MP3)" if is_direct_audio else "Apple Podcasts",
                "url": raw_url,
                "title": str(item.get("trackName") or "").strip(),
                "uploader": str(item.get("collectionName") or item.get("artistName") or "").strip(),
                "durationSeconds": dur_s,
            }
        )
    return results


def _search_ytdlp(
    search_spec: str,
    platform: str,
    label: str,
    timeout_s: int = 25,
    proxy_url: str = "",
) -> list[dict[str, Any]]:
    cmd = [
        *find_yt_dlp_cmd(),
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--quiet",
    ]
    if proxy_url and platform == "youtube":
        cmd.extend(["--proxy", proxy_url])
    cmd.append(search_spec)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
    except Exception:
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    results: list[dict[str, Any]] = []
    for entry in entries[:6]:
        if not isinstance(entry, dict):
            continue
        raw_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
        if not raw_url:
            continue
        if platform == "youtube" and not raw_url.startswith("http"):
            raw_url = f"https://www.youtube.com/watch?v={raw_url}"
        results.append(
            {
                "platform": platform,
                "label": label,
                "url": raw_url,
                "title": str(entry.get("title") or "").strip(),
                "uploader": str(entry.get("uploader") or entry.get("channel") or "").strip(),
                "durationSeconds": parse_duration_text_to_seconds(entry.get("duration")),
            }
        )
    return results


def search_audio_candidates(
    *,
    title: str,
    performer: str = "",
    date: str = "",
    duration: str = "",
    proxy_url: str = "",
    min_score: float = 35.0,
    max_results: int = 8,
    include_ytdlp_search: bool = True,
) -> list[dict[str, Any]]:
    query = build_search_query(performer, title, date)
    if not query:
        return []
    target_dur = parse_duration_text_to_seconds(duration)

    raw_candidates: list[dict[str, Any]] = []
    raw_candidates.extend(_search_hearthis(query))
    raw_candidates.extend(
        _search_mixcloud(
            query,
            proxy_url=proxy_url,
            performer=performer,
            title=title,
            date=date,
        )
    )
    raw_candidates.extend(_search_apple_podcasts(query))
    if include_ytdlp_search:
        raw_candidates.extend(_search_ytdlp(f"scsearch5:{query}", "soundcloud", "SoundCloud"))
        raw_candidates.extend(_search_ytdlp(f"ytsearch5:{query}", "youtube", "YouTube", proxy_url=proxy_url))

    seen_urls: set[str] = set()
    scored: list[dict[str, Any]] = []
    for cand in raw_candidates:
        raw_url = str(cand.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            safe_url = validate_external_media_url(raw_url)
        except ValueError:
            continue
        if safe_url in seen_urls:
            continue
        seen_urls.add(safe_url)
        sc = score_audio_candidate(
            query,
            str(cand.get("title") or ""),
            performer=performer,
            uploader=str(cand.get("uploader") or ""),
            candidate_duration_s=cand.get("durationSeconds"),
            target_duration_s=target_dur,
            target_date=date,
        )
        if sc < min_score:
            continue
        scored.append(
            {
                "platform": cand["platform"],
                "label": f"{cand['label']} (поиск)",
                "url": safe_url,
                "title": cand.get("title") or "",
                "uploader": cand.get("uploader") or "",
                "durationSeconds": cand.get("durationSeconds"),
                "score": sc,
            }
        )

    platform_bonus = {
        "soundcloud": 4.0,
        "hearthis": 3.0,
        "direct": 2.5,
        "apple": 2.0,
        "mixcloud": 1.0,
        "youtube": 0.0,
    }
    scored.sort(
        key=lambda c: (c["score"] + platform_bonus.get(c["platform"], 0.0), c["score"]),
        reverse=True,
    )
    return scored[:max_results]


def search_external_media_sources(
    *,
    title: str,
    performer: str = "",
    date: str = "",
    duration: str = "",
    proxy_url: str = "",
    existing_urls: set[str] | None = None,
    min_score: float = 40.0,
    max_results: int = 5,
) -> list[MediaSource]:
    existing = existing_urls or set()
    candidates = search_audio_candidates(
        title=title,
        performer=performer,
        date=date,
        duration=duration,
        proxy_url=proxy_url,
        min_score=min_score,
        max_results=max_results * 2,
    )
    out: list[MediaSource] = []
    for c in candidates:
        if c["url"] in existing:
            continue
        out.append(
            MediaSource(
                platform=str(c["platform"]),
                url=str(c["url"]),
                label=str(c["label"]),
                downloadable=True,
            )
        )
        if len(out) >= max_results:
            break
    return out
