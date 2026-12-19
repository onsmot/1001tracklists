"""Main VPS entrypoint for SetCast: runs HTTP API + static frontend + Telegram webhook
alongside a calm sequential SQLite-backed worker and auto-poll scheduler."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .api_server import SetCastServerState, create_http_server
from .job_runner import JobRunner
from .local_store import LocalStore, utc_now_iso
from .scraper import ScraperClient
from .telegram_client import telegram_request


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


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
        print(f"[main] Registered Telegram webhook -> {webhook_url}")
    except Exception as exc:
        print(f"[main] Webhook registration skipped/warning: {exc}")


def _worker_loop(state: SetCastServerState, stop_event: threading.Event) -> None:
    state.worker_running = True
    last_tracked_check = 0.0
    print("[main] Background queue & scheduler thread started")
    while not stop_event.is_set():
        try:
            # 1) Drain queued jobs one by one in strict direct queue_order ASC
            did_work = state.runner.run_next_job()
            if did_work:
                # Calm pacing between downloads/uploads to avoid rate limits
                stop_event.wait(6.0)
                continue

            # 2) Auto-poll 1001Tracklists if enabled, interval elapsed, not rate-limited, and queue is calm
            settings = state.store.get_settings()
            q_stats = state.store.queue_stats()
            if (
                settings.auto_poll_enabled
                and state.scraper.rate_limit_remaining_seconds() <= 0
                and int(q_stats.get("queued", 0)) < max(3, state.max_per_run)
            ):
                auto_state = state.store.get_auto_poll_state()
                last_ts = _parse_iso_ts(auto_state.last_poll_at)
                interval_s = max(5, int(settings.auto_poll_interval_minutes or 30)) * 60
                if (time.time() - last_ts) >= interval_s:
                    print(f"[main] Starting scheduled auto-poll (max_per_run={state.max_per_run})")
                    try:
                        res = state.runner.run_auto_poll_once(max_enqueue=state.max_per_run)
                        auto_state.last_poll_at = utc_now_iso()
                        auto_state.last_poll_result = {
                            "scanned": int(res["scanned"]),
                            "enqueued": int(res["enqueued"]),
                        }
                        state.store.save_auto_poll_state(auto_state)
                        if res["enqueued"] > 0:
                            continue
                    except Exception as exc:
                        print(f"[main] Auto-poll error: {exc}")
                        auto_state.last_poll_at = utc_now_iso()
                        state.store.save_auto_poll_state(auto_state)

            # 3) Periodically check tracked releases missing audio or timecodes
            if (time.time() - last_tracked_check) >= 20 * 60:
                last_tracked_check = time.time()
                try:
                    state.runner.run_tracked_releases_check_once()
                except Exception as exc:
                    print(f"[main] Tracked releases check warning: {exc}")
        except Exception as exc:
            print(f"[main] Unexpected worker loop error: {exc}", file=sys.stderr)

        state.wake_event.wait(timeout=15.0)
        state.wake_event.clear()

    state.worker_running = False
    print("[main] Background worker thread stopped")


def main() -> int:
    host = (os.environ.get("HOST") or "0.0.0.0").strip()
    try:
        port = int(os.environ.get("PORT") or "8000")
    except ValueError:
        port = 8000
    data_dir = Path(os.environ.get("DATA_DIR") or "/app/data")
    dist_dir = Path(os.environ.get("DIST_DIR") or "/app/dist")
    if not dist_dir.exists():
        dist_dir = Path.cwd() / "dist"
    try:
        max_per_run = max(1, min(30, int(os.environ.get("MAX_PER_RUN") or "8")))
    except ValueError:
        max_per_run = 8

    proxy_url = (os.environ.get("TRACKLISTS_PROXY_URL") or "").strip()
    admin_secret = (os.environ.get("ADMIN_SECRET") or "").strip()
    webhook_secret = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    allowed_origin = (os.environ.get("ALLOWED_ORIGIN") or "").strip()
    public_base_url = (os.environ.get("PUBLIC_BASE_URL") or "").strip()
    admin_chat_id = (os.environ.get("TELEGRAM_ADMIN_CHAT_ID") or "").strip()

    store = LocalStore(data_dir=data_dir)
    requeued = store.requeue_interrupted_jobs()
    if requeued:
        print(f"[main] Requeued {requeued} interrupted job(s) from previous run")

    scraper = ScraperClient(proxy_url=proxy_url)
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
        webhook_secret=webhook_secret,
        allowed_origin=allowed_origin,
        public_base_url=public_base_url,
        admin_chat_id=admin_chat_id,
        max_per_run=max_per_run,
    )

    if not state.is_auth_configured():
        print("[main] ADMIN_SECRET not set — first visit to the web UI will prompt to create an admin password.")

    _auto_register_webhook(state)

    server = create_http_server(host, port, state)

    def _handle_signal(signum: int, _frame: object) -> None:
        print(f"[main] Received signal {signum}, shutting down...")
        stop_event.set()
        wake_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    worker_thread = threading.Thread(
        target=_worker_loop, args=(state, stop_event), name="setcast-worker", daemon=True
    )
    worker_thread.start()

    print(f"[main] SetCast listening on http://{host}:{port} (data={data_dir}, dist={dist_dir})")
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        wake_event.set()
        server.server_close()
        worker_thread.join(timeout=5.0)
        store.close()
        print("[main] Shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
