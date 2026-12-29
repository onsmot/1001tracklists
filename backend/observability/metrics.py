"""Loopback-only Prometheus exposition metrics for SetCast (zero extra dependencies)."""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Protocol

from backend.core import parse_iso_timestamp, telemetry_snapshot

logger = logging.getLogger("observability.metrics")


class _MetricsState(Protocol):
    store: Any
    scraper: Any
    worker_running: bool

_PROCESS_START_UNIX = time.time()
_PROXY_PROBE_LOCK = threading.Lock()
_PROXY_PROBE_CACHE: dict[str, tuple[float, int]] = {}
_PROXY_PROBE_TTL_S = 45.0
_PROXY_PROBE_TIMEOUT_S = 2.0


def _check_proxy_reachable(
    proxy_url: str,
    *,
    ttl_s: float = _PROXY_PROBE_TTL_S,
    timeout_s: float = _PROXY_PROBE_TIMEOUT_S,
) -> int:
    """Return ``1`` when the proxy host:port accepts a TCP connection, else ``0``.

    Results are cached for *ttl_s* seconds and no traffic is sent to 1001Tracklists.
    """
    cleaned = (proxy_url or "").strip()
    if not cleaned:
        return 0
    now = time.monotonic()
    with _PROXY_PROBE_LOCK:
        cached = _PROXY_PROBE_CACHE.get(cleaned)
        if cached is not None and (now - cached[0]) < ttl_s:
            return cached[1]
    reachable = 0
    try:
        parts = urllib.parse.urlsplit(cleaned)
        host = parts.hostname or ""
        if host:
            scheme = (parts.scheme or "http").lower()
            default_port = (
                1080
                if scheme.startswith("socks")
                else (443 if scheme == "https" else 80)
            )
            port = parts.port or default_port
            with socket.create_connection((host, port), timeout=timeout_s):
                reachable = 1
    except OSError:
        reachable = 0
    with _PROXY_PROBE_LOCK:
        _PROXY_PROBE_CACHE[cleaned] = (now, reachable)
    return reachable


def is_loopback_client(client_ip: str, forwarded_for: str = "") -> bool:
    """Allow scraping only directly from localhost (never through a public reverse proxy)."""
    if (forwarded_for or "").strip():
        return False
    ip = (client_ip or "").strip().lower()
    return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def _prom_label(value: str) -> str:
    return (
        (value or "unknown").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")
    )


def _parse_proc_status_rss(status_path: Path) -> tuple[int, int]:
    """Return ``(ppid, rss_bytes)`` from a Linux ``/proc/<pid>/status`` file."""
    ppid = 0
    rss_bytes = 0
    try:
        for line in status_path.read_text(
            encoding="utf-8", errors="ignore"
        ).splitlines():
            if line.startswith("PPid:"):
                ppid = int(line.split(":", 1)[1].strip() or "0")
            elif line.startswith("VmRSS:"):
                parts = line.split(":", 1)[1].strip().split()
                if parts:
                    rss_bytes = int(parts[0]) * 1024
    except (OSError, ValueError):
        return 0, 0
    return ppid, rss_bytes


def _read_process_memory_bytes() -> tuple[int, int]:
    """Return ``(self_rss_bytes, child_tree_rss_bytes)`` using ``/proc`` on Linux."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0, 0
    my_pid = os.getpid()
    _, self_rss = _parse_proc_status_rss(proc_root / str(my_pid) / "status")
    children_map: dict[int, list[int]] = {}
    rss_map: dict[int, int] = {}
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            ppid, rss = _parse_proc_status_rss(entry / "status")
            if pid != my_pid and ppid > 0:
                children_map.setdefault(ppid, []).append(pid)
                rss_map[pid] = rss
    except OSError:
        return self_rss, 0

    total_child_rss = 0
    stack = list(children_map.get(my_pid, []))
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total_child_rss += rss_map.get(pid, 0)
        stack.extend(children_map.get(pid, []))
    return self_rss, total_child_rss


_EXPENSIVE_CACHE_TTL_S = 15.0
_EXPENSIVE_CACHE_LOCK = threading.Lock()
_CACHE_LOCK_TS = 0.0
_CACHED_RSS: tuple[int, int] = (0, 0)
_CACHED_DOWNLOADS_BYTES = 0
_CACHED_DOWNLOADS_DIR = ""


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _file_size_bytes(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _measure_storage_bytes(
    data_dir: Path,
    *,
    youtube_cookies_path: Path | None = None,
    mixcloud_cookies_path: Path | None = None,
    cached_downloads_bytes: int | None = None,
) -> dict[str, int]:
    yt_path = youtube_cookies_path or (data_dir / "youtube-cookies.txt")
    mc_path = mixcloud_cookies_path or (data_dir / "mixcloud-cookies.txt")
    downloads_bytes = (
        cached_downloads_bytes
        if cached_downloads_bytes is not None
        else _dir_size_bytes(data_dir / "downloads")
    )
    return {
        "db": _file_size_bytes(data_dir / "setcast.db"),
        "wal": _file_size_bytes(data_dir / "setcast.db-wal")
        + _file_size_bytes(data_dir / "setcast.db-shm"),
        "downloads": downloads_bytes,
        "cookies": _file_size_bytes(yt_path) + _file_size_bytes(mc_path),
    }


def _read_cached_rss_and_downloads(data_dir: Path) -> tuple[tuple[int, int], int]:
    global _CACHE_LOCK_TS, _CACHED_RSS, _CACHED_DOWNLOADS_BYTES, _CACHED_DOWNLOADS_DIR
    dir_key = str(data_dir)
    with _EXPENSIVE_CACHE_LOCK:
        now = time.monotonic()
        if (
            _CACHE_LOCK_TS > 0
            and _CACHED_DOWNLOADS_DIR == dir_key
            and (now - _CACHE_LOCK_TS) < _EXPENSIVE_CACHE_TTL_S
        ):
            return _CACHED_RSS, _CACHED_DOWNLOADS_BYTES
        rss = _read_process_memory_bytes()
        dl_bytes = _dir_size_bytes(data_dir / "downloads")
        _CACHED_RSS = rss
        _CACHED_DOWNLOADS_BYTES = dl_bytes
        _CACHED_DOWNLOADS_DIR = dir_key
        _CACHE_LOCK_TS = now
        return rss, dl_bytes


def _read_db_health_snapshot(state: _MetricsState) -> tuple[float, float]:
    """Return ``(forwards_last_seen_ts, job_head_age_s)``."""
    now_s = time.time()
    forwards_last_seen = 0.0
    job_head_age_s = 0.0
    try:
        row = state.store.fetch_one(
            "SELECT MAX(created_at) AS max_ts FROM telegram_forwards"
        )
        if row and row["max_ts"]:
            forwards_last_seen = float(row["max_ts"])
    except Exception as exc:
        logger.warning("Failed to query telegram_forwards health metric: %s", exc)
        forwards_last_seen = 0.0
    try:
        row = state.store.fetch_one(
            """
            SELECT MIN(created_at) AS oldest
            FROM jobs
            WHERE status IN ('discovered', 'ready', 'queued')
            """
        )
        if row and row["oldest"]:
            oldest_ts = parse_iso_timestamp(str(row["oldest"]))
            if oldest_ts > 0:
                job_head_age_s = max(0.0, now_s - oldest_ts)
    except Exception as exc:
        logger.warning("Failed to query jobs head age metric: %s", exc)
        job_head_age_s = 0.0
    return forwards_last_seen, job_head_age_s


def _compute_history_metrics(store: Any) -> dict[str, Any]:
    if hasattr(store, "history_metrics_snapshot"):
        return store.history_metrics_snapshot()
    history = store.load_history()
    platform_counts: dict[str, int] = {}
    cue_counts: dict[str, int] = {
        "complete": 0,
        "partial": 0,
        "missing": 0,
        "manual": 0,
    }
    audio_bytes = 0
    missing_audio = 0
    missing_target = 0
    max_pub_ts = 0.0
    for rec in history:
        has_audio = bool(rec.file_size_bytes > 0 or rec.telegram_audio_message_id)
        if not has_audio:
            missing_audio += 1
        if (rec.track_count or len(rec.tracks or [])) > 0 and not rec.telegram_tracklist_target:
            missing_target += 1
        plat = (rec.source_platform or "direct").strip().lower() or "direct"
        platform_counts[plat] = platform_counts.get(plat, 0) + 1
        audio_bytes += max(0, int(rec.file_size_bytes or 0))
        raw_cue = (rec.cue_status or "").strip().lower()
        cue_st = "missing" if (not raw_cue or raw_cue == "none") else raw_cue
        cue_counts[cue_st] = cue_counts.get(cue_st, 0) + 1
        if rec.published_at:
            ts = parse_iso_timestamp(str(rec.published_at))
            if ts > max_pub_ts:
                max_pub_ts = ts
    return {
        "total": len(history),
        "audio_bytes": audio_bytes,
        "missing_audio": missing_audio,
        "missing_target": missing_target,
        "platform_counts": platform_counts,
        "cue_counts": cue_counts,
        "last_publish_ts": max_pub_ts,
    }


def _append_metric(
    lines: list[str],
    name: str,
    help_text: str,
    metric_type: str,
    samples: list[str],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")
    lines.extend(samples)


def _collect_metrics_snapshot(state: _MetricsState) -> dict[str, Any]:
    qstats = state.store.queue_stats()
    hist_snap = _compute_history_metrics(state.store)
    tracked = state.store.get_tracked_releases()
    proxy_url = (state.scraper.proxy_url or "").strip()
    proxy_configured = 1 if proxy_url else 0
    (self_rss, child_rss), dl_bytes = _read_cached_rss_and_downloads(
        state.store.data_dir
    )
    storage = _measure_storage_bytes(
        state.store.data_dir,
        youtube_cookies_path=getattr(state.store, "youtube_cookies_path", None),
        mixcloud_cookies_path=getattr(state.store, "mixcloud_cookies_path", None),
        cached_downloads_bytes=dl_bytes,
    )
    forwards_last_seen, job_head_age_s = _read_db_health_snapshot(state)
    snap = telemetry_snapshot()
    return {
        "qstats": qstats,
        "hist_snap": hist_snap,
        "tracked": tracked,
        "gha_cd": int(state.store.get_enrich_cooldown_remaining_seconds(source="gha")),
        "local_cd": int(
            state.store.get_enrich_cooldown_remaining_seconds(source="local")
        ),
        "scraper_cd": int(state.scraper.rate_limit_remaining_seconds()),
        "proxy_configured": proxy_configured,
        "proxy_reachable": _check_proxy_reachable(proxy_url) if proxy_configured else 0,
        "worker_running": 1 if state.worker_running else 0,
        "self_rss": self_rss,
        "child_rss": child_rss,
        "storage": storage,
        "scraper_snap": state.scraper.metrics_snapshot(),
        "forwards_last_seen": forwards_last_seen,
        "job_head_age_s": job_head_age_s,
        "telemetry": snap,
        "last_publish_ts": max(
            snap["last_publish_ts"], float(hist_snap["last_publish_ts"])
        ),
    }


def render_prometheus_metrics(state: _MetricsState) -> str:
    """Render live SetCast queue, Telegram, audio, storage, process, and scraper metrics."""
    ctx = _collect_metrics_snapshot(state)
    qstats = ctx["qstats"]
    hist_snap = ctx["hist_snap"]
    tracked = ctx["tracked"]
    storage = ctx["storage"]
    scraper_snap = ctx["scraper_snap"]
    snap = ctx["telemetry"]

    tracked_missing_audio = sum(1 for r in tracked if not r.has_audio)
    tracked_missing_timecodes = sum(1 for r in tracked if not r.has_timecodes)
    tracked_missing_both = sum(
        1 for r in tracked if not r.has_audio and not r.has_timecodes
    )

    lines: list[str] = []
    scalar_gauges = [
        ("setcast_up", "Whether the SetCast HTTP API process is responding.", "1"),
        (
            "setcast_worker_running",
            "Whether the Publisher loop thread is active.",
            str(ctx["worker_running"]),
        ),
        (
            "setcast_proxy_configured",
            "Whether a scraper proxy URL is currently active.",
            str(ctx["proxy_configured"]),
        ),
        (
            "setcast_proxy_reachable",
            "Whether the configured scraper proxy accepts TCP connections (cached 45s).",
            str(ctx["proxy_reachable"]),
        ),
        (
            "setcast_process_start_time_seconds",
            "Start time of the SetCast process since unix epoch in seconds.",
            f"{_PROCESS_START_UNIX:.3f}",
        ),
        (
            "setcast_process_resident_memory_bytes",
            "Resident memory size (RSS) of the main SetCast Python process.",
            str(ctx["self_rss"]),
        ),
        (
            "setcast_process_children_resident_memory_bytes",
            "Resident memory size (RSS) of SetCast child processes (Camoufox, ffmpeg, yt-dlp).",
            str(ctx["child_rss"]),
        ),
    ]
    for name, help_text, value in scalar_gauges:
        _append_metric(lines, name, help_text, "gauge", [f"{name} {value}"])

    _append_metric(
        lines,
        "setcast_storage_bytes",
        "SetCast data directory disk usage in bytes by category.",
        "gauge",
        [
            f'setcast_storage_bytes{{kind="{k}"}} {storage[k]}'
            for k in ("db", "wal", "downloads", "cookies")
        ],
    )
    _append_metric(
        lines,
        "setcast_queue_jobs",
        "Number of jobs in the SQLite queue by stage.",
        "gauge",
        [
            f'setcast_queue_jobs{{status="{st}"}} {int(qstats.get(st, 0))}'
            for st in ("discovered", "ready", "pending", "active", "completed", "failed")
        ],
    )

    history_gauges = [
        (
            "setcast_job_head_age_seconds",
            "Age in seconds of the oldest waiting job in the queue.",
            f"{ctx['job_head_age_s']:.1f}",
        ),
        (
            "setcast_last_publish_timestamp_seconds",
            "Unix timestamp of the most recent completed publication.",
            f"{ctx['last_publish_ts']:.0f}",
        ),
        (
            "setcast_history_total",
            "Total published records stored in history.",
            str(int(hist_snap["total"])),
        ),
        (
            "setcast_history_audio_bytes_total",
            "Total size of audio files across published history in bytes.",
            str(int(hist_snap["audio_bytes"])),
        ),
        (
            "setcast_history_missing_audio",
            "Number of published history records currently missing attached audio.",
            str(int(hist_snap["missing_audio"])),
        ),
        (
            "setcast_history_missing_target",
            "Number of published records with tracks but no telegramTracklistTarget.",
            str(int(hist_snap["missing_target"])),
        ),
    ]
    for name, help_text, value in history_gauges:
        _append_metric(lines, name, help_text, "gauge", [f"{name} {value}"])

    _append_metric(
        lines,
        "setcast_history_by_platform",
        "Published sets count grouped by audio source platform.",
        "gauge",
        [
            f'setcast_history_by_platform{{platform="{_prom_label(plat)}"}} {count}'
            for plat, count in sorted(hist_snap["platform_counts"].items())
        ],
    )
    _append_metric(
        lines,
        "setcast_history_cue_status",
        "Published sets count grouped by timecode completeness status.",
        "gauge",
        [
            f'setcast_history_cue_status{{status="{_prom_label(cue_st)}"}} {count}'
            for cue_st, count in sorted(hist_snap["cue_counts"].items())
        ],
    )

    for name, help_text, value in [
        (
            "setcast_tracked_releases_total",
            "Releases currently tracked for follow-up audio or timecodes.",
            len(tracked),
        ),
        (
            "setcast_tracked_missing_audio",
            "Tracked releases awaiting audio attachment.",
            tracked_missing_audio,
        ),
        (
            "setcast_tracked_missing_timecodes",
            "Tracked releases awaiting tracklist timecodes.",
            tracked_missing_timecodes,
        ),
        (
            "setcast_tracked_missing_both",
            "Tracked releases missing both audio and timecodes.",
            tracked_missing_both,
        ),
    ]:
        _append_metric(lines, name, help_text, "gauge", [f"{name} {value}"])

    tracked_checks = snap["tracked_checks"]
    _append_metric(
        lines,
        "setcast_tracked_check_total",
        "Tracked release refresh outcomes.",
        "counter",
        [
            f'setcast_tracked_check_total{{outcome="{_prom_label(outcome)}"}} {cnt}'
            for outcome, cnt in sorted(tracked_checks.items())
        ]
        if tracked_checks
        else [
            f'setcast_tracked_check_total{{outcome="{o}"}} 0'
            for o in ("updated", "resolved", "skipped", "rate_limited", "error")
        ],
    )

    _append_metric(
        lines,
        "setcast_telegram_webhook_pending_updates",
        "Pending updates reported by Telegram getWebhookInfo.",
        "gauge",
        [f"setcast_telegram_webhook_pending_updates {snap['telegram_webhook_pending']}"],
    )
    _append_metric(
        lines,
        "setcast_telegram_forward_saved_total",
        "Automatic channel-to-discussion forwards saved.",
        "counter",
        [f"setcast_telegram_forward_saved_total {snap['telegram_forward_saved']}"],
    )
    _append_metric(
        lines,
        "setcast_telegram_forwards_last_seen_timestamp_seconds",
        "Unix timestamp of the latest saved automatic forward.",
        "gauge",
        [f"setcast_telegram_forwards_last_seen_timestamp_seconds {ctx['forwards_last_seen']:.0f}"],
    )
    _append_metric(
        lines,
        "setcast_telegram_forward_timeout_total",
        "Timeouts waiting for Telegram automatic forward mapping.",
        "counter",
        [f"setcast_telegram_forward_timeout_total {snap['telegram_forward_timeouts']}"],
    )
    if snap["telegram_webhook_ok"] is not None:
        _append_metric(
            lines,
            "setcast_telegram_webhook_ok",
            "Whether Telegram webhook URL matches the expected public URL.",
            "gauge",
            [f"setcast_telegram_webhook_ok {snap['telegram_webhook_ok']}"],
        )

    tg_comment_dropped = snap["telegram_comment_dropped"]
    _append_metric(
        lines,
        "setcast_telegram_comment_dropped_total",
        "Tracklist comments skipped or failed by reason.",
        "counter",
        [
            f'setcast_telegram_comment_dropped_total{{reason="{_prom_label(reason)}"}} {cnt}'
            for reason, cnt in sorted(tg_comment_dropped.items())
        ]
        if tg_comment_dropped
        else [
            f'setcast_telegram_comment_dropped_total{{reason="{r}"}} 0'
            for r in ("no_linked_chat", "no_forward_id", "api_error")
        ],
    )

    tg_requests = snap["telegram_requests"]
    _append_metric(
        lines,
        "setcast_telegram_requests_total",
        "Telegram Bot API calls by method and outcome.",
        "counter",
        [
            f'setcast_telegram_requests_total{{method="{_prom_label(m)}",outcome="{_prom_label(o)}"}} {c}'
            for (m, o), c in sorted(tg_requests.items())
        ]
        if tg_requests
        else ['setcast_telegram_requests_total{method="getMe",outcome="ok"} 0'],
    )

    audio_downloads = snap["audio_downloads"]
    _append_metric(
        lines,
        "setcast_audio_download_total",
        "Audio download attempts grouped by platform and outcome.",
        "counter",
        [
            f'setcast_audio_download_total{{platform="{_prom_label(p)}",outcome="{_prom_label(o)}"}} {c}'
            for (p, o), c in sorted(audio_downloads.items())
        ]
        if audio_downloads
        else ['setcast_audio_download_total{platform="unknown",outcome="ok"} 0'],
    )
    _append_metric(
        lines,
        "setcast_audio_fallback_no_audio_total",
        "Posts published without audio after download failure.",
        "counter",
        [f"setcast_audio_fallback_no_audio_total {snap['audio_no_audio_fallbacks']}"],
    )

    http_requests = snap["http_requests"]
    _append_metric(
        lines,
        "setcast_http_requests_total",
        "HTTP requests served grouped by route group and status code.",
        "counter",
        [
            f'setcast_http_requests_total{{route_group="{_prom_label(g)}",status="{_prom_label(s)}"}} {c}'
            for (g, s), c in sorted(http_requests.items())
        ]
        if http_requests
        else ['setcast_http_requests_total{route_group="other",status="200"} 0'],
    )
    _append_metric(
        lines,
        "setcast_alerts_delivery_failed_total",
        "Failed Grafana alert deliveries to Telegram admin chats.",
        "counter",
        [f"setcast_alerts_delivery_failed_total {snap['alerts_delivery_failed']}"],
    )
    _append_metric(
        lines,
        "setcast_enrich_cooldown_seconds",
        "Remaining global enricher anti-bot cooldown seconds.",
        "gauge",
        [
            f'setcast_enrich_cooldown_seconds{{source="gha"}} {ctx["gha_cd"]}',
            f'setcast_enrich_cooldown_seconds{{source="local"}} {ctx["local_cd"]}',
        ],
    )
    _append_metric(
        lines,
        "setcast_scraper_cooldown_seconds",
        "Remaining in-process scraper rate-limit cooldown seconds.",
        "gauge",
        [f"setcast_scraper_cooldown_seconds {ctx['scraper_cd']}"],
    )

    req_counts = scraper_snap.get("requests") or {}
    _append_metric(
        lines,
        "setcast_scraper_requests_total",
        "Total 1001Tracklists HTTP attempts by route and outcome.",
        "counter",
        [
            f'setcast_scraper_requests_total{{role="{_prom_label(r)}",route="{_prom_label(rt)}",outcome="{_prom_label(o)}"}} {c}'
            for (r, rt, o), c in sorted(req_counts.items())
        ]
        if req_counts
        else ['setcast_scraper_requests_total{role="enricher",route="proxy",outcome="ok"} 0'],
    )

    camoufox_counts = scraper_snap.get("camoufox") or {}
    _append_metric(
        lines,
        "setcast_camoufox_total",
        "Total Camoufox browser fallback attempts by role and outcome.",
        "counter",
        [
            f'setcast_camoufox_total{{role="{_prom_label(r)}",outcome="{_prom_label(o)}"}} {c}'
            for (r, o), c in sorted(camoufox_counts.items())
        ]
        if camoufox_counts
        else [
            f'setcast_camoufox_total{{role="enricher",outcome="{o}"}} 0'
            for o in ("resolved", "blocked", "overuse", "error")
        ],
    )

    lines.append("")
    return "\n".join(lines)

