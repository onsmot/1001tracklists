"""Loopback-only Prometheus exposition metrics for SetCast (zero extra dependencies)."""

from __future__ import annotations

from .state import SetCastServerState


def is_loopback_client(client_ip: str, forwarded_for: str = "") -> bool:
    """Allow scraping only directly from localhost (never through a public reverse proxy)."""
    if (forwarded_for or "").strip():
        return False
    ip = (client_ip or "").strip().lower()
    return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def render_prometheus_metrics(state: SetCastServerState) -> str:
    """Render live SetCast queue, cooldown, and service metrics in Prometheus text format."""
    qstats = state.store.queue_stats()
    history_count = len(state.store.load_history())
    tracked_count = len(state.store.get_tracked_releases())
    gha_cd = state.store.get_enrich_cooldown_remaining_seconds(source="gha")
    local_cd = state.store.get_enrich_cooldown_remaining_seconds(source="local")
    scraper_cd = state.scraper.rate_limit_remaining_seconds()
    proxy_configured = 1 if (state.scraper.proxy_url or "").strip() else 0
    worker_running = 1 if state.worker_running else 0

    pending = int(qstats.get("pending", 0))
    discovered = int(qstats.get("discovered", 0))
    ready = int(qstats.get("ready", 0))
    active = int(qstats.get("active", 0))
    completed = int(qstats.get("completed", 0))
    failed = int(qstats.get("failed", 0))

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
        "# HELP setcast_queue_jobs Number of jobs in the SQLite queue by stage.",
        "# TYPE setcast_queue_jobs gauge",
        f'setcast_queue_jobs{{status="discovered"}} {discovered}',
        f'setcast_queue_jobs{{status="ready"}} {ready}',
        f'setcast_queue_jobs{{status="pending"}} {pending}',
        f'setcast_queue_jobs{{status="active"}} {active}',
        f'setcast_queue_jobs{{status="completed"}} {completed}',
        f'setcast_queue_jobs{{status="failed"}} {failed}',
        "# HELP setcast_history_total Total published records stored in history.",
        "# TYPE setcast_history_total gauge",
        f"setcast_history_total {history_count}",
        "# HELP setcast_tracked_releases_total Releases currently tracked for audio or timecodes.",
        "# TYPE setcast_tracked_releases_total gauge",
        f"setcast_tracked_releases_total {tracked_count}",
        "# HELP setcast_enrich_cooldown_seconds Remaining global enricher anti-bot cooldown seconds.",
        "# TYPE setcast_enrich_cooldown_seconds gauge",
        f'setcast_enrich_cooldown_seconds{{source="gha"}} {int(gha_cd)}',
        f'setcast_enrich_cooldown_seconds{{source="local"}} {int(local_cd)}',
        "# HELP setcast_scraper_cooldown_seconds Remaining in-process scraper rate-limit cooldown seconds.",
        "# TYPE setcast_scraper_cooldown_seconds gauge",
        f"setcast_scraper_cooldown_seconds {int(scraper_cd)}",
        "",
    ]
    return "\n".join(lines)
