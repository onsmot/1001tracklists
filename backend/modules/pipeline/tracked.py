"""Follow-up tracked releases mixin for :class:`JobRunner`."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from pathlib import Path

from typing import Any

from backend.core import (
    TrackedRelease,
    TrackItem,
    TracklistDetails,
    inc_tracked_check,
    parse_iso_timestamp,
)
from backend.modules.audio import (
    download_and_prepare_audio,
    search_external_media_sources,
)
from backend.modules.catalog import RateLimitError, ScraperClient
from backend.modules.delivery import (
    attach_audio_to_published_post,
    build_telegram_post_texts,
    compact_tracks_text,
    has_tracklist_timecodes,
    is_plexamp_configured,
    publish_to_plexamp,
    update_published_telegram_post,
    write_set_lrc_to_plexamp,
)
from backend.storage import LocalStore

from .helpers import compute_cue_status

logger = logging.getLogger("tracked")


class TrackedReleasesMixin:
    """Checks published sets missing audio or timecodes and updates Telegram posts in place."""

    store: LocalStore
    scraper: ScraperClient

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

    def _persist_tracked_state(
        self,
        rel: TrackedRelease,
        record: Any,
        *,
        has_audio: bool,
        has_tc: bool,
    ) -> None:
        if has_audio and has_tc:
            self.store.remove_tracked_release(rel.tracklist_id)
            return
        rel.has_audio = has_audio
        rel.has_timecodes = has_tc
        rel.telegram_audio_message_id = record.telegram_audio_message_id
        rel.telegram_tracklist_target = record.telegram_tracklist_target
        self.store.save_tracked_release(rel)

    def _load_tracked_details(
        self,
        rel: TrackedRelease,
        *,
        next_has_tc: bool,
        details_override: TracklistDetails | None,
        allow_remote_scrape: bool,
    ) -> tuple[TracklistDetails | None, str]:
        cached_details = self.store.get_cached_tracklist_details(rel.tracklist_id)
        if details_override is not None:
            self.store.save_tracklist_details(details_override)
            return details_override, ""
        if next_has_tc and cached_details is not None:
            return cached_details, ""
        if not allow_remote_scrape:
            return (cached_details, "") if cached_details is not None else (None, "skipped")
        if self.scraper.rate_limit_remaining_seconds() > 0:
            return (
                (cached_details, "")
                if cached_details is not None
                else (None, "rate_limited")
            )
        try:
            with self.scraper.role_scope("tracked"):
                details = self.scraper.fetch_tracklist_details(
                    rel.url, force_refresh=not next_has_tc
                )
            self.store.save_tracklist_details(details)
            return details, ""
        except RateLimitError as exc:
            logger.warning(
                "Tracked release rate-limited tracklist=%s cached=%s: %s",
                rel.tracklist_id,
                cached_details is not None,
                exc,
            )
            return (
                (cached_details, "")
                if cached_details is not None
                else (None, "rate_limited")
            )
        except Exception as exc:
            logger.warning(
                "Tracked release scrape failed tracklist=%s cached=%s: %s",
                rel.tracklist_id,
                cached_details is not None,
                exc,
            )
            return (cached_details, "") if cached_details is not None else (None, "skipped")

    def _load_manual_cues(self, tracklist_id: str) -> tuple[list[TrackItem], str]:
        manual_cues = self.store.get_cue_points(tracklist_id)
        raw_tracks = manual_cues.get("tracks") if manual_cues else None
        if not isinstance(raw_tracks, list) or not raw_tracks:
            return [], ""
        tracks = [TrackItem.from_dict(t) for t in raw_tracks if isinstance(t, dict)]
        if not tracks:
            return [], ""
        return tracks, str(manual_cues.get("cueStatus") or "manual")

    def _try_attach_tracked_audio(
        self,
        *,
        rel: TrackedRelease,
        record: Any,
        details: TracklistDetails,
        effective_tracks: list[TrackItem],
        manual_tracks: list[TrackItem],
        manual_cue_status: str,
        token: str,
        channel_id: str,
        settings: Any,
        mt_creds: dict[str, Any] | None,
        next_has_tc: bool,
    ) -> tuple[Any, bool, bool]:
        candidate_sources = [s for s in details.media_sources if s.downloadable]
        if not candidate_sources:
            candidate_sources = search_external_media_sources(
                title=details.set_title or details.title,
                performer=details.performer,
                date=details.date or record.date or "",
                duration=details.duration,
                proxy_url=self.scraper.proxy_url,
            )
        if not candidate_sources:
            return record, False, next_has_tc

        temp_id = f"upd_{rel.tracklist_id}_{int(time.time() * 1000)}"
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
        except Exception as exc:
            logger.warning(
                "Tracked audio attach failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False, next_has_tc

        try:
            if not prep.audio_paths:
                return record, False, next_has_tc
            attached = attach_audio_to_published_post(
                token=token,
                channel_id=record.telegram_channel_id or channel_id,
                record=record,
                details=details,
                audio_paths=prep.audio_paths,
                thumb_path=prep.thumb_path,
                duration_seconds=prep.duration_seconds,
                settings=settings,
                mtproto=mt_creds,
                on_session_updated=self.store.update_mtproto_session,
                forward_resolver=lambda ch_id, msg_id: (
                    self.store.resolve_telegram_forward(ch_id, msg_id, timeout_s=45.0)
                ),
            )
            updated_tracks = effective_tracks or record.tracks or []
            resolved_tc = next_has_tc or has_tracklist_timecodes(effective_tracks)
            with self.store.transaction():
                next_record = (
                    self.store.update_history_record(
                        rel.tracklist_id,
                        bitrateKbps=prep.bitrate_kbps,
                        fileSizeBytes=prep.total_size_bytes,
                        durationSeconds=prep.duration_seconds,
                        sourcePlatform=prep.source_platform,
                        tracks=[t.to_dict() for t in updated_tracks],
                        trackCount=len(effective_tracks)
                        if effective_tracks
                        else record.track_count,
                        cueStatus=(
                            manual_cue_status
                            if manual_tracks
                            else compute_cue_status(updated_tracks)
                        ),
                        telegramChannelId=attached["channelId"],
                        telegramAudioMessageId=attached.get("audioMessageId"),
                        telegramTracklistTarget=(
                            attached["tracklistTarget"].to_dict()
                            if attached.get("tracklistTarget")
                            else None
                        ),
                    )
                    or record
                )
                self._persist_tracked_state(
                    rel, next_record, has_audio=True, has_tc=resolved_tc
                )
            return next_record, True, resolved_tc
        except Exception as exc:
            logger.warning(
                "Tracked audio attach failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False, next_has_tc
        finally:
            for temp_f in (*prep.audio_paths, prep.cover_hq_path, prep.thumb_path):
                if temp_f:
                    Path(temp_f).unlink(missing_ok=True)

    def _try_update_tracked_timecodes(
        self,
        *,
        rel: TrackedRelease,
        record: Any,
        details: TracklistDetails,
        effective_tracks: list[TrackItem],
        manual_tracks: list[TrackItem],
        manual_cue_status: str,
        token: str,
        channel_id: str,
        settings: Any,
        next_has_audio: bool,
    ) -> tuple[Any, bool]:
        try:
            hdr_html, tracklist_html, full_caption_html = build_telegram_post_texts(
                url=record.tracklist_url,
                date=details.date or record.date or "",
                genres=details.genres or record.genres,
                tracks=effective_tracks,
                settings=settings,
                title=details.title or record.title,
            )
            target_placement: str | None = None
            if record.publish_mode == "photo_then_audio":
                target_placement = "messages"
            elif record.telegram_audio_message_id and tracklist_html:
                if len(full_caption_html) <= 1024:
                    target_placement = "audio_caption"
                else:
                    compacted, _ = compact_tracks_text(full_caption_html, 1010)
                    if len(compacted) <= 1024:
                        full_caption_html = compacted
                        target_placement = "audio_caption"
                    else:
                        target_placement = "messages"

            if not tracklist_html or not (
                record.telegram_tracklist_target or target_placement
            ):
                return record, False

            tg_upd = update_published_telegram_post(
                token=token,
                channel_id=record.telegram_channel_id or channel_id,
                record=record,
                tracklist_html=tracklist_html,
                full_caption_html=full_caption_html,
                header_html=hdr_html,
                target_placement=target_placement,
                reply_to_resolver=lambda ch_id, msg_id: (
                    int(fwd[1])
                    if (fwd := self.store.get_telegram_forward(ch_id, msg_id))
                    else None
                ),
            )
            with self.store.transaction():
                next_record = (
                    self.store.update_history_record(
                        rel.tracklist_id,
                        trackCount=len(effective_tracks),
                        tracks=[t.to_dict() for t in effective_tracks],
                        cueStatus=(
                            manual_cue_status
                            if manual_tracks
                            else compute_cue_status(effective_tracks)
                        ),
                        telegramChannelId=tg_upd["channelId"],
                        telegramPhotoMessageId=tg_upd.get("photoMessageId"),
                        telegramAudioMessageId=tg_upd.get("audioMessageId"),
                        telegramTracklistTarget=(
                            tg_upd["tracklistTarget"].to_dict()
                            if tg_upd.get("tracklistTarget")
                            else None
                        ),
                    )
                    or record
                )
                self._persist_tracked_state(
                    rel, next_record, has_audio=next_has_audio, has_tc=True
                )
            return next_record, True
        except Exception as exc:
            logger.warning(
                "Tracked timecode update failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False

    def _process_plexamp_tracked_release(
        self,
        *,
        rel: TrackedRelease,
        record: Any,
        details: TracklistDetails,
        effective_tracks: list[TrackItem],
        manual_tracks: list[TrackItem] | None,
        manual_cue_status: str,
        settings: Any,
        next_has_audio: bool,
        next_has_tc: bool,
    ) -> str:
        next_record = record
        if not next_has_audio:
            next_record, next_has_audio, next_has_tc = (
                self._try_attach_plexamp_audio(
                    rel=rel,
                    record=record,
                    details=details,
                    effective_tracks=effective_tracks,
                    manual_tracks=manual_tracks,
                    manual_cue_status=manual_cue_status,
                    settings=settings,
                    next_has_tc=next_has_tc,
                )
            )
        elif not next_has_tc and has_tracklist_timecodes(effective_tracks):
            next_record, next_has_tc = self._try_update_plexamp_timecodes(
                rel=rel,
                record=record,
                details=details,
                effective_tracks=effective_tracks,
                manual_tracks=manual_tracks,
                manual_cue_status=manual_cue_status,
                next_has_audio=next_has_audio,
            )

        self._persist_tracked_state(
            rel, next_record, has_audio=next_has_audio, has_tc=next_has_tc
        )
        return "resolved" if (next_has_audio and next_has_tc) else "updated"

    def _try_attach_plexamp_audio(
        self,
        *,
        rel: TrackedRelease,
        record: Any,
        details: TracklistDetails,
        effective_tracks: list[TrackItem],
        manual_tracks: list[TrackItem] | None,
        manual_cue_status: str,
        settings: Any,
        next_has_tc: bool,
    ) -> tuple[Any, bool, bool]:
        candidate_sources = [s for s in details.media_sources if s.downloadable]
        if not candidate_sources:
            candidate_sources = search_external_media_sources(
                title=details.set_title or details.title,
                performer=details.performer,
                date=details.date or record.date or "",
                duration=details.duration,
                proxy_url=self.scraper.proxy_url,
            )
        if not candidate_sources:
            return record, False, next_has_tc

        temp_id = f"upd_{rel.tracklist_id}_{int(time.time() * 1000)}"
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
                allow_large_mtproto=True,
                youtube_cookies_path=self.store.get_youtube_cookies_path(),
                mixcloud_cookies_path=self.store.get_mixcloud_cookies_path(),
                proxy_url=self.scraper.proxy_url,
                data_dir=self.store.data_dir,
            )
        except Exception as exc:
            logger.warning(
                "Tracked Plexamp audio publish failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False, next_has_tc

        try:
            if not prep.audio_paths:
                return record, False, next_has_tc
            publish_to_plexamp(
                details=details,
                audio_paths=prep.audio_paths,
                cover_hq_path=prep.cover_hq_path,
            )
            resolved_tc = next_has_tc or has_tracklist_timecodes(effective_tracks)
            tracks_payload = effective_tracks or record.tracks or []
            with self.store.transaction():
                next_record = (
                    self.store.update_history_record(
                        rel.tracklist_id,
                        bitrateKbps=prep.bitrate_kbps,
                        fileSizeBytes=prep.total_size_bytes,
                        durationSeconds=prep.duration_seconds,
                        sourcePlatform=prep.source_platform,
                        tracks=[t.to_dict() for t in tracks_payload],
                        trackCount=len(effective_tracks)
                        if effective_tracks
                        else record.track_count,
                        cueStatus=(
                            manual_cue_status
                            if manual_tracks
                            else compute_cue_status(tracks_payload)
                        ),
                    )
                    or record
                )
                self._persist_tracked_state(
                    rel, next_record, has_audio=True, has_tc=resolved_tc
                )
            return next_record, True, resolved_tc
        except Exception as exc:
            logger.warning(
                "Tracked Plexamp audio publish failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False, next_has_tc
        finally:
            for temp_f in (*prep.audio_paths, prep.cover_hq_path, prep.thumb_path):
                if temp_f:
                    Path(temp_f).unlink(missing_ok=True)

    def _try_update_plexamp_timecodes(
        self,
        *,
        rel: TrackedRelease,
        record: Any,
        details: TracklistDetails,
        effective_tracks: list[TrackItem],
        manual_tracks: list[TrackItem] | None,
        manual_cue_status: str,
        next_has_audio: bool,
    ) -> tuple[Any, bool]:
        try:
            lrc_path = write_set_lrc_to_plexamp(
                details=details, tracks=effective_tracks
            )
            if lrc_path is None:
                return record, False
            with self.store.transaction():
                next_record = (
                    self.store.update_history_record(
                        rel.tracklist_id,
                        trackCount=len(effective_tracks),
                        tracks=[t.to_dict() for t in effective_tracks],
                        cueStatus=(
                            manual_cue_status
                            if manual_tracks
                            else compute_cue_status(effective_tracks)
                        ),
                    )
                    or record
                )
                self._persist_tracked_state(
                    rel, next_record, has_audio=next_has_audio, has_tc=True
                )
            return next_record, True
        except Exception as exc:
            logger.warning(
                "Tracked Plexamp .lrc update failed for %s: %s",
                rel.tracklist_id,
                exc,
                exc_info=True,
            )
            return record, False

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
        use_plexamp = is_plexamp_configured()
        token, channel_id = self.store.get_telegram_credentials()
        if not use_plexamp and (not token or not channel_id):
            return "skipped"

        record = self.store.get_history_record(rel.tracklist_id)
        if not record:
            self.store.remove_tracked_release(rel.tracklist_id)
            return "skipped"

        settings = self.store.get_settings()
        mt_creds = self.store.get_mtproto_credentials()
        next_has_audio = rel.has_audio or bool(
            record.file_size_bytes > 0
            and (record.publish_mode == "plexamp" or record.telegram_audio_message_id)
        )
        next_has_tc = rel.has_timecodes or has_tracklist_timecodes(record.tracks or [])

        details, early_status = self._load_tracked_details(
            rel,
            next_has_tc=next_has_tc,
            details_override=details_override,
            allow_remote_scrape=allow_remote_scrape,
        )
        if details is None:
            return early_status

        manual_tracks, manual_cue_status = self._load_manual_cues(rel.tracklist_id)
        effective_tracks = manual_tracks or list(details.tracks)
        if manual_tracks:
            next_has_tc = next_has_tc or has_tracklist_timecodes(manual_tracks)

        # Keep details.tracks untouched on the caller's/cached object; pass effective_tracks.
        effective_details = (
            TracklistDetails(**{**details.__dict__, "tracks": effective_tracks})
            if manual_tracks
            else details
        )
        next_record = record

        has_tg = bool(token and channel_id)
        plexamp_only = use_plexamp and (
            not has_tg or (record.publish_mode == "plexamp" and not record.telegram_message_id)
        )
        if plexamp_only:
            return self._process_plexamp_tracked_release(
                rel=rel,
                record=record,
                details=effective_details,
                effective_tracks=effective_tracks,
                manual_tracks=manual_tracks,
                manual_cue_status=manual_cue_status,
                settings=settings,
                next_has_audio=next_has_audio,
                next_has_tc=next_has_tc,
            )

        if use_plexamp and next_has_audio and not next_has_tc and has_tracklist_timecodes(effective_tracks):
            try:
                write_set_lrc_to_plexamp(
                    details=effective_details, tracks=effective_tracks
                )
            except Exception as exc:
                logger.warning(
                    "Tracked Plexamp .lrc sync failed for %s: %s",
                    rel.tracklist_id,
                    exc,
                    exc_info=True,
                )

        if not next_has_audio:
            next_record, next_has_audio, next_has_tc = self._try_attach_tracked_audio(
                rel=rel,
                record=next_record,
                details=effective_details,
                effective_tracks=effective_tracks,
                manual_tracks=manual_tracks,
                manual_cue_status=manual_cue_status,
                token=token,
                channel_id=channel_id,
                settings=settings,
                mt_creds=mt_creds,
                next_has_tc=next_has_tc,
            )

        if not next_has_tc and has_tracklist_timecodes(effective_tracks):
            next_record, next_has_tc = self._try_update_tracked_timecodes(
                rel=rel,
                record=next_record,
                details=effective_details,
                effective_tracks=effective_tracks,
                manual_tracks=manual_tracks,
                manual_cue_status=manual_cue_status,
                token=token,
                channel_id=channel_id,
                settings=settings,
                next_has_audio=next_has_audio,
            )

        self._persist_tracked_state(
            rel, next_record, has_audio=next_has_audio, has_tc=next_has_tc
        )
        return "resolved" if (next_has_audio and next_has_tc) else "updated"

    def run_tracked_releases_check_once(
        self,
        *,
        allow_remote_scrape: bool = True,
        limit: int = 3,
        min_age_seconds: int = 6 * 3600,
        should_stop: Callable[[], bool] | None = None,
        wait_fn: Callable[[float], Any] | None = None,
    ) -> None:
        token, channel_id = self.store.get_telegram_credentials()
        if (not is_plexamp_configured() and (not token or not channel_id)) or int(
            limit
        ) <= 0:
            return
        if should_stop is not None and should_stop():
            return
        due = self.get_due_tracked_releases(
            limit=max(1, min(10, int(limit))),
            min_age_seconds=max(3600, int(min_age_seconds)),
            touch_updated_at=False,
        )
        for idx, rel in enumerate(due):
            if should_stop is not None and should_stop():
                break
            outcome = self.process_tracked_release(
                rel, allow_remote_scrape=allow_remote_scrape
            )
            inc_tracked_check(outcome)
            if outcome == "rate_limited":
                break
            if idx + 1 < len(due):
                if (
                    allow_remote_scrape
                    and self.scraper.rate_limit_remaining_seconds() > 0
                ):
                    break
                if should_stop is not None and should_stop():
                    break
                delay_s = random.uniform(60.0, 120.0)
                if wait_fn is not None:
                    wait_fn(delay_s)
                else:
                    time.sleep(delay_s)
