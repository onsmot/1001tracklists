"""CLI entry point for stateless GitHub Actions Workers 1 & 2.

Modes (``--mode``):
    - ``collect`` (Worker 1): fetch 1001Tracklists homepage (``Last Added``) and
      push to ``POST /api/internal/feed/ingest``.
    - ``enrich`` (Worker 2): enrich leased ``discovered`` jobs and refresh stale
      ``tracked_releases``.
    - ``all`` (default): run both ``collect`` and ``enrich`` sequentially.
"""

from __future__ import annotations

import argparse
import logging
from typing import Any

from backend.core import configure_logging, env_str

from ..scraping import ScraperClient
from .client import api_request
from .collect import run_collector
from .enrich import run_enricher

logger = logging.getLogger("ghaCollector")


def _resolve_int_setting(
    remote_cfg: dict[str, Any],
    env_key: str,
    cfg_key: str,
    default: int,
    lo: int,
    hi: int,
) -> int:
    raw_env = env_str(env_key) if env_key else ""
    if raw_env:
        try:
            return max(lo, min(hi, int(raw_env)))
        except ValueError:
            logger.warning("Invalid integer env %s=%r, ignoring", env_key, raw_env)
    if cfg_key in remote_cfg and remote_cfg.get(cfg_key) is not None:
        try:
            return max(lo, min(hi, int(remote_cfg[cfg_key])))
        except (TypeError, ValueError):
            logger.warning(
                "Invalid integer remote config %s=%r, using default=%d",
                cfg_key,
                remote_cfg.get(cfg_key),
                default,
            )
    return default


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Stateless SetCast GitHub Actions collector/enricher"
    )
    parser.add_argument(
        "--mode",
        choices=("collect", "enrich", "all"),
        default="all",
        help="Run Worker 1 (collect), Worker 2 (enrich + tracked), or both (all).",
    )
    args = parser.parse_args(argv)

    base_url = env_str("VPS_BASE_URL").rstrip("/")
    token = env_str("INGEST_SECRET")
    if not base_url.startswith("https://") and not base_url.startswith(
        "http://127.0.0.1"
    ):
        logger.error("VPS_BASE_URL must be an HTTPS URL.")
        return 1
    if not token:
        logger.error("INGEST_SECRET is required.")
        return 1

    remote_cfg: dict[str, Any] = {}
    try:
        remote_cfg = api_request(
            base_url, token, "GET", "/api/internal/config", timeout_s=15.0
        )
        logger.info(
            "Synced live config from VPS: mode=%s, max_enqueue=%s, max_enrich=%s, max_ahead=%s, tracked=%s:%s, cooldown_min=%s",
            remote_cfg.get("enrichMode"),
            remote_cfg.get("collectorMaxEnqueue"),
            remote_cfg.get("enrichMaxPerRun"),
            remote_cfg.get("enrichMaxAhead"),
            remote_cfg.get("trackedEnabled"),
            remote_cfg.get("trackedMaxPerRun"),
            remote_cfg.get("enrichRateLimitCooldownMinutes"),
        )
    except Exception as exc:
        logger.warning(
            "Could not fetch /api/internal/config, using fallback env/defaults: %s", exc
        )

    max_enqueue = _resolve_int_setting(
        remote_cfg, "MAX_ENQUEUE", "collectorMaxEnqueue", 100, 1, 100
    )
    max_enrich = _resolve_int_setting(
        remote_cfg, "MAX_ENRICH", "enrichMaxPerRun", 10, 1, 20
    )
    tracked_enabled = (
        bool(remote_cfg.get("trackedEnabled", True)) if remote_cfg else True
    )
    max_tracked = (
        _resolve_int_setting(remote_cfg, "MAX_TRACKED", "trackedMaxPerRun", 3, 0, 10)
        if tracked_enabled
        else 0
    )
    cooldown_min = _resolve_int_setting(
        remote_cfg, "", "enrichRateLimitCooldownMinutes", 15, 5, 120
    )

    scraper = ScraperClient(proxy_url=env_str("TRACKLISTS_PROXY_URL"))

    if args.mode in ("collect", "all"):
        run_collector(scraper, base_url, token, max_enqueue=max_enqueue)
    if args.mode in ("enrich", "all"):
        run_enricher(
            scraper,
            base_url,
            token,
            max_enrich=max_enrich,
            max_tracked=max_tracked,
            cooldown_seconds=cooldown_min * 60,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
