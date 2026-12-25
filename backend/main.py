"""Main VPS entrypoint for SetCast: SQLite WAL (single source of truth), HTTP API,
Telegram webhook, strict Publisher thread, and Collector/Enricher scheduler."""

from __future__ import annotations

import logging
import random
import signal
import threading
import time
from pathlib import Path

from backend.api import SetCastServerState, create_http_server
from backend.core import configure_logging, env_int, env_str, utc_now_iso
from backend.core import parse_iso_timestamp as _parse_iso_ts
from backend.modules.catalog import ScraperClient
from backend.modules.delivery import telegram_request
from backend.modules.pipeline import (
    JobRunner,
    get_gha_dispatch_config,
    trigger_gha_collector,
    trigger_gha_enricher,
)
from backend.storage import LocalStore

logger = logging.getLogger("main")

_ENRICHER_BASE_WAIT_RANGE_S = (60.0, 90.0)
_ENRICHER_JITTER_RANGE_S = (15.0, 45.0)
_TRACKED_SKIP_LOG_INTERVAL_S = 900.0


def _enricher_wait_seconds() -> float:
    """Return calm pacing delay (60-90s base + 15-45s random jitter)."""
    return random.uniform(*_ENRICHER_BASE_WAIT_RANGE_S) + random.uniform(
        *_ENRICHER_JITTER_RANGE_S
    )


def _auto_register_webhook(state: SetCastServerState) -> None:
    base = state.public_base_url.rstrip("/")
    if not base.startswith("https://"):
        return
    token, _ = state.store.get_telegram_credentials()
    if not token:
        return
    webhook_url = f"{base}/webhook/telegram"
    body: dict[str, object] = {
        "url": webhook_url,
        "allowed_updates": ["message", "channel_post"],
    }
    if state.webhook_secret:
        body["secret_token"] = state.webhook_secret
    try:
        telegram_request(token, "setWebhook", body, timeout_s=15.0)
        logger.info("Registered Telegram webhook -> %s", webhook_url)
    except Exception as exc:
        logger.warning("Webhook registration skipped/warning: %s", exc)


_WEBHOOK_CHECK_INTERVAL_S = 900.0


def _ensure_webhook_registered(state: SetCastServerState) -> bool:
    """Verify the active Telegram webhook URL and re-register if cleared or mismatched."""
    base = state.public_base_url.rstrip("/")
    if not base.startswith("https://"):
        return False
    token, _ = state.store.get_telegram_credentials()
    if not token:
        return False
    expected_url = f"{base}/webhook/telegram"
    from backend.core import set_telegram_webhook_health

    try:
        info = telegram_request(token, "getWebhookInfo", {}, timeout_s=15.0)
    except Exception as exc:
        logger.warning("Webhook watchdog getWebhookInfo failed: %s", exc)
        set_telegram_webhook_health(False, 0)
        return False
    current_url = str((info or {}).get("url") or "").strip()
    pending_updates = int((info or {}).get("pending_update_count") or 0)
    if current_url == expected_url:
        set_telegram_webhook_health(True, pending_updates)
        return False
    set_telegram_webhook_health(False, pending_updates)
    logger.warning(
        "Telegram webhook URL mismatch (got=%r, expected=%r, pending=%d) — re-registering",
        current_url,
        expected_url,
        pending_updates,
    )
    _auto_register_webhook(state)
    return True


def _publisher_loop(state: SetCastServerState, stop_event: threading.Event) -> None:
    """Worker 3 (Publisher): strictly drains the head ``ready`` job in ``queue_order ASC``."""
    state.worker_running = True
    last_tracked_check = 0.0
    last_tracked_skip_log = 0.0
    last_webhook_check = 0.0
    logger.info("Publisher thread started (strict queue_order ASC, head-of-line)")
    while not stop_event.is_set():
        try:
            now_mono = time.monotonic()
            if (now_mono - last_webhook_check) >= _WEBHOOK_CHECK_INTERVAL_S:
                last_webhook_check = now_mono
                try:
                    _ensure_webhook_registered(state)
                except Exception as exc:
                    logger.warning("Webhook watchdog warning: %s", exc)

            did_work = state.runner.run_next_job()
            if did_work:
                stop_event.wait(6.0)
                continue

            # Periodically check tracked releases missing audio or timecodes.
            # In external mode, VPS NEVER hits 1001Tracklists directly (GHA refreshes tracked pages).
            settings = state.store.get_settings()
            effective_mode = state.effective_enrich_mode()
            tracked_interval_s = (
                max(10, int(settings.tracked_interval_minutes or 20)) * 60
            )
            has_runnable_head = (
                state.store.get_next_runnable_job(strict_head_of_line=True) is not None
            )
            if (
                not has_runnable_head
                and settings.tracked_enabled
                and settings.tracked_max_per_run > 0
                and (time.time() - last_tracked_check) >= tracked_interval_s
            ):
                skip_reason = ""
                if effective_mode != "external":
                    discovered_count = int(
                        state.store.queue_stats().get("discovered", 0)
                    )
                    if discovered_count > 0:
                        skip_reason = f"discovered={discovered_count}"
                    elif state.scraper.rate_limit_remaining_seconds() > 0:
                        rem_m = max(
                            1,
                            (int(state.scraper.rate_limit_remaining_seconds()) + 59)
                            // 60,
                        )
                        skip_reason = f"scraper_cooldown~{rem_m}m"
                    elif state.scraper.had_recent_anti_bot(3600.0):
                        skip_reason = "recent_anti_bot_1h"
                if skip_reason:
                    if (
                        last_tracked_skip_log == 0.0
                        or (now_mono - last_tracked_skip_log)
                        >= _TRACKED_SKIP_LOG_INTERVAL_S
                    ):
                        last_tracked_skip_log = now_mono
                        logger.info(
                            "Deferring Tracked check (%s) to avoid 1001Tracklists overuse",
                            skip_reason,
                        )
                else:
                    last_tracked_check = time.time()
                    last_tracked_skip_log = 0.0
                    try:
                        state.runner.run_tracked_releases_check_once(
                            allow_remote_scrape=(effective_mode != "external"),
                            limit=settings.tracked_max_per_run,
                            min_age_seconds=max(
                                1, int(settings.tracked_min_age_hours or 6)
                            )
                            * 3600,
                            should_stop=lambda: (
                                stop_event.is_set()
                                or state.store.get_next_runnable_job(
                                    strict_head_of_line=True
                                )
                                is not None
                            ),
                            wait_fn=stop_event.wait,
                        )
                    except Exception as exc:
                        logger.warning("Tracked releases check warning: %s", exc)
        except Exception as exc:
            logger.exception("Unexpected publisher loop error: %s", exc)

        state.wake_event.wait(timeout=10.0)
        state.wake_event.clear()

    state.worker_running = False
    logger.info("Publisher thread stopped")


def _collector_enricher_loop(
    state: SetCastServerState, stop_event: threading.Event
) -> None:
    """Workers 1+2: either triggers stateless GitHub Actions or runs locally on VPS.

    Modes (``ENRICH_MODE``):
      - ``external``: VPS never hits 1001Tracklists; optionally dispatches GHA via API.
      - ``hybrid``: prefers dispatching GHA when configured, otherwise runs locally.
      - ``local`` (default): runs Last Added Collector + calm sequential Enricher on VPS.
    """
    last_collector_dispatch = 0.0
    last_enricher_dispatch = 0.0
    logger.info(
        "Collector/Enricher thread started (mode=%s)", state.effective_enrich_mode()
    )
    while not stop_event.is_set():
        try:
            settings = state.store.get_settings()
            mode = state.effective_enrich_mode()
            q_stats = state.store.queue_stats()
            auto_state = state.store.get_auto_poll_state()
            last_ts = _parse_iso_ts(auto_state.last_poll_at)
            interval_s = max(5, int(settings.auto_poll_interval_minutes or 30)) * 60
            enrich_interval_s = max(5, int(settings.enrich_interval_minutes or 30)) * 60
            max_enq = max(
                1,
                min(
                    100, int(settings.collector_max_enqueue or state.max_per_run or 100)
                ),
            )
            max_enr = max(1, min(20, int(settings.enrich_max_per_run or 10)))
            max_trk = (
                max(0, min(10, int(settings.tracked_max_per_run)))
                if settings.tracked_enabled
                else 0
            )
            poll_due = (
                settings.auto_poll_enabled and (time.time() - last_ts) >= interval_s
            )
            gha_ready = get_gha_dispatch_config() is not None

            if mode in ("external", "hybrid") and gha_ready:
                now_m = time.time()
                dispatched_any = False
                gha_cooldown_rem = state.store.get_enrich_cooldown_remaining_seconds(
                    source="gha"
                )
                if poll_due and (now_m - last_collector_dispatch) >= 5 * 60:
                    last_collector_dispatch = now_m
                    if trigger_gha_collector():
                        auto_state.last_poll_at = utc_now_iso()
                        state.store.save_auto_poll_state(auto_state)
                        logger.info(
                            "Dispatched Worker 1 (GitHub Actions Collector, live max_enqueue=%s)",
                            max_enq,
                        )
                        dispatched_any = True
                has_gha_discovered = state.store.has_eligible_discovered_job(
                    include_local_preferred=False,
                    max_ahead=settings.enrich_max_ahead,
                )
                enrich_for_discovered = (
                    has_gha_discovered
                    and (now_m - last_enricher_dispatch) >= enrich_interval_s
                )
                enrich_for_tracked = (
                    settings.tracked_enabled
                    and max_trk > 0
                    and (now_m - last_enricher_dispatch) >= enrich_interval_s
                )
                if (
                    enrich_for_discovered or enrich_for_tracked
                ) and gha_cooldown_rem <= 0:
                    last_enricher_dispatch = now_m
                    if trigger_gha_enricher():
                        logger.info(
                            "Dispatched Worker 2 (GitHub Actions Enricher, live max=%s, tracked=%s)",
                            max_enr,
                            max_trk,
                        )
                        dispatched_any = True
                elif (
                    enrich_for_discovered or enrich_for_tracked
                ) and gha_cooldown_rem > 0:
                    logger.info(
                        "Skipping GHA enricher dispatch: global cooldown active (%ss left)",
                        gha_cooldown_rem,
                    )

                if (
                    mode == "hybrid"
                    and state.store.has_local_preferred_discovered_job()
                ):
                    if state.runner.enrich_next_discovered_job(prefer_local_only=True):
                        state.wake_event.set()
                        stop_event.wait(_enricher_wait_seconds())
                        continue

                if dispatched_any or mode == "external":
                    stop_event.wait(30.0)
                    continue

            if mode == "external":
                # Pure external ingest mode: wait passively for GHA pushes to /api/internal/*
                stop_event.wait(30.0)
                continue

            # Local Collector (Worker 1) — homepage Last Added only, no RSS mixing
            if (
                poll_due
                and state.scraper.rate_limit_remaining_seconds() <= 0
                and int(q_stats.get("pending", 0)) < max(3, min(30, max_enq))
            ):
                logger.info(
                    "Starting local Last Added collector (max_enqueue=%s)", max_enq
                )
                try:
                    res = state.runner.run_auto_poll_once(max_enqueue=max_enq)
                    auto_state.last_poll_at = utc_now_iso()
                    auto_state.last_poll_result = {
                        "scanned": int(res["scanned"]),
                        "enqueued": int(res["enqueued"]),
                    }
                    state.store.save_auto_poll_state(auto_state)
                    if res["enqueued"] > 0:
                        state.wake_event.set()
                except Exception as exc:
                    logger.warning("Collector error: %s", exc)
                    auto_state.last_poll_at = utc_now_iso()
                    state.store.save_auto_poll_state(auto_state)

            # Local Enricher (Worker 2) — calm pacing, independent of Publisher downloads
            if state.runner.enrich_next_discovered_job():
                state.wake_event.set()
                stop_event.wait(_enricher_wait_seconds())
                continue
        except Exception as exc:
            logger.exception("Unexpected collector/enricher error: %s", exc)

        stop_event.wait(20.0)

    logger.info("Collector/Enricher thread stopped")


def main() -> int:
    configure_logging()
    host = env_str("HOST", "0.0.0.0")
    port = env_int("PORT", 8000, lo=1, hi=65535)
    data_dir = Path(env_str("DATA_DIR", "/app/data"))
    dist_dir = Path(env_str("DIST_DIR", "/app/dist"))
    if not dist_dir.exists():
        dist_dir = Path.cwd() / "dist"
    max_per_run = env_int("MAX_PER_RUN", 8, lo=1, hi=30)

    proxy_url = env_str("TRACKLISTS_PROXY_URL")
    admin_secret = env_str("ADMIN_SECRET")
    ingest_secret = env_str("INGEST_SECRET")
    raw_mode = env_str("ENRICH_MODE", "local").lower()
    enrich_mode = raw_mode if raw_mode in ("local", "external", "hybrid") else "local"
    webhook_secret = env_str("TELEGRAM_WEBHOOK_SECRET")
    allowed_origin = env_str("ALLOWED_ORIGIN")
    public_base_url = env_str("PUBLIC_BASE_URL")
    admin_chat_id = env_str("TELEGRAM_ADMIN_CHAT_ID")

    store = LocalStore(data_dir=data_dir)
    requeued = store.requeue_interrupted_jobs()
    if requeued:
        logger.info("Requeued %s interrupted job(s) from previous run", requeued)

    boot_settings = store.get_settings()
    effective_proxy = boot_settings.scraper_proxy_url or proxy_url
    scraper = ScraperClient(proxy_url=effective_proxy)
    runner = JobRunner(store=store, scraper=scraper)
    wake_event = threading.Event()
    stop_event = threading.Event()

    state = SetCastServerState(
        store=store,
        scraper=scraper,
        runner=runner,
        dist_dir=dist_dir,
        wake_event=wake_event,
        admin_secret=admin_secret,
        ingest_secret=ingest_secret,
        enrich_mode=enrich_mode,
        env_proxy_url=proxy_url,
        webhook_secret=webhook_secret,
        allowed_origin=allowed_origin,
        public_base_url=public_base_url,
        admin_chat_id=admin_chat_id,
        max_per_run=max_per_run,
    )

    if not state.is_auth_configured():
        logger.warning(
            "ADMIN_SECRET not set — first visit to the web UI will prompt to create an admin password."
        )

    _auto_register_webhook(state)

    server = create_http_server(host, port, state)

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s, shutting down...", signum)
        stop_event.set()
        wake_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    pub_thread = threading.Thread(
        target=_publisher_loop,
        args=(state, stop_event),
        name="setcast-publisher",
        daemon=True,
    )
    enrich_thread = threading.Thread(
        target=_collector_enricher_loop,
        args=(state, stop_event),
        name="setcast-enricher",
        daemon=True,
    )
    pub_thread.start()
    enrich_thread.start()

    logger.info(
        "SetCast listening on http://%s:%s (data=%s, dist=%s, enrich_mode=%s)",
        host,
        port,
        data_dir,
        dist_dir,
        state.effective_enrich_mode(),
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        wake_event.set()
        server.server_close()
        pub_thread.join(timeout=5.0)
        enrich_thread.join(timeout=5.0)
        store.close()
        logger.info("Shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
