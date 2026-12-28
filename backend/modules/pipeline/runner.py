"""JobRunner: durable SQLite queue preserving direct 1001Tracklists order with failure isolation,
per-job retries, and expanded multi-platform audio search.

Composed from focused modules:
    - :mod:`backend.modules.pipeline.helpers` — pure media-source, cue-status, and Last Added batch helpers
    - :mod:`backend.modules.pipeline.intake` — Worker 1 (Collector/Intake) & Worker 2 (Enricher) mixin
    - :mod:`backend.modules.pipeline.tracked` — follow-up tracked releases mixin
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from backend.core import (
    MediaSource,
    PublishedRecord,
    PublishJob,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
    utc_now_iso,
)
from backend.core import iso_after_seconds as _iso_after_seconds
from backend.modules.audio import (
    download_and_prepare_audio,
    prepare_artwork_files,
    sanitize_job_file_id,
    search_external_media_sources,
)
from backend.modules.catalog import (
    RateLimitError,
    ScraperClient,
    split_performer_and_title,
)
from backend.modules.delivery import (
    format_network_error,
    has_tracklist_timecodes,
    is_plexamp_configured,
    publish_to_plexamp,
    publish_to_telegram,
)
from backend.storage import LocalStore

from .helpers import (
    build_custom_media_source as _build_custom_media_source,
)
from .helpers import (
    build_last_added_chronological_batch,
    compute_cue_status,
)
from .intake import JobIntakeMixin
from .tracked import TrackedReleasesMixin

logger = logging.getLogger("jobRunner")


class JobRunner(JobIntakeMixin, TrackedReleasesMixin):
    """Orchestrates scrape -> multi-platform audio search/download -> Telegram -> SQLite WAL store."""

    def __init__(self, store: LocalStore, scraper: ScraperClient) -> None:
        self.store = store
        self.scraper = scraper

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
            on_stage=lambda st, txt: self._update_job(
                job_id, status=st, progress_text=txt
            ),
        )

        downloadable = [s for s in media_sources if s.downloadable]
        first_err: Exception | None = None

        if downloadable or custom_audio_url:
            try:
                return download_and_prepare_audio(media_sources=media_sources, **common)
            except Exception as exc:
                first_err = exc
                logger.info(
                    "Primary sources failed for %s, trying expanded multi-platform search: %s",
                    details.id,
                    exc,
                )

        self._update_job(
            job_id,
            status="downloading",
            progress_text="Поиск аудио на HearThis, SoundCloud, Mixcloud, Apple Podcasts, YouTube...",
        )
        existing_urls = {s.url for s in media_sources}
        effective_duration = details.duration
        if not effective_duration:
            cue_vals = [
                int(t.cue_seconds)
                for t in (details.tracks or [])
                if t.cue_seconds is not None and t.cue_seconds > 0
            ]
            if cue_vals:
                effective_duration = str(max(cue_vals) + 180)
        extra_sources = search_external_media_sources(
            title=details.set_title or details.title,
            performer=details.performer,
            date=details.date,
            duration=effective_duration,
            proxy_url=self.scraper.proxy_url,
            existing_urls=existing_urls,
        )
        if extra_sources:
            logger.info(
                "Found %s external audio candidate(s) for %s: %s",
                len(extra_sources),
                details.id,
                ", ".join(f"{s.platform}:{s.url}" for s in extra_sources),
            )
            return download_and_prepare_audio(media_sources=extra_sources, **common)

        if first_err is not None:
            raise first_err
        raise RuntimeError(
            "Аудиопоток не найден ни на странице 1001Tracklists, ни на внешних площадках."
        )

    def _resolve_job_details(
        self, job: PublishJob, cached_details: TracklistDetails | None
    ) -> TracklistDetails:
        if cached_details is not None:
            self._update_job(
                job.id,
                status="downloading",
                progress_text="Треклист и ссылки уже в базе — перехожу к аудио...",
                next_retry_at=None,
                lease_until=None,
            )
            return cached_details

        self._update_job(
            job.id,
            status="scraping",
            progress_text="Разовый сбор треклиста, таймкодов и медиассылок...",
            next_retry_at=None,
        )
        try:
            with self.scraper.role_scope("publisher"):
                details = self.scraper.fetch_tracklist_details(job.tracklist_url)
            self.store.save_tracklist_details(details)
            return details
        except RateLimitError:
            if not job.custom_audio_url:
                raise
            fb_title = job.title or "DJ Set"
            perf, s_title = split_performer_and_title(fb_title)
            return TracklistDetails(
                id=job.tracklist_id,
                url=job.tracklist_url,
                title=fb_title,
                performer=job.performer or perf,
                set_title=s_title,
                artwork_url=job.artwork_url or "",
            )

    def _apply_manual_cues(self, details: TracklistDetails, fallback_id: str) -> str:
        manual_cues = self.store.get_cue_points(details.id or fallback_id)
        if (
            manual_cues
            and isinstance(manual_cues.get("tracks"), list)
            and manual_cues["tracks"]
        ):
            details.tracks = [
                TrackItem.from_dict(t)
                for t in manual_cues["tracks"]
                if isinstance(t, dict)
            ]
            return str(manual_cues.get("cueStatus") or "manual")
        return compute_cue_status(details.tracks)

    def _prepare_job_media(
        self,
        *,
        job: PublishJob,
        details: TracklistDetails,
        media_sources: list[MediaSource],
        eff_art: str,
        use_mtproto: bool,
        dl_dir: Path,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "audio_paths": [],
            "total_size_bytes": 0,
            "bitrate_kbps": 192,
            "duration_seconds": 3600,
            "source_platform": "direct",
            "cover_hq_path": None,
            "thumb_path": None,
            "audio_warning": None,
        }
        try:
            prep = self._download_with_expanded_search(
                job_id=job.id,
                details=details,
                media_sources=media_sources,
                audio_format=job.format,
                artwork_url=eff_art,
                use_mtproto=use_mtproto,
                custom_audio_url=job.custom_audio_url,
            )
            result.update(
                audio_paths=prep.audio_paths,
                total_size_bytes=prep.total_size_bytes,
                bitrate_kbps=prep.bitrate_kbps,
                duration_seconds=prep.duration_seconds,
                source_platform=prep.source_platform,
                cover_hq_path=prep.cover_hq_path,
                thumb_path=prep.thumb_path,
            )
        except Exception as audio_exc:
            token, channel_id = self.store.get_telegram_credentials()
            has_tg = bool(token and channel_id)
            if not job.send_to_telegram or (is_plexamp_configured() and not has_tg):
                raise
            warning = str(audio_exc)
            result["audio_warning"] = warning
            from backend.core import inc_audio_fallback_no_audio

            inc_audio_fallback_no_audio()
            logger.warning(
                "Audio unavailable for %s, publishing post without audio and continuing queue: %s",
                details.id,
                warning,
            )
            if eff_art:
                cover_hq_path, thumb_path = prepare_artwork_files(
                    eff_art, sanitize_job_file_id(job.id), dl_dir
                )
                result["cover_hq_path"] = cover_hq_path
                result["thumb_path"] = thumb_path

        self._update_job(
            job.id,
            file_size_bytes=result["total_size_bytes"],
            bitrate_kbps=result["bitrate_kbps"],
            duration_seconds=result["duration_seconds"],
            source_platform=result["source_platform"],
            download_ready=len(result["audio_paths"]) > 0,
        )
        return result

    def _publish_and_record(
        self,
        *,
        job: PublishJob,
        details: TracklistDetails,
        media: dict[str, Any],
        eff_art: str,
        cue_status: str,
        settings: Any,
        mt_creds: dict[str, Any] | None,
    ) -> tuple[int | None, str | None]:
        audio_paths: list[str] = media["audio_paths"]
        total_size_bytes: int = media["total_size_bytes"]
        token, channel_id = self.store.get_telegram_credentials()
        has_tg = bool(token and channel_id)
        use_plexamp = is_plexamp_configured()

        if use_plexamp and not has_tg:
            self._update_job(
                job.id,
                status="uploading",
                progress_text=f"Публикация в Plexamp / TG Drive ({total_size_bytes / 1024 / 1024:.1f} МБ)...",
            )
            try:
                publish_to_plexamp(
                    details=details,
                    audio_paths=audio_paths,
                    cover_hq_path=media["cover_hq_path"],
                    on_progress=lambda txt: self._update_job(
                        job.id, status="uploading", progress_text=txt
                    ),
                )
                has_audio = len(audio_paths) > 0
                has_tc = has_tracklist_timecodes(details.tracks)
                with self.store.transaction():
                    self.store.save_history_record(
                        PublishedRecord(
                            id=job.id,
                            tracklist_id=details.id,
                            tracklist_url=details.url,
                            title=details.title,
                            performer=details.performer,
                            genres=details.genres,
                            date=details.date,
                            artwork_url=eff_art,
                            format=job.format,
                            bitrate_kbps=media["bitrate_kbps"],
                            file_size_bytes=total_size_bytes,
                            duration_seconds=media["duration_seconds"],
                            track_count=len(details.tracks),
                            source_platform=media["source_platform"],
                            publish_mode="plexamp",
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
                                updated_at=utc_now_iso(),
                            )
                        )
                    else:
                        self.store.remove_tracked_release(details.id)
                return None, None
            finally:
                for temp_f in (*audio_paths, media["cover_hq_path"], media["thumb_path"]):
                    if temp_f:
                        Path(temp_f).unlink(missing_ok=True)

        if not has_tg:
            raise RuntimeError("Telegram Bot Token или Channel ID не настроены.")

        if use_plexamp and audio_paths:
            self._update_job(
                job.id,
                status="uploading",
                progress_text=f"Публикация в Plexamp / TG Drive ({total_size_bytes / 1024 / 1024:.1f} МБ)...",
            )
            try:
                publish_to_plexamp(
                    details=details,
                    audio_paths=audio_paths,
                    cover_hq_path=media["cover_hq_path"],
                    on_progress=lambda txt: self._update_job(
                        job.id, status="uploading", progress_text=txt
                    ),
                )
            except Exception as plex_exc:
                logger.warning(
                    "Plexamp publish failed for %s (continuing to Telegram): %s",
                    details.id,
                    plex_exc,
                )

        self._update_job(
            job.id,
            status="uploading",
            progress_text=(
                f"Отправка в Telegram ({total_size_bytes / 1024 / 1024:.1f} МБ)..."
                if audio_paths
                else "Публикация релиза в Telegram (без аудио)..."
            ),
        )
        try:
            tg_res = publish_to_telegram(
                token=token,
                channel_id=channel_id,
                details=details,
                audio_paths=audio_paths,
                cover_hq_path=media["cover_hq_path"],
                thumb_path=media["thumb_path"],
                duration_seconds=media["duration_seconds"],
                publish_mode=job.publish_mode,
                settings=settings,
                mtproto=mt_creds,
                on_session_updated=self.store.update_mtproto_session,
                forward_resolver=lambda ch_id, msg_id: self.store.resolve_telegram_forward(
                    ch_id, msg_id, timeout_s=45.0
                ),
                on_progress=lambda txt: self._update_job(
                    job.id, status="uploading", progress_text=txt
                ),
            )
            tg_msg_id = tg_res["messageId"]
            tg_msg_url = tg_res.get("messageUrl")

            has_audio = len(audio_paths) > 0
            has_tc = has_tracklist_timecodes(details.tracks)
            # Commit history, seen-state, and tracked follow-up atomically so a crash
            # cannot leave a published post unrecorded or spuriously re-queued.
            with self.store.transaction():
                self.store.save_history_record(
                    PublishedRecord(
                        id=job.id,
                        tracklist_id=details.id,
                        tracklist_url=details.url,
                        title=details.title,
                        performer=details.performer,
                        genres=details.genres,
                        date=details.date,
                        artwork_url=eff_art,
                        format=job.format,
                        bitrate_kbps=media["bitrate_kbps"],
                        file_size_bytes=total_size_bytes,
                        duration_seconds=media["duration_seconds"],
                        track_count=len(details.tracks),
                        source_platform=media["source_platform"],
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
                            telegram_message_id=tg_res.get("audioMessageId")
                            or tg_msg_id,
                            telegram_audio_message_id=tg_res.get("audioMessageId"),
                            telegram_tracklist_target=tg_res.get("tracklistTarget"),
                            updated_at=utc_now_iso(),
                        )
                    )
                else:
                    self.store.remove_tracked_release(details.id)
            return tg_msg_id, tg_msg_url
        finally:
            # Always clean up transcoded media and artwork, even if upload or DB commit fails.
            for temp_f in (*audio_paths, media["cover_hq_path"], media["thumb_path"]):
                if temp_f:
                    Path(temp_f).unlink(missing_ok=True)

    def _handle_job_rate_limit(
        self, job: PublishJob, origin_status: str, exc: RateLimitError
    ) -> bool:
        cooldown_s = max(int(self.scraper.rate_limit_remaining_seconds()), 300)
        cooldown_min = max(1, (cooldown_s + 59) // 60)
        logger.warning(
            "Global 1001Tracklists anti-bot pause triggered on %s (%s, via=%s): %s; "
            "keeping job queued (retry_count=%s) and pausing queue for ~%s min",
            job.id,
            job.tracklist_id,
            self.scraper.route_label(),
            exc,
            job.retry_count,
            cooldown_min,
        )
        # Anti-bot blocks are global, not job defects: keep retry_count unchanged
        # and revert to origin_status so the queue pauses without losing order.
        self._update_job(
            job.id,
            status=origin_status,
            lease_until=None,
            next_retry_at=_iso_after_seconds(cooldown_s),
            progress_text=f"Пауза из-за антибота 1001Tracklists (повтор через ~{cooldown_min} мин, порядок сохранён)",
            error=str(exc),
        )
        return False

    def _handle_job_error(
        self, job: PublishJob, origin_status: str, exc: Exception
    ) -> bool:
        msg = format_network_error(exc) if "fetch" in str(exc).lower() else str(exc)
        next_attempt = int(job.retry_count or 0) + 1
        if next_attempt <= int(job.max_retries or 0):
            backoff_s = 60 * next_attempt
            retry_at = _iso_after_seconds(backoff_s)
            logger.warning(
                "Transient failure on job %s (%s), holding head-of-line for retry %s/%s in %ss: %s",
                job.id,
                job.tracklist_id,
                next_attempt,
                job.max_retries,
                backoff_s,
                msg,
            )
            # Hold the head-of-line slot on transient errors so later sets cannot overtake it.
            self._update_job(
                job.id,
                status=origin_status,
                lease_until=None,
                retry_count=next_attempt,
                next_retry_at=retry_at,
                progress_text=f"Ошибка ({next_attempt}/{job.max_retries}) — повтор через {backoff_s} сек (порядок сохранён)",
                error=msg,
            )
            return False
        logger.error(
            "Job %s (%s) permanently failed after %s attempt(s); advancing queue: %s",
            job.id,
            job.tracklist_id,
            next_attempt,
            msg,
        )
        self._update_job(
            job.id,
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

    def run_next_job(self) -> bool:
        """Process the head job in strict ``queue_order ASC`` (no overtaking)."""
        job = self.store.get_next_runnable_job(strict_head_of_line=True)
        if not job:
            return False
        cached_details = self.store.get_cached_tracklist_details(job.tracklist_id)
        # Only pause for 1001Tracklists cooldown if this job still needs a remote scrape.
        # Cached, ready, or custom-audio jobs can finish without hitting 1001Tracklists.
        if (
            not job.custom_audio_url
            and cached_details is None
            and job.status != "ready"
            and self.scraper.rate_limit_remaining_seconds() > 0
        ):
            return False

        origin_status = (
            "ready"
            if (cached_details is not None or job.status == "ready")
            else "queued"
        )
        dl_dir = self.store.data_dir / "downloads"
        logger.info(
            "Processing job %s (order=%s, status=%s, tl=%s): %s",
            job.id,
            job.queue_order,
            job.status,
            job.tracklist_id,
            job.title,
        )
        try:
            details = self._resolve_job_details(job, cached_details)
            cue_status = self._apply_manual_cues(details, job.tracklist_id)
            media_sources = (
                [
                    _build_custom_media_source(job.custom_audio_url),
                    *details.media_sources,
                ]
                if job.custom_audio_url
                else details.media_sources
            )
            eff_art = job.custom_artwork_url or details.artwork_url or job.artwork_url

            self._update_job(
                job.id,
                tracklist_id=details.id or job.tracklist_id,
                title=details.title,
                performer=details.performer,
                artwork_url=eff_art,
                track_count=len(details.tracks),
            )

            settings = self.store.get_settings()
            mt_creds = self.store.get_mtproto_credentials()
            token, channel_id = self.store.get_telegram_credentials()
            has_tg = bool(token and channel_id)
            use_plexamp = is_plexamp_configured()
            use_mtproto = (
                True
                if ((use_plexamp and not has_tg) or not job.send_to_telegram)
                else (mt_creds is not None)
            )
            media = self._prepare_job_media(
                job=job,
                details=details,
                media_sources=media_sources,
                eff_art=eff_art,
                use_mtproto=use_mtproto,
                dl_dir=dl_dir,
            )

            tg_msg_id: int | None = None
            tg_msg_url: str | None = None
            if job.send_to_telegram:
                tg_msg_id, tg_msg_url = self._publish_and_record(
                    job=job,
                    details=details,
                    media=media,
                    eff_art=eff_art,
                    cue_status=cue_status,
                    settings=settings,
                    mt_creds=mt_creds,
                )

            done_text = (
                "Опубликовано в Telegram и Plexamp"
                if (job.send_to_telegram and use_plexamp and has_tg)
                else (
                    "Опубликовано в Plexamp / TG Drive"
                    if (job.send_to_telegram and use_plexamp)
                    else (
                        "Опубликовано без аудио (поставлено в доотслеживание)"
                        if (job.send_to_telegram and media["audio_warning"])
                        else (
                            "Опубликовано в Telegram-канал"
                            if job.send_to_telegram
                            else "Аудиофайл готов к скачиванию"
                        )
                    )
                )
            )
            self._update_job(
                job.id,
                status="completed",
                progress_text=done_text,
                error=None,
                next_retry_at=None,
                telegram_message_id=tg_msg_id,
                telegram_message_url=tg_msg_url,
            )
            from backend.core import record_publish_success

            record_publish_success()
            logger.info(
                "Completed job %s (%s): %s%s",
                job.id,
                job.tracklist_id,
                job.title,
                " [without audio]" if media["audio_warning"] else "",
            )
            return True
        except RateLimitError as exc:
            return self._handle_job_rate_limit(job, origin_status, exc)
        except Exception as exc:
            return self._handle_job_error(job, origin_status, exc)


__all__ = [
    "JobRunner",
    "build_last_added_chronological_batch",
    "compute_cue_status",
]
