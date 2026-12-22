"""JobRunner: durable SQLite queue preserving direct 1001Tracklists order with failure isolation,
per-job retries, and expanded multi-platform audio search.

Composed from focused modules:
    - :mod:`worker.job_helpers` — pure media-source, cue-status, and Last Added batch helpers
    - :mod:`worker.job_intake` — Worker 1 (Collector/Intake) & Worker 2 (Enricher) mixin
    - :mod:`worker.job_tracked` — follow-up tracked releases mixin
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .job_helpers import (
    build_custom_media_source as _build_custom_media_source,
)
from .job_helpers import (
    build_last_added_chronological_batch,
    compute_cue_status,
)
from .job_intake import JobIntakeMixin
from .job_tracked import TrackedReleasesMixin
from .media import (
    download_and_prepare_audio,
    prepare_artwork_files,
    sanitize_job_file_id,
)
from .models import (
    MediaSource,
    PublishedRecord,
    TrackedRelease,
    TrackItem,
    TracklistDetails,
)
from .scraper import (
    RateLimitError,
    ScraperClient,
    split_performer_and_title,
)
from .search import search_external_media_sources
from .store import LocalStore
from .telegram import (
    format_network_error,
    has_tracklist_timecodes,
    publish_to_telegram,
)
from .utils import iso_after_seconds as _iso_after_seconds
from .utils import utc_now_iso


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
        print(
            f"[jobRunner] Processing job {job_id} (order={job.queue_order}, "
            f"status={job.status}, tl={job.tracklist_id}): {job.title}"
        )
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
                    f"[jobRunner] Transient failure on job {job_id} ({job.tracklist_id}), "
                    f"holding head-of-line for retry {next_attempt}/{job.max_retries} in {backoff_s}s: {msg}"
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
                f"[jobRunner] Job {job_id} ({job.tracklist_id}) permanently failed after {next_attempt} attempt(s); "
                f"advancing queue: {msg}"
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


__all__ = [
    "JobRunner",
    "build_last_added_chronological_batch",
    "compute_cue_status",
]
