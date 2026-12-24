"""Loopback-only Prometheus exposition metrics for SetCast (zero extra dependencies)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.api import SetCastServerState

_PROCESS_START_UNIX = time.time()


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


def _measure_storage_bytes(data_dir: Path) -> dict[str, int]:
    return {
        "db": _file_size_bytes(data_dir / "setcast.db"),
        "wal": _file_size_bytes(data_dir / "setcast.db-wal")
        + _file_size_bytes(data_dir / "setcast.db-shm"),
        "downloads": _dir_size_bytes(data_dir / "downloads"),
        "cookies": (
            _file_size_bytes(data_dir / "youtube_cookies.txt")
            + _file_size_bytes(data_dir / "mixcloud_cookies.txt")
        ),
    }


def render_prometheus_metrics(state: SetCastServerState) -> str:
    """Render live SetCast queue, audio/timecode, storage, process, and scraper metrics."""
    qstats = state.store.queue_stats()
    history = state.store.load_history()
    tracked = state.store.get_tracked_releases()
    gha_cd = state.store.get_enrich_cooldown_remaining_seconds(source="gha")
    local_cd = state.store.get_enrich_cooldown_remaining_seconds(source="local")
    scraper_cd = state.scraper.rate_limit_remaining_seconds()
    proxy_configured = 1 if (state.scraper.proxy_url or "").strip() else 0
    worker_running = 1 if state.worker_running else 0
    self_rss, child_rss = _read_process_memory_bytes()
    storage = _measure_storage_bytes(state.store.data_dir)
    scraper_snap = state.scraper.metrics_snapshot()

    platform_counts: dict[str, int] = {}
    cue_counts: dict[str, int] = {
        "complete": 0,
        "partial": 0,
        "missing": 0,
        "manual": 0,
    }
    history_audio_bytes = 0
    history_missing_audio = 0

    for rec in history:
        has_audio = bool(rec.file_size_bytes > 0 or rec.telegram_audio_message_id)
        if not has_audio:
            history_missing_audio += 1
        plat = (
            rec.source_platform or ("none" if not has_audio else "direct")
        ).strip().lower() or "direct"
        platform_counts[plat] = platform_counts.get(plat, 0) + 1
        history_audio_bytes += max(0, int(rec.file_size_bytes or 0))
        cue_st = (rec.cue_status or "missing").strip().lower()
        cue_counts[cue_st] = cue_counts.get(cue_st, 0) + 1

    tracked_missing_audio = sum(1 for r in tracked if not r.has_audio)
    tracked_missing_timecodes = sum(1 for r in tracked if not r.has_timecodes)
    tracked_missing_both = sum(
        1 for r in tracked if not r.has_audio and not r.has_timecodes
    )

    lines = [
        "# HELP setcast_up Whether the SetCast HTTP API process is responding.",
        "# TYPE setcast_up gauge",
        "setcast_up 1",
        "# HELP setcast_worker_running Whether the Publisher loop thread is active.",
        "# TYPE setcast_worker_running gauge",
        f"setcast_worker_running {worker_running}",
        "# HELP setcast_proxy_configured Whether a scraper proxy URL is currently active.",
        "# TYPE setcast_proxy_configured gauge",
        f"setcast_proxy_configured {proxy_configured}",
        "# HELP setcast_process_start_time_seconds Start time of the SetCast process since unix epoch in seconds.",
        "# TYPE setcast_process_start_time_seconds gauge",
        f"setcast_process_start_time_seconds {_PROCESS_START_UNIX:.3f}",
        "# HELP setcast_process_resident_memory_bytes Resident memory size (RSS) of the main SetCast Python process.",
        "# TYPE setcast_process_resident_memory_bytes gauge",
        f"setcast_process_resident_memory_bytes {self_rss}",
        "# HELP setcast_process_children_resident_memory_bytes Resident memory size (RSS) of SetCast child processes (Camoufox, ffmpeg, yt-dlp).",
        "# TYPE setcast_process_children_resident_memory_bytes gauge",
        f"setcast_process_children_resident_memory_bytes {child_rss}",
        "# HELP setcast_storage_bytes SetCast data directory disk usage in bytes by category.",
        "# TYPE setcast_storage_bytes gauge",
        f'setcast_storage_bytes{{kind="db"}} {storage["db"]}',
        f'setcast_storage_bytes{{kind="wal"}} {storage["wal"]}',
        f'setcast_storage_bytes{{kind="downloads"}} {storage["downloads"]}',
        f'setcast_storage_bytes{{kind="cookies"}} {storage["cookies"]}',
        "# HELP setcast_queue_jobs Number of jobs in the SQLite queue by stage.",
        "# TYPE setcast_queue_jobs gauge",
        f'setcast_queue_jobs{{status="discovered"}} {int(qstats.get("discovered", 0))}',
        f'setcast_queue_jobs{{status="ready"}} {int(qstats.get("ready", 0))}',
        f'setcast_queue_jobs{{status="pending"}} {int(qstats.get("pending", 0))}',
        f'setcast_queue_jobs{{status="active"}} {int(qstats.get("active", 0))}',
        f'setcast_queue_jobs{{status="completed"}} {int(qstats.get("completed", 0))}',
        f'setcast_queue_jobs{{status="failed"}} {int(qstats.get("failed", 0))}',
        "# HELP setcast_history_total Total published records stored in history.",
        "# TYPE setcast_history_total gauge",
        f"setcast_history_total {len(history)}",
        "# HELP setcast_history_audio_bytes_total Total size of audio files across published history in bytes.",
        "# TYPE setcast_history_audio_bytes_total gauge",
        f"setcast_history_audio_bytes_total {history_audio_bytes}",
        "# HELP setcast_history_missing_audio Number of published history records currently missing attached audio.",
        "# TYPE setcast_history_missing_audio gauge",
        f"setcast_history_missing_audio {history_missing_audio}",
        "# HELP setcast_history_by_platform Published sets count grouped by audio source platform.",
        "# TYPE setcast_history_by_platform gauge",
    ]
    for plat, count in sorted(platform_counts.items()):
        lines.append(
            f'setcast_history_by_platform{{platform="{_prom_label(plat)}"}} {count}'
        )

    lines.extend(
        [
            "# HELP setcast_history_cue_status Published sets count grouped by timecode completeness status.",
            "# TYPE setcast_history_cue_status gauge",
        ]
    )
    for cue_st, count in sorted(cue_counts.items()):
        lines.append(
            f'setcast_history_cue_status{{status="{_prom_label(cue_st)}"}} {count}'
        )

    lines.extend(
        [
            "# HELP setcast_tracked_releases_total Releases currently tracked for follow-up audio or timecodes.",
            "# TYPE setcast_tracked_releases_total gauge",
            f"setcast_tracked_releases_total {len(tracked)}",
            "# HELP setcast_tracked_missing_audio Tracked releases awaiting audio attachment.",
            "# TYPE setcast_tracked_missing_audio gauge",
            f"setcast_tracked_missing_audio {tracked_missing_audio}",
            "# HELP setcast_tracked_missing_timecodes Tracked releases awaiting tracklist timecodes.",
            "# TYPE setcast_tracked_missing_timecodes gauge",
            f"setcast_tracked_missing_timecodes {tracked_missing_timecodes}",
            "# HELP setcast_tracked_missing_both Tracked releases missing both audio and timecodes.",
            "# TYPE setcast_tracked_missing_both gauge",
            f"setcast_tracked_missing_both {tracked_missing_both}",
            "# HELP setcast_enrich_cooldown_seconds Remaining global enricher anti-bot cooldown seconds.",
            "# TYPE setcast_enrich_cooldown_seconds gauge",
            f'setcast_enrich_cooldown_seconds{{source="gha"}} {int(gha_cd)}',
            f'setcast_enrich_cooldown_seconds{{source="local"}} {int(local_cd)}',
            "# HELP setcast_scraper_cooldown_seconds Remaining in-process scraper rate-limit cooldown seconds.",
            "# TYPE setcast_scraper_cooldown_seconds gauge",
            f"setcast_scraper_cooldown_seconds {int(scraper_cd)}",
            "# HELP setcast_scraper_requests_total Total 1001Tracklists HTTP attempts by route and outcome.",
            "# TYPE setcast_scraper_requests_total counter",
        ]
    )
    req_counts = scraper_snap.get("requests") or {}
    if not req_counts:
        lines.append(
            'setcast_scraper_requests_total{role="enricher",route="proxy",outcome="ok"} 0'
        )
    else:
        for (role, route, outcome), cnt in sorted(req_counts.items()):
            lines.append(
                f'setcast_scraper_requests_total{{role="{_prom_label(role)}",route="{_prom_label(route)}",outcome="{_prom_label(outcome)}"}} {cnt}'
            )

    lines.extend(
        [
            "# HELP setcast_camoufox_total Total Camoufox browser fallback attempts by role and outcome.",
            "# TYPE setcast_camoufox_total counter",
        ]
    )
    camoufox_counts = scraper_snap.get("camoufox") or {}
    if not camoufox_counts:
        for outcome in ("resolved", "blocked", "overuse", "error"):
            lines.append(
                f'setcast_camoufox_total{{role="enricher",outcome="{outcome}"}} 0'
            )
    else:
        for (role, outcome), cnt in sorted(camoufox_counts.items()):
            lines.append(
                f'setcast_camoufox_total{{role="{_prom_label(role)}",outcome="{_prom_label(outcome)}"}} {cnt}'
            )

    lines.append("")
    return "\n".join(lines)
