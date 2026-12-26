"""Worker 1 (Collector/Intake) and Worker 2 (Enricher) mixin for :class:`JobRunner`."""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from backend.core import PublishJob, TracklistDetails, TracklistSummary, utc_now_iso
from backend.core import iso_after_seconds as _iso_after_seconds
from backend.modules.audio import validate_external_media_url
from backend.modules.catalog import (
    RateLimitError,
    ScraperClient,
    assert_safe_tracklist_url,
)
from backend.modules.delivery import format_network_error
from backend.storage import LocalStore

from .helpers import build_last_added_chronological_batch

logger = logging.getLogger("enricher")


class JobIntakeMixin:
    """Queue CRUD, Last Added feed ingestion, collector dispatch, and Worker 2 enrichment."""

    store: LocalStore
    scraper: ScraperClient

    def get_job(self, job_id: str) -> PublishJob | None:
        return self.store.get_job(job_id)

    def all_jobs(self, limit: int = 100) -> list[PublishJob]:
        return self.store.load_jobs(limit)

    def _update_job(self, job_id: str, **patch: Any) -> PublishJob | None:
        existing = self.store.get_job(job_id)
        if not existing:
            return None
        for k, v in patch.items():
            setattr(existing, k, v)
        existing.updated_at = utc_now_iso()
        self.store.save_job(existing)
        return existing

    def remove_job(self, job_id: str) -> None:
        self.store.delete_job(job_id)

    def retry_job(
        self, job_id: str, *, external_mode: bool = False
    ) -> PublishJob | None:
        job = self.store.get_job(job_id)
        if not job:
            return None
        job.status = "discovered" if external_mode else "queued"
        job.progress_text = (
            "Ожидает парсинга (повторный запуск)..."
            if external_mode
            else "В очереди (повторный запуск)..."
        )
        job.error = None
        job.retry_count = 0
        job.enrich_rate_limit_hits = 0
        job.enrich_prefer_local = False
        job.next_retry_at = None
        job.updated_at = utc_now_iso()
        self.store.save_job(job)
        return job

    def enqueue_publish_job(
        self,
        *,
        tracklist_url: str,
        tracklist_id: str = "",
        title: str = "",
        performer: str = "",
        artwork_url: str = "",
        audio_format: str = "",
        publish_mode: str = "",
        send_to_telegram: bool = True,
        custom_audio_url: str = "",
        custom_artwork_url: str = "",
        is_exclusive: bool = False,
        batch_id: str | None = None,
        queue_order: int | None = None,
        max_retries: int = 2,
        initial_status: str = "queued",
    ) -> PublishJob:
        safe_url = assert_safe_tracklist_url(tracklist_url)
        validated_custom = (
            validate_external_media_url(custom_audio_url.strip())
            if custom_audio_url.strip()
            else None
        )
        clean_custom_art = custom_artwork_url.strip() or None
        settings = self.store.get_settings()

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I) or re.match(
            r"^https?://1001\.tl/([a-z0-9]+)", safe_url, re.I
        )
        canonical_id = tracklist_id or (m_id.group(1) if m_id else "")

        if canonical_id:
            for j in self.store.load_jobs(200):
                if j.tracklist_id == canonical_id and j.status not in (
                    "completed",
                    "failed",
                ):
                    return j

        job_id = f"job_{int(time.time() * 1000)}_{os.urandom(3).hex()}"
        tl_id = canonical_id or job_id
        now = utc_now_iso()
        order_val = (
            queue_order
            if (queue_order is not None and queue_order > 0)
            else self.store.next_queue_order()
        )
        resolved_status = (
            initial_status
            if initial_status in ("discovered", "ready", "queued")
            else "queued"
        )
        if resolved_status == "discovered":
            progress_msg = "Найден в ленте Last Added — ожидает парсинга деталей..."
        elif resolved_status == "ready":
            progress_msg = "Готов к загрузке (детали и ссылки собраны)"
        else:
            progress_msg = "В очереди на обработку..."
        job = PublishJob(
            id=job_id,
            tracklist_id=tl_id,
            tracklist_url=safe_url,
            title=title or "Загрузка метаданных треклиста...",
            performer=performer or "",
            artwork_url=clean_custom_art or artwork_url or "",
            format=audio_format or settings.audio_format,
            publish_mode=publish_mode or settings.publish_mode,
            send_to_telegram=send_to_telegram,
            custom_audio_url=validated_custom,
            custom_artwork_url=clean_custom_art,
            status=resolved_status,
            progress_text=progress_msg,
            track_count=0,
            queue_order=order_val,
            batch_id=batch_id,
            retry_count=0,
            max_retries=max(0, max_retries),
            created_at=now,
            updated_at=now,
        )
        self.store.save_job(job)
        self.store.mark_tracklist_seen(
            tracklist_id=tl_id,
            url=safe_url,
            title=job.title,
            is_exclusive=is_exclusive,
            status="queued",
        )
        return job

    def ingest_feed_items(
        self,
        items: list[TracklistSummary],
        *,
        source: str = "vps",
        max_enqueue: int = 8,
        update_cursor: bool = True,
    ) -> dict[str, Any]:
        """Deduplicate ``Last Added`` items, stop at cursor, reverse chronologically, and enqueue."""
        deduped: list[TracklistSummary] = []
        seen_batch: set[str] = set()
        for it in items:
            if not it.id or it.id in seen_batch:
                continue
            seen_batch.add(it.id)
            deduped.append(it)

        settings = self.store.get_settings()
        cursor_ids = self.store.get_feed_cursor() if update_cursor else []

        def _is_seen(item: TracklistSummary) -> bool:
            return self.store.is_tracklist_seen_or_handled(item.id)

        batch = build_last_added_chronological_batch(
            deduped,
            _is_seen,
            cursor_ids=cursor_ids,
            max_enqueue=max(1, min(100, int(max_enqueue))),
        )
        batch_id = f"batch_{int(time.time())}_{os.urandom(2).hex()}" if batch else None
        base_order = self.store.next_queue_order()
        enqueued_ids: list[str] = []

        for idx, item in enumerate(batch):
            cached = self.store.get_cached_tracklist_details(item.id)
            init_status = "ready" if cached is not None else "discovered"
            job = self.enqueue_publish_job(
                tracklist_id=item.id,
                tracklist_url=item.url,
                title=item.title,
                artwork_url=item.artwork_url,
                audio_format=settings.audio_format,
                publish_mode=settings.publish_mode,
                send_to_telegram=True,
                is_exclusive=bool(item.kicker),
                batch_id=batch_id,
                queue_order=base_order + idx,
                initial_status=init_status,
            )
            if cached is not None:
                self.store.mark_job_ready(
                    job.id,
                    title=cached.title,
                    performer=cached.performer,
                    artwork_url=cached.artwork_url or item.artwork_url,
                    track_count=len(cached.tracks),
                )
            enqueued_ids.append(job.id)

        if deduped:
            self.store.save_feed_cache(deduped[:60], source=source)
            if update_cursor:
                self.store.save_feed_cursor(
                    [it.id for it in deduped[:40]], source=source
                )

        logger.info(
            "ingest(%s): scanned=%s, cursor=%s, enqueued=%s (Last Added chronological)",
            source,
            len(deduped),
            len(cursor_ids),
            len(enqueued_ids),
        )
        return {
            "scanned": len(deduped),
            "enqueued": len(enqueued_ids),
            "job_ids": enqueued_ids,
            "cursor_count": len(deduped[:40])
            if update_cursor and deduped
            else len(cursor_ids),
            "feed_items": deduped[:60],
        }

    def apply_enrich_result(
        self,
        job_id: str,
        *,
        details: TracklistDetails | None = None,
        rate_limited: bool = False,
        release_only: bool = False,
        error: str | None = None,
        cooldown_seconds: int = 900,
        source: str = "gha",
        set_global_cooldown: bool = False,
        allow_local_handoff: bool = False,
        max_rate_limit_hits: int = 3,
    ) -> PublishJob | None:
        """Persist enriched tracklist details (Worker 2 result) and transition job to ``ready``."""
        job = self.store.get_job(job_id)
        if not job:
            return None
        if details is not None:
            self.store.save_tracklist_details(details)
            self.store.clear_enrich_cooldown(source=source)
            eff_art = job.custom_artwork_url or details.artwork_url or job.artwork_url
            note = (
                "Готов к загрузке (детали и медиассылки собраны)"
                if any(s.downloadable for s in details.media_sources)
                else "Готов к загрузке (внешний поиск аудио)"
            )
            ready_job = self.store.mark_job_ready(
                job_id,
                title=details.title,
                performer=details.performer,
                artwork_url=eff_art,
                track_count=len(details.tracks),
                progress_text=note,
            )
            logger.info(
                "Enrich ready job=%s tracklist=%s source=%s tracks=%d media=%d",
                job_id,
                job.tracklist_id,
                source,
                len(details.tracks),
                sum(1 for s in details.media_sources if s.downloadable),
            )
            return ready_job
        if release_only:
            logger.info(
                "Enrich lease released job=%s tracklist=%s source=%s",
                job_id,
                job.tracklist_id,
                source,
            )
            return self.store.release_enrich_lease(
                job_id,
                progress_text="Ожидает парсинга (освобождено после паузы на предыдущей задаче)",
                error=None,
                retry_after_seconds=0,
                increment_retry=False,
            )
        if rate_limited:
            wait_s = max(60, int(cooldown_seconds))
            hits = int(job.enrich_rate_limit_hits or 0) + 1
            reason_text = error or "1001Tracklists anti-bot pause"
            job.enrich_rate_limit_hits = hits
            max_hits = max(1, int(max_rate_limit_hits))
            if set_global_cooldown:
                self.store.set_enrich_cooldown(
                    wait_s, reason=reason_text, source=source
                )

            if source == "gha" and allow_local_handoff and hits >= max_hits:
                job.enrich_prefer_local = True
                job.status = "discovered"
                job.lease_until = None
                job.next_retry_at = None
                job.error = reason_text
                job.progress_text = f"Передано локальному VPS-парсеру ({hits}x антибот на GHA: {reason_text})"
                job.updated_at = utc_now_iso()
                self.store.save_job(job)
                logger.info(
                    "Enrich handoff to local VPS job=%s tracklist=%s source=%s hits=%d/%d reason=%s",
                    job_id,
                    job.tracklist_id,
                    source,
                    hits,
                    max_hits,
                    reason_text,
                )
                return job

            # Escalate per-job backoff gently (capped at 30 min) so one challenge URL
            # never stalls the whole head-of-line queue for hours.
            eff_wait_s = min(
                max(wait_s, 1800), wait_s * (2 ** min(max(0, hits - 1), 2))
            )
            wait_min = max(1, (eff_wait_s + 59) // 60)
            job.status = "discovered"
            job.lease_until = None
            job.next_retry_at = _iso_after_seconds(eff_wait_s)
            job.error = reason_text
            hit_label = (
                f"{hits}/{max_hits}"
                if (source == "gha" and allow_local_handoff)
                else f"{hits}x"
            )
            job.progress_text = f"Пауза парсера [{source}] из-за антибота ({hit_label}, ~{wait_min} мин, порядок сохранён)"
            job.updated_at = utc_now_iso()
            self.store.save_job(job)
            logger.warning(
                "Enrich rate_limited job=%s tracklist=%s source=%s hits=%d wait_s=%d reason=%s",
                job_id,
                job.tracklist_id,
                source,
                hits,
                eff_wait_s,
                reason_text,
            )
            return job

        next_attempt = int(job.retry_count or 0) + 1
        max_retries = int(job.max_retries or 0)
        if next_attempt <= max_retries:
            backoff_s = 60 * next_attempt
            return self.store.release_enrich_lease(
                job_id,
                progress_text=f"Ошибка парсинга ({next_attempt}/{max_retries}) — повтор через {backoff_s} сек",
                error=error or "Ошибка парсинга страницы",
                retry_after_seconds=backoff_s,
                increment_retry=True,
            )
        err_msg = error or "Не удалось спарсить страницу треклиста"
        updated = self._update_job(
            job_id,
            status="failed",
            lease_until=None,
            next_retry_at=None,
            retry_count=next_attempt,
            progress_text="Ошибка парсинга страницы (попытки исчерпаны)",
            error=err_msg,
        )
        self.store.mark_tracklist_seen(
            tracklist_id=job.tracklist_id,
            url=job.tracklist_url,
            title=job.title,
            status="failed",
            last_error=err_msg,
        )
        return updated

    def enrich_next_discovered_job(self, *, prefer_local_only: bool = False) -> bool:
        """Local Worker 2 fallback: lease and enrich one ``discovered`` job without blocking Worker 3.

        Returns ``True`` if a job was attempted (success, cache hit, or non-rate-limit failure
        so the worker loop can continue), and ``False`` when paused or idle.
        """
        if self.scraper.rate_limit_remaining_seconds() > 0:
            return False
        settings = self.store.get_settings()
        leased = self.store.lease_jobs_for_enrich(
            limit=1,
            lease_seconds=600,
            include_local_preferred=True,
            prefer_local_only=prefer_local_only,
            max_ahead=settings.enrich_max_ahead,
        )
        if not leased:
            return False
        job = leased[0]
        cached = self.store.get_cached_tracklist_details(job.tracklist_id)
        if cached is not None:
            self.apply_enrich_result(job.id, details=cached, source="local")
            return True
        try:
            with self.scraper.role_scope("enricher"):
                details = self.scraper.fetch_tracklist_details(job.tracklist_url)
            self.apply_enrich_result(job.id, details=details, source="local")
            logger.info(
                "Enriched job %s (order=%s, tl=%s): %s tracks, %s media source(s)",
                job.id,
                job.queue_order,
                job.tracklist_id,
                len(details.tracks),
                len(details.media_sources),
            )
            return True
        except RateLimitError as exc:
            cooldown_s = max(int(self.scraper.rate_limit_remaining_seconds()), 900)
            wait_min = max(1, (cooldown_s + 59) // 60)
            self.apply_enrich_result(
                job.id,
                rate_limited=True,
                error=str(exc),
                cooldown_seconds=cooldown_s,
                source="local",
                set_global_cooldown=False,
            )
            logger.warning(
                "Rate limit hit on %s (order=%s, via=%s): %s; paused ~%sm",
                job.id,
                job.queue_order,
                self.scraper.route_label(),
                exc,
                wait_min,
            )
            return False
        except Exception as exc:
            self.apply_enrich_result(job.id, error=str(exc), source="local")
            logger.warning(
                "Failed to enrich %s (order=%s): %s",
                job.id,
                job.queue_order,
                exc,
                exc_info=True,
            )
            return True

    def run_auto_poll_once(self, max_enqueue: int = 8) -> dict[str, Any]:
        """Local Worker 1 fallback: fetch homepage ``Last Added`` (no RSS mixing) and ingest."""
        from backend.modules.delivery import is_plexamp_configured

        settings = self.store.get_settings()
        token, channel_id = self.store.get_telegram_credentials()
        if not is_plexamp_configured() and (not token or not channel_id):
            return {"scanned": 0, "enqueued": 0, "feed_items": []}

        max_enqueue = max(1, min(100, max_enqueue))
        genres_to_check = (
            settings.auto_publish_genres if settings.auto_publish_genres else [""]
        )
        last_err: Exception | None = None

        if len(genres_to_check) == 1 and not genres_to_check[0]:
            items = self.scraper.fetch_latest_tracklists(
                genre_slug="", include_rss=False
            )
            return self.ingest_feed_items(
                items, source="vps", max_enqueue=max_enqueue, update_cursor=True
            )

        candidates_map: dict[str, TracklistSummary] = {}
        total_scanned = 0
        for slug in genres_to_check:
            try:
                items = self.scraper.fetch_latest_tracklists(
                    genre_slug=slug, include_rss=False
                )
                total_scanned += len(items)
                for it in items:
                    if it.id not in candidates_map:
                        candidates_map[it.id] = it
            except Exception as exc:
                last_err = exc
                logger.warning(
                    'autoPoll failed for genre "%s": %s',
                    slug or "all",
                    format_network_error(exc),
                    exc_info=not isinstance(exc, (TimeoutError, ConnectionError, OSError)),
                )

        if total_scanned == 0 and last_err is not None:
            raise last_err

        res = self.ingest_feed_items(
            list(candidates_map.values()),
            source="vps",
            max_enqueue=max_enqueue,
            update_cursor=len(genres_to_check) == 1,
        )
        return {
            "scanned": total_scanned,
            "enqueued": res["enqueued"],
            "feed_items": res["feed_items"],
        }

    def dispatch_collector_poll(
        self,
        *,
        effective_mode: str,
        fallback_max_per_run: int = 8,
    ) -> dict[str, Any]:
        """Run or dispatch Worker 1 (Collector) respecting UI settings and ENRICH_MODE.

        Returns ``{"mode": "gha" | "local" | "skipped_external", "maxEnqueue": int, ...}``.
        """
        from backend.modules.pipeline import (
            get_gha_dispatch_config,
            trigger_gha_collector,
        )

        settings = self.store.get_settings()
        max_enq = max(
            1,
            min(
                100, int(settings.collector_max_enqueue or fallback_max_per_run or 100)
            ),
        )
        if (
            effective_mode in ("external", "hybrid")
            and get_gha_dispatch_config() is not None
        ):
            ok = trigger_gha_collector(max_enqueue=max_enq)
            if ok:
                st = self.store.get_auto_poll_state()
                st.last_poll_at = utc_now_iso()
                self.store.save_auto_poll_state(st)
                return {"mode": "gha", "maxEnqueue": max_enq, "dispatched": True}
            if effective_mode == "external":
                return {
                    "mode": "skipped_external",
                    "maxEnqueue": max_enq,
                    "dispatched": False,
                }
        elif effective_mode == "external":
            return {
                "mode": "skipped_external",
                "maxEnqueue": max_enq,
                "dispatched": False,
            }

        res = self.run_auto_poll_once(max_enqueue=max_enq)
        st = self.store.get_auto_poll_state()
        st.last_poll_at = utc_now_iso()
        st.last_poll_result = {
            "scanned": int(res["scanned"]),
            "enqueued": int(res["enqueued"]),
        }
        self.store.save_auto_poll_state(st)
        return {
            "mode": "local",
            "maxEnqueue": max_enq,
            "scanned": int(res["scanned"]),
            "enqueued": int(res["enqueued"]),
        }
