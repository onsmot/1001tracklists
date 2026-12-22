"""JobRunner: durable SQLite queue preserving direct 1001Tracklists order with failure isolation,
per-job retries, and expanded multi-platform audio search."""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .media import (
    download_and_prepare_audio,
    prepare_artwork_files,
    sanitize_job_file_id,
    validate_external_media_url,
)
from .search import search_external_media_sources
from .store import LocalStore
from .models import (
    MediaSource,
    PublishedRecord,
    PublishJob,
    TrackItem,
    TrackedRelease,
    TracklistDetails,
    TracklistSummary,
)
from .scraper import (
    RateLimitError,
    ScraperClient,
    assert_safe_tracklist_url,
    merge_summary_lists,
    split_performer_and_title,
)
from .telegram import (
    attach_audio_to_published_post,
    build_telegram_post_texts,
    compact_tracks_text,
    format_network_error,
    has_tracklist_timecodes,
    publish_to_telegram,
    update_published_telegram_post,
)


from .utils import iso_after_seconds as _iso_after_seconds
from .utils import parse_iso_timestamp, utc_now_iso


def _build_custom_media_source(raw_url: str) -> MediaSource:
    safe_url = validate_external_media_url(raw_url)
    host = (urllib.parse.urlsplit(safe_url).hostname or "").lower()
    platform, label = "direct", "Direct Audio"
    if "soundcloud.com" in host:
        platform, label = "soundcloud", "SoundCloud"
    elif "podcasts.apple.com" in host:
        platform, label = "apple", "Apple Podcasts"
    elif "youtube.com" in host or "youtu.be" in host:
        platform, label = "youtube", "YouTube"
    elif "hearthis.at" in host:
        platform, label = "hearthis", "HearThis.at"
    elif "mixcloud.com" in host:
        platform, label = "mixcloud", "Mixcloud"
    elif "bbc.co.uk" in host or "bbc.com" in host:
        platform, label = "bbc", "BBC Sounds"
        m = re.search(
            r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})",
            safe_url,
            re.I,
        )
        if m:
            safe_url = f"https://www.bbc.co.uk/programmes/{m.group(1).lower()}"
    return MediaSource(platform=platform, url=safe_url, label=label, downloadable=True)


def compute_cue_status(tracks: list[TrackItem]) -> str:
    if not tracks:
        return "none"
    with_cues = sum(
        1 for t in tracks if (t.cue_seconds is not None and t.cue_seconds > 0) or (t.cue_formatted and t.cue_formatted not in ("00:00", "0:00"))
    )
    if with_cues == 0:
        return "none"
    if with_cues >= max(1, len(tracks) - 1):
        return "complete"
    return "partial"


def build_last_added_chronological_batch(
    ordered_from_site: list[TracklistSummary],
    is_seen_fn: Any,
    cursor_ids: list[str] | set[str] | None = None,
    max_enqueue: int = 8,
) -> list[TracklistSummary]:
    """Select unseen sets from the top window of 1001Tracklists ``Last Added`` and reverse them.

    1001Tracklists lists newest added sets first (``[10, 9, 8, 7, 6, 5, 4]``).
    Telegram channels append new posts at the bottom, so returning ``[4, 5, 6, 7, 8, 9, 10]``
    lets monotonic ``queue_order ASC`` publish chronologically with the newest set at the bottom.
    Scanning stops at the first ID present in *cursor_ids* (or already handled) so older sets
    (``-5, -4``) never slip in later.
    """
    cap = max(0, int(max_enqueue))
    if cap == 0 or not ordered_from_site:
        return []
    cursor_set = {str(x).strip() for x in (cursor_ids or ()) if str(x).strip()}
    window: list[TracklistSummary] = []
    has_cursor = bool(cursor_set)
    for item in ordered_from_site:
        tid = (item.id or "").strip()
        if not tid:
            continue
        if has_cursor and tid in cursor_set:
            break
        if is_seen_fn(item):
            if has_cursor:
                break
            continue
        window.append(item)
        if len(window) >= cap:
            break
    window.reverse()
    return window


class JobRunner:
    """Orchestrates scrape -> multi-platform audio search/download -> Telegram -> SQLite WAL store."""

    def __init__(self, store: LocalStore, scraper: ScraperClient) -> None:
        self.store = store
        self.scraper = scraper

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

    def retry_job(self, job_id: str) -> PublishJob | None:
        job = self.store.get_job(job_id)
        if not job:
            return None
        job.status = "queued"
        job.progress_text = "В очереди (повторный запуск)..."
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
        validated_custom = validate_external_media_url(custom_audio_url.strip()) if custom_audio_url.strip() else None
        clean_custom_art = custom_artwork_url.strip() or None
        settings = self.store.get_settings()

        m_id = re.search(r"/tracklist/([a-z0-9]+)/", safe_url, re.I) or re.match(
            r"^https?://1001\.tl/([a-z0-9]+)", safe_url, re.I
        )
        canonical_id = tracklist_id or (m_id.group(1) if m_id else "")

        if canonical_id:
            for j in self.store.load_jobs(200):
                if j.tracklist_id == canonical_id and j.status not in ("completed", "failed"):
                    return j

        job_id = f"job_{int(time.time() * 1000)}_{os.urandom(3).hex()}"
        tl_id = canonical_id or job_id
        now = utc_now_iso()
        order_val = queue_order if (queue_order is not None and queue_order > 0) else self.store.next_queue_order()
        resolved_status = initial_status if initial_status in ("discovered", "ready", "queued") else "queued"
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
                self.store.save_feed_cursor([it.id for it in deduped[:40]], source=source)

        print(
            f"[jobRunner] ingest({source}): scanned={len(deduped)}, cursor={len(cursor_ids)}, "
            f"enqueued={len(enqueued_ids)} (Last Added chronological)"
        )
        return {
            "scanned": len(deduped),
            "enqueued": len(enqueued_ids),
            "job_ids": enqueued_ids,
            "cursor_count": len(deduped[:40]) if update_cursor and deduped else len(cursor_ids),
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
            job.enrich_rate_limit_hits = 0
            job.enrich_prefer_local = False
            self.store.save_job(job)
            eff_art = job.custom_artwork_url or details.artwork_url or job.artwork_url
            note = (
                "Готов к загрузке (детали и медиассылки собраны)"
                if any(s.downloadable for s in details.media_sources)
                else "Готов к загрузке (внешний поиск аудио)"
            )
            return self.store.mark_job_ready(
                job_id,
                title=details.title,
                performer=details.performer,
                artwork_url=eff_art,
                track_count=len(details.tracks),
                progress_text=note,
            )
        if release_only:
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
                self.store.set_enrich_cooldown(wait_s, reason=reason_text, source=source)

            if source == "gha" and allow_local_handoff and hits >= max_hits:
                job.enrich_prefer_local = True
                job.status = "discovered"
                job.lease_until = None
                job.next_retry_at = None
                job.error = reason_text
                job.progress_text = (
                    f"Передано локальному VPS-парсеру ({hits}x антибот на GHA: {reason_text})"
                )
                job.updated_at = utc_now_iso()
                self.store.save_job(job)
                return job

            # Escalate per-job backoff gently (capped at 30 min) so one Turnstile URL
            # never stalls the whole head-of-line queue for hours.
            eff_wait_s = min(max(wait_s, 1800), wait_s * (2 ** min(max(0, hits - 1), 2)))
            wait_min = max(1, (eff_wait_s + 59) // 60)
            job.status = "discovered"
            job.lease_until = None
            job.next_retry_at = _iso_after_seconds(eff_wait_s)
            job.error = reason_text
            job.progress_text = (
                f"Пауза парсера из-за антибота ({hits}/{max_hits}, ~{wait_min} мин, порядок сохранён)"
            )
            job.updated_at = utc_now_iso()
            self.store.save_job(job)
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
        """Local Worker 2 fallback: lease and enrich one ``discovered`` job without blocking Worker 3."""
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
            details = self.scraper.fetch_tracklist_details(job.tracklist_url)
            self.apply_enrich_result(job.id, details=details, source="local")
            print(
                f"[enricher] Enriched job {job.id} (order={job.queue_order}, tl={job.tracklist_id}): "
                f"{len(details.tracks)} tracks, {len(details.media_sources)} media source(s)"
            )
            return True
        except RateLimitError as exc:
            cooldown_s = max(int(self.scraper.rate_limit_remaining_seconds()), 900)
            self.apply_enrich_result(
                job.id,
                rate_limited=True,
                error=str(exc),
                cooldown_seconds=cooldown_s,
                source="local",
                set_global_cooldown=False,
            )
            print(
                f"[enricher] Rate limit hit on {job.id} (order={job.queue_order}): {exc}; "
                f"paused ~{cooldown_s // 60}m"
            )
            return False
        except Exception as exc:
            self.apply_enrich_result(job.id, error=str(exc), source="local")
            print(f"[enricher] Failed to enrich {job.id} (order={job.queue_order}): {exc}")
            return True

    def _download_with_expanded_search(
        self,
        *,
        job_id: str,
        details: TracklistDetails,
        media_sources: list[MediaSource],
        audio_format: str,
        artwork_url: str,
        use_mtproto: bool,
        custom_audio_url: str | None,
    ) -> Any:
        dl_dir = self.store.data_dir / "downloads"
        common = dict(
            job_id=job_id,
            audio_format=audio_format,
            title=details.set_title,
            performer=details.performer,
            album=details.title,
            genre=details.genres,
            date=details.date,
            artwork_url=artwork_url,
            allow_large_mtproto=use_mtproto,
            youtube_cookies_path=self.store.get_youtube_cookies_path(),
            mixcloud_cookies_path=self.store.get_mixcloud_cookies_path(),
            proxy_url=self.scraper.proxy_url,
            data_dir=self.store.data_dir,
            on_stage=lambda st, txt: self._update_job(job_id, status=st, progress_text=txt),
        )

        downloadable = [s for s in media_sources if s.downloadable]
        first_err: Exception | None = None

        if downloadable or custom_audio_url:
            try:
                return download_and_prepare_audio(media_sources=media_sources, **common)
            except Exception as exc:
                first_err = exc
                print(
                    f"[jobRunner] Primary sources failed for {details.id}, trying expanded multi-platform search: {exc}"
                )

        # Expanded search across HearThis.at, Mixcloud, Apple Podcasts, SoundCloud, YouTube
        self._update_job(
            job_id,
            status="downloading",
            progress_text="Поиск аудио на HearThis, SoundCloud, Mixcloud, Apple Podcasts, YouTube...",
        )
        existing_urls = {s.url for s in media_sources}
        extra_sources = search_external_media_sources(
            title=details.set_title or details.title,
            performer=details.performer,
            date=details.date,
            duration=details.duration,
            proxy_url=self.scraper.proxy_url,
            existing_urls=existing_urls,
        )
        if extra_sources:
            print(
                f"[jobRunner] Found {len(extra_sources)} external audio candidate(s) for {details.id}: "
                + ", ".join(f"{s.platform}:{s.url}" for s in extra_sources)
            )
            return download_and_prepare_audio(media_sources=extra_sources, **common)

        if first_err is not None:
            raise first_err
        raise RuntimeError(
            "Аудиопоток не найден ни на странице 1001Tracklists, ни на внешних площадках."
        )

    def run_next_job(self) -> bool:
        """Process the head job in strict ``queue_order ASC`` (no overtaking)."""
        job = self.store.get_next_runnable_job(strict_head_of_line=True)
        if not job:
            return False
        cached_details = self.store.get_cached_tracklist_details(job.tracklist_id)
        if (
            not job.custom_audio_url
            and cached_details is None
            and job.status != "ready"
            and self.scraper.rate_limit_remaining_seconds() > 0
        ):
            return False

        job_id = job.id
        origin_status = "ready" if (cached_details is not None or job.status == "ready") else "queued"
        dl_dir = self.store.data_dir / "downloads"
        print(f"[jobRunner] Processing job {job_id} (order={job.queue_order}, status={job.status}, tl={job.tracklist_id}): {job.title}")
        try:
            if cached_details is not None:
                details = cached_details
                self._update_job(
                    job_id,
                    status="downloading",
                    progress_text="Треклист и ссылки уже в базе — перехожу к аудио...",
                    next_retry_at=None,
                    lease_until=None,
                )
            else:
                self._update_job(
                    job_id,
                    status="scraping",
                    progress_text="Разовый сбор треклиста, таймкодов и медиассылок...",
                    next_retry_at=None,
                )
                try:
                    details = self.scraper.fetch_tracklist_details(job.tracklist_url)
                    self.store.save_tracklist_details(details)
                except RateLimitError:
                    if job.custom_audio_url:
                        fb_title = job.title or "DJ Set"
                        perf, s_title = split_performer_and_title(fb_title)
                        details = TracklistDetails(
                            id=job.tracklist_id,
                            url=job.tracklist_url,
                            title=fb_title,
                            performer=job.performer or perf,
                            set_title=s_title,
                            artwork_url=job.artwork_url or "",
                        )
                    else:
                        raise

            # Respect any manual cue points already tagged in the Telegram Mini App
            manual_cues = self.store.get_cue_points(details.id or job.tracklist_id)
            cue_status = compute_cue_status(details.tracks)
            if manual_cues and isinstance(manual_cues.get("tracks"), list) and manual_cues["tracks"]:
                details.tracks = [
                    TrackItem.from_dict(t) for t in manual_cues["tracks"] if isinstance(t, dict)
                ]
                cue_status = str(manual_cues.get("cueStatus") or "manual")

            media_sources = (
                [_build_custom_media_source(job.custom_audio_url), *details.media_sources]
                if job.custom_audio_url
                else details.media_sources
            )
            eff_art = job.custom_artwork_url or details.artwork_url or job.artwork_url

            self._update_job(
                job_id,
                tracklist_id=details.id or job.tracklist_id,
                title=details.title,
                performer=details.performer,
                artwork_url=eff_art,
                track_count=len(details.tracks),
            )

            settings = self.store.get_settings()
            mt_creds = self.store.get_mtproto_credentials()
            use_mtproto = (mt_creds is not None) if job.send_to_telegram else True

            audio_paths: list[str] = []
            total_size_bytes = 0
            bitrate_kbps = 192
            duration_seconds = 3600
            source_platform = "direct"
            cover_hq_path: str | None = None
            thumb_path: str | None = None
            audio_warning: str | None = None

            try:
                prep = self._download_with_expanded_search(
                    job_id=job_id,
                    details=details,
                    media_sources=media_sources,
                    audio_format=job.format,
                    artwork_url=eff_art,
                    use_mtproto=use_mtproto,
                    custom_audio_url=job.custom_audio_url,
                )
                audio_paths = prep.audio_paths
                total_size_bytes = prep.total_size_bytes
                bitrate_kbps = prep.bitrate_kbps
                duration_seconds = prep.duration_seconds
                source_platform = prep.source_platform
                cover_hq_path = prep.cover_hq_path
                thumb_path = prep.thumb_path
            except Exception as audio_exc:
                if not job.send_to_telegram:
                    raise
                audio_warning = str(audio_exc)
                print(
                    f"[jobRunner] Audio unavailable for {details.id}, publishing post without audio and continuing queue: {audio_warning}"
                )
                if eff_art:
                    cover_hq_path, thumb_path = prepare_artwork_files(
                        eff_art, sanitize_job_file_id(job_id), dl_dir
                    )

            self._update_job(
                job_id,
                file_size_bytes=total_size_bytes,
                bitrate_kbps=bitrate_kbps,
                duration_seconds=duration_seconds,
                source_platform=source_platform,
                download_ready=len(audio_paths) > 0,
            )

            tg_msg_id: int | None = None
            tg_msg_url: str | None = None

            if job.send_to_telegram:
                token, channel_id = self.store.get_telegram_credentials()
                if not token or not channel_id:
                    raise RuntimeError("Telegram Bot Token или Channel ID не настроены.")

                self._update_job(
                    job_id,
                    status="uploading",
                    progress_text=(
                        f"Отправка в Telegram ({total_size_bytes / 1024 / 1024:.1f} МБ)..."
                        if audio_paths
                        else "Публикация релиза в Telegram (без аудио)..."
                    ),
                )
                tg_res = publish_to_telegram(
                    token=token,
                    channel_id=channel_id,
                    details=details,
                    audio_paths=audio_paths,
                    cover_hq_path=cover_hq_path,
                    thumb_path=thumb_path,
                    duration_seconds=duration_seconds,
                    publish_mode=job.publish_mode,
                    settings=settings,
                    mtproto=mt_creds,
                    on_session_updated=self.store.update_mtproto_session,
                    forward_resolver=lambda ch_id, msg_id: self.store.resolve_telegram_forward(
                        ch_id, msg_id, timeout_s=20.0
                    ),
                    on_progress=lambda txt: self._update_job(job_id, status="uploading", progress_text=txt),
                )
                tg_msg_id = tg_res["messageId"]
                tg_msg_url = tg_res.get("messageUrl")

                self.store.save_history_record(
                    PublishedRecord(
                        id=job_id,
                        tracklist_id=details.id,
                        tracklist_url=details.url,
                        title=details.title,
                        performer=details.performer,
                        genres=details.genres,
                        date=details.date,
                        artwork_url=eff_art,
                        format=job.format,
                        bitrate_kbps=bitrate_kbps,
                        file_size_bytes=total_size_bytes,
                        duration_seconds=duration_seconds,
                        track_count=len(details.tracks),
                        source_platform=source_platform,
                        publish_mode=job.publish_mode,
                        telegram_channel_id=tg_res["channelId"],
                        telegram_message_id=tg_msg_id,
                        telegram_photo_message_id=tg_res.get("photoMessageId"),
                        telegram_audio_message_id=tg_res.get("audioMessageId"),
                        telegram_tracklist_target=tg_res.get("tracklistTarget"),
                        telegram_message_url=tg_msg_url,
                        tracks=details.tracks,
                        cue_status=cue_status,
                        published_at=utc_now_iso(),
                    )
                )

                self.store.mark_tracklist_seen(
                    tracklist_id=details.id,
                    url=details.url,
                    title=details.title,
                    status="published",
                )

                has_audio = len(audio_paths) > 0
                has_tc = has_tracklist_timecodes(details.tracks)
                if not has_audio or not has_tc:
                    self.store.save_tracked_release(
                        TrackedRelease(
                            tracklist_id=details.id,
                            url=details.url,
                            title=details.title,
                            performer=details.performer,
                            artwork_url=eff_art,
                            has_audio=has_audio,
                            has_timecodes=has_tc,
                            telegram_message_id=tg_res.get("audioMessageId") or tg_msg_id,
                            telegram_audio_message_id=tg_res.get("audioMessageId"),
                            telegram_tracklist_target=tg_res.get("tracklistTarget"),
                            updated_at=utc_now_iso(),
                        )
                    )
                else:
                    self.store.remove_tracked_release(details.id)

                for temp_f in (*audio_paths, cover_hq_path, thumb_path):
                    if temp_f:
                        Path(temp_f).unlink(missing_ok=True)

            done_text = (
                "Опубликовано без аудио (поставлено в доотслеживание)"
                if (job.send_to_telegram and audio_warning)
                else ("Опубликовано в Telegram-канал" if job.send_to_telegram else "Аудиофайл готов к скачиванию")
            )
            self._update_job(
                job_id,
                status="completed",
                progress_text=done_text,
                error=None,
                next_retry_at=None,
                telegram_message_id=tg_msg_id,
                telegram_message_url=tg_msg_url,
            )
            print(
                f"[jobRunner] Completed job {job_id} ({job.tracklist_id}): {job.title}"
                f"{' [without audio]' if audio_warning else ''}"
            )
            return True
        except RateLimitError as exc:
            cooldown_s = max(int(self.scraper.rate_limit_remaining_seconds()), 300)
            cooldown_min = max(1, (cooldown_s + 59) // 60)
            msg = str(exc)
            print(
                f"[jobRunner] Global 1001Tracklists anti-bot pause triggered on {job_id} ({job.tracklist_id}); "
                f"keeping job queued (retry_count={job.retry_count}) and pausing queue for ~{cooldown_min} min"
            )
            self._update_job(
                job_id,
                status=origin_status,
                lease_until=None,
                next_retry_at=_iso_after_seconds(cooldown_s),
                progress_text=f"Пауза из-за антибота 1001Tracklists (повтор через ~{cooldown_min} мин, порядок сохранён)",
                error=msg,
            )
            # Pause the queue loop calmly instead of failing or skipping ahead.
            return False
        except Exception as exc:
            msg = format_network_error(exc) if "fetch" in str(exc).lower() else str(exc)
            next_attempt = int(job.retry_count or 0) + 1
            if next_attempt <= int(job.max_retries or 0):
                backoff_s = 60 * next_attempt
                retry_at = _iso_after_seconds(backoff_s)
                print(
                    f'[jobRunner] Transient failure on job {job_id} ({job.tracklist_id}), '
                    f'holding head-of-line for retry {next_attempt}/{job.max_retries} in {backoff_s}s: {msg}'
                )
                self._update_job(
                    job_id,
                    status=origin_status,
                    lease_until=None,
                    retry_count=next_attempt,
                    next_retry_at=retry_at,
                    progress_text=f"Ошибка ({next_attempt}/{job.max_retries}) — повтор через {backoff_s} сек (порядок сохранён)",
                    error=msg,
                )
                return False
            print(
                f'[jobRunner] Job {job_id} ({job.tracklist_id}) permanently failed after {next_attempt} attempt(s); '
                f'advancing queue: {msg}'
            )
            self._update_job(
                job_id,
                status="failed",
                lease_until=None,
                retry_count=next_attempt,
                next_retry_at=None,
                progress_text="Ошибка обработки (остальная очередь продолжена)",
                error=msg,
            )
            self.store.mark_tracklist_seen(
                tracklist_id=job.tracklist_id,
                url=job.tracklist_url,
                title=job.title,
                status="failed",
                last_error=msg,
            )
            return True

    def get_due_tracked_releases(
        self,
        limit: int = 3,
        min_age_seconds: int = 6 * 3600,
        touch_updated_at: bool = False,
    ) -> list[TrackedRelease]:
        """Return up to *limit* tracked releases older than *min_age_seconds* (pruning >7d entries)."""
        cap = max(1, min(20, int(limit)))
        tracked = self.store.get_tracked_releases()
        if not tracked:
            return []
        now_s = time.time()
        due: list[TrackedRelease] = []
        for rel in tracked:
            if len(due) >= cap:
                break
            created_ts = parse_iso_timestamp(rel.created_at or rel.updated_at)
            if created_ts and (now_s - created_ts) > 7 * 24 * 3600:
                self.store.remove_tracked_release(rel.tracklist_id)
                continue
            updated_ts = parse_iso_timestamp(rel.updated_at)
            if updated_ts and (now_s - updated_ts) < max(0, int(min_age_seconds)):
                continue
            if not self.store.get_history_record(rel.tracklist_id):
                self.store.remove_tracked_release(rel.tracklist_id)
                continue
            if touch_updated_at:
                # Touch updated_at so concurrent GHA runs don't re-scrape the same release immediately.
                self.store.save_tracked_release(rel)
            due.append(rel)
        return due

    def process_tracked_release(
        self,
        rel: TrackedRelease,
        *,
        details_override: TracklistDetails | None = None,
        allow_remote_scrape: bool = True,
    ) -> str:
        """Process one tracked release: attach newly available audio and/or update timecodes in Telegram.

        Returns ``"resolved"``, ``"updated"``, ``"skipped"``, or ``"rate_limited"``.
        """
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id:
            return "skipped"

        record = self.store.get_history_record(rel.tracklist_id)
        if not record:
            self.store.remove_tracked_release(rel.tracklist_id)
            return "skipped"

        settings = self.store.get_settings()
        mt_creds = self.store.get_mtproto_credentials()
        next_has_audio = rel.has_audio or bool(record.file_size_bytes > 0 and record.telegram_audio_message_id)
        next_has_tc = rel.has_timecodes or has_tracklist_timecodes(record.tracks or [])

        cached_details = self.store.get_cached_tracklist_details(rel.tracklist_id)
        if details_override is not None:
            details = details_override
            self.store.save_tracklist_details(details)
        elif next_has_tc and cached_details is not None:
            details = cached_details
        elif not allow_remote_scrape:
            if cached_details is None:
                return "skipped"
            details = cached_details
        elif self.scraper.rate_limit_remaining_seconds() > 0:
            if cached_details is None:
                return "rate_limited"
            details = cached_details
        else:
            try:
                details = self.scraper.fetch_tracklist_details(rel.url, force_refresh=not next_has_tc)
                self.store.save_tracklist_details(details)
            except RateLimitError:
                if cached_details is None:
                    return "rate_limited"
                details = cached_details
            except Exception:
                if cached_details is None:
                    return "skipped"
                details = cached_details

        next_record = record

        if not next_has_audio:
            temp_id = f"upd_{rel.tracklist_id}_{int(time.time() * 1000)}"
            candidate_sources = [s for s in details.media_sources if s.downloadable]
            if not candidate_sources:
                candidate_sources = search_external_media_sources(
                    title=details.set_title or details.title,
                    performer=details.performer,
                    date=details.date or record.date or "",
                    duration=details.duration,
                    proxy_url=self.scraper.proxy_url,
                )
            if candidate_sources:
                try:
                    prep = download_and_prepare_audio(
                        job_id=temp_id,
                        media_sources=candidate_sources,
                        audio_format=record.format or settings.audio_format,
                        title=details.set_title,
                        performer=details.performer,
                        album=details.title,
                        genre=details.genres or record.genres,
                        date=details.date or record.date or "",
                        artwork_url=record.artwork_url or details.artwork_url,
                        allow_large_mtproto=mt_creds is not None,
                        youtube_cookies_path=self.store.get_youtube_cookies_path(),
                        mixcloud_cookies_path=self.store.get_mixcloud_cookies_path(),
                        proxy_url=self.scraper.proxy_url,
                        data_dir=self.store.data_dir,
                    )
                    if prep.audio_paths:
                        attached = attach_audio_to_published_post(
                            token=token,
                            channel_id=record.telegram_channel_id or channel_id,
                            record=next_record,
                            details=details,
                            audio_paths=prep.audio_paths,
                            thumb_path=prep.thumb_path,
                            duration_seconds=prep.duration_seconds,
                            settings=settings,
                            mtproto=mt_creds,
                            on_session_updated=self.store.update_mtproto_session,
                            forward_resolver=lambda ch_id, msg_id: self.store.resolve_telegram_forward(
                                ch_id, msg_id, timeout_s=20.0
                            ),
                        )
                        next_record = (
                            self.store.update_history_record(
                                rel.tracklist_id,
                                bitrateKbps=prep.bitrate_kbps,
                                fileSizeBytes=prep.total_size_bytes,
                                durationSeconds=prep.duration_seconds,
                                sourcePlatform=prep.source_platform,
                                tracks=[t.to_dict() for t in (details.tracks or next_record.tracks or [])],
                                trackCount=len(details.tracks) if details.tracks else next_record.track_count,
                                cueStatus=compute_cue_status(details.tracks or next_record.tracks or []),
                                telegramChannelId=attached["channelId"],
                                telegramAudioMessageId=attached.get("audioMessageId"),
                                telegramTracklistTarget=(
                                    attached["tracklistTarget"].to_dict()
                                    if attached.get("tracklistTarget")
                                    else None
                                ),
                            )
                            or next_record
                        )
                        next_has_audio = True
                        if has_tracklist_timecodes(details.tracks):
                            next_has_tc = True
                    for temp_f in (*prep.audio_paths, prep.cover_hq_path, prep.thumb_path):
                        if temp_f:
                            Path(temp_f).unlink(missing_ok=True)
                except Exception:
                    pass

        if not next_has_tc and has_tracklist_timecodes(details.tracks):
            try:
                _, tracklist_html, full_caption_html = build_telegram_post_texts(
                    url=next_record.tracklist_url,
                    date=details.date or next_record.date or "",
                    genres=details.genres or next_record.genres,
                    tracks=details.tracks,
                    settings=settings,
                    title=details.title or next_record.title,
                )
                has_audio_msg = bool(next_record.telegram_audio_message_id)
                target_placement: str | None = None
                if next_record.publish_mode == "photo_then_audio":
                    target_placement = "messages"
                elif has_audio_msg and tracklist_html:
                    if len(tracklist_html) <= 1024:
                        target_placement = "audio_caption"
                    else:
                        compacted, _ = compact_tracks_text(tracklist_html, 1010)
                        if len(compacted) <= 1024:
                            tracklist_html = compacted
                            target_placement = "audio_caption"
                        else:
                            target_placement = "messages"

                if tracklist_html and (next_record.telegram_tracklist_target or target_placement):
                    tg_upd = update_published_telegram_post(
                        token=token,
                        channel_id=next_record.telegram_channel_id or channel_id,
                        record=next_record,
                        tracklist_html=tracklist_html,
                        full_caption_html=full_caption_html,
                        target_placement=target_placement,
                    )
                    next_record = (
                        self.store.update_history_record(
                            rel.tracklist_id,
                            trackCount=len(details.tracks),
                            tracks=[t.to_dict() for t in details.tracks],
                            cueStatus=compute_cue_status(details.tracks),
                            telegramChannelId=tg_upd["channelId"],
                            telegramPhotoMessageId=tg_upd.get("photoMessageId"),
                            telegramAudioMessageId=tg_upd.get("audioMessageId"),
                            telegramTracklistTarget=(
                                tg_upd["tracklistTarget"].to_dict()
                                if tg_upd.get("tracklistTarget")
                                else None
                            ),
                        )
                        or next_record
                    )
                    next_has_tc = True
            except Exception:
                pass

        if next_has_audio and next_has_tc:
            self.store.remove_tracked_release(rel.tracklist_id)
            return "resolved"
        rel.has_audio = next_has_audio
        rel.has_timecodes = next_has_tc
        rel.telegram_audio_message_id = next_record.telegram_audio_message_id
        rel.telegram_tracklist_target = next_record.telegram_tracklist_target
        self.store.save_tracked_release(rel)
        return "updated"

    def run_tracked_releases_check_once(
        self,
        *,
        allow_remote_scrape: bool = True,
        limit: int = 3,
        min_age_seconds: int = 6 * 3600,
    ) -> None:
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id or int(limit) <= 0:
            return
        due = self.get_due_tracked_releases(
            limit=max(1, min(10, int(limit))),
            min_age_seconds=max(3600, int(min_age_seconds)),
            touch_updated_at=False,
        )
        for idx, rel in enumerate(due):
            outcome = self.process_tracked_release(rel, allow_remote_scrape=allow_remote_scrape)
            if outcome == "rate_limited":
                break
            if idx + 1 < len(due):
                time.sleep(15.0)

    def run_auto_poll_once(self, max_enqueue: int = 8) -> dict[str, Any]:
        """Local Worker 1 fallback: fetch homepage ``Last Added`` (no RSS mixing) and ingest."""
        settings = self.store.get_settings()
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id:
            return {"scanned": 0, "enqueued": 0, "feed_items": []}

        max_enqueue = max(1, min(100, max_enqueue))
        genres_to_check = settings.auto_publish_genres if settings.auto_publish_genres else [""]
        last_err: Exception | None = None

        if len(genres_to_check) == 1 and not genres_to_check[0]:
            items = self.scraper.fetch_latest_tracklists(genre_slug="", include_rss=False)
            return self.ingest_feed_items(items, source="vps", max_enqueue=max_enqueue, update_cursor=True)

        candidates_map: dict[str, TracklistSummary] = {}
        total_scanned = 0
        for slug in genres_to_check:
            try:
                items = self.scraper.fetch_latest_tracklists(genre_slug=slug, include_rss=False)
                total_scanned += len(items)
                for it in items:
                    if it.id not in candidates_map:
                        candidates_map[it.id] = it
            except Exception as exc:
                last_err = exc
                print(
                    f'[jobRunner] autoPoll failed for genre "{slug or "all"}": {format_network_error(exc)}'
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
        from .gha_trigger import get_gha_dispatch_config, trigger_gha_collector

        settings = self.store.get_settings()
        max_enq = max(1, min(100, int(settings.collector_max_enqueue or fallback_max_per_run or 100)))
        if effective_mode in ("external", "hybrid") and get_gha_dispatch_config() is not None:
            ok = trigger_gha_collector(max_enqueue=max_enq)
            if ok:
                st = self.store.get_auto_poll_state()
                st.last_poll_at = utc_now_iso()
                self.store.save_auto_poll_state(st)
                return {"mode": "gha", "maxEnqueue": max_enq, "dispatched": True}
            if effective_mode == "external":
                return {"mode": "skipped_external", "maxEnqueue": max_enq, "dispatched": False}
        elif effective_mode == "external":
            return {"mode": "skipped_external", "maxEnqueue": max_enq, "dispatched": False}

        res = self.run_auto_poll_once(max_enqueue=max_enq)
        st = self.store.get_auto_poll_state()
        st.last_poll_at = utc_now_iso()
        st.last_poll_result = {"scanned": int(res["scanned"]), "enqueued": int(res["enqueued"])}
        self.store.save_auto_poll_state(st)
        return {
            "mode": "local",
            "maxEnqueue": max_enq,
            "scanned": int(res["scanned"]),
            "enqueued": int(res["enqueued"]),
        }

