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
    update_published_telegram_post,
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
        next_has_audio = rel.has_audio or bool(
            record.file_size_bytes > 0 and record.telegram_audio_message_id
        )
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
                with self.scraper.role_scope("tracked"):
                    details = self.scraper.fetch_tracklist_details(
                        rel.url, force_refresh=not next_has_tc
                    )
                self.store.save_tracklist_details(details)
            except RateLimitError as exc:
                logger.warning(
                    "Tracked release rate-limited tracklist=%s cached=%s: %s",
                    rel.tracklist_id,
                    cached_details is not None,
                    exc,
                )
                if cached_details is None:
                    return "rate_limited"
                details = cached_details
            except Exception as exc:
                logger.warning(
                    "Tracked release scrape failed tracklist=%s cached=%s: %s",
                    rel.tracklist_id,
                    cached_details is not None,
                    exc,
                )
                if cached_details is None:
                    return "skipped"
                details = cached_details

        next_record = record
        manual_cues = self.store.get_cue_points(rel.tracklist_id)
        manual_tracks: list[TrackItem] = []
        manual_cue_status = ""
        if (
            manual_cues
            and isinstance(manual_cues.get("tracks"), list)
            and manual_cues["tracks"]
        ):
            manual_tracks = [
                TrackItem.from_dict(t)
                for t in manual_cues["tracks"]
                if isinstance(t, dict)
            ]
            if manual_tracks:
                manual_cue_status = str(manual_cues.get("cueStatus") or "manual")
                details.tracks = manual_tracks
                next_has_tc = next_has_tc or has_tracklist_timecodes(manual_tracks)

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
                    try:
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
                                forward_resolver=lambda ch_id, msg_id: (
                                    self.store.resolve_telegram_forward(
                                        ch_id, msg_id, timeout_s=45.0
                                    )
                                ),
                            )
                            with self.store.transaction():
                                next_record = (
                                    self.store.update_history_record(
                                        rel.tracklist_id,
                                        bitrateKbps=prep.bitrate_kbps,
                                        fileSizeBytes=prep.total_size_bytes,
                                        durationSeconds=prep.duration_seconds,
                                        sourcePlatform=prep.source_platform,
                                        tracks=[
                                            t.to_dict()
                                            for t in (
                                                manual_tracks
                                                or details.tracks
                                                or next_record.tracks
                                                or []
                                            )
                                        ],
                                        trackCount=len(manual_tracks or details.tracks)
                                        if (manual_tracks or details.tracks)
                                        else next_record.track_count,
                                        cueStatus=(
                                            manual_cue_status
                                            if manual_tracks
                                            else compute_cue_status(
                                                details.tracks
                                                or next_record.tracks
                                                or []
                                            )
                                        ),
                                        telegramChannelId=attached["channelId"],
                                        telegramAudioMessageId=attached.get(
                                            "audioMessageId"
                                        ),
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
                                if next_has_audio and next_has_tc:
                                    self.store.remove_tracked_release(rel.tracklist_id)
                                else:
                                    rel.has_audio = next_has_audio
                                    rel.has_timecodes = next_has_tc
                                    rel.telegram_audio_message_id = (
                                        next_record.telegram_audio_message_id
                                    )
                                    rel.telegram_tracklist_target = (
                                        next_record.telegram_tracklist_target
                                    )
                                    self.store.save_tracked_release(rel)
                    finally:
                        for temp_f in (
                            *prep.audio_paths,
                            prep.cover_hq_path,
                            prep.thumb_path,
                        ):
                            if temp_f:
                                Path(temp_f).unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning(
                        "Tracked audio attach failed for %s: %s",
                        rel.tracklist_id,
                        exc,
                        exc_info=True,
                    )

        if not next_has_tc and has_tracklist_timecodes(details.tracks):
            try:
                hdr_html, tracklist_html, full_caption_html = build_telegram_post_texts(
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
                    if len(full_caption_html) <= 1024:
                        target_placement = "audio_caption"
                    else:
                        compacted, _ = compact_tracks_text(full_caption_html, 1010)
                        if len(compacted) <= 1024:
                            full_caption_html = compacted
                            target_placement = "audio_caption"
                        else:
                            target_placement = "messages"

                if tracklist_html and (
                    next_record.telegram_tracklist_target or target_placement
                ):
                    tg_upd = update_published_telegram_post(
                        token=token,
                        channel_id=next_record.telegram_channel_id or channel_id,
                        record=next_record,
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
                                trackCount=len(manual_tracks or details.tracks),
                                tracks=[
                                    t.to_dict() for t in (manual_tracks or details.tracks)
                                ],
                                cueStatus=(
                                    manual_cue_status
                                    if manual_tracks
                                    else compute_cue_status(details.tracks)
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
                            or next_record
                        )
                        next_has_tc = True
                        if next_has_audio and next_has_tc:
                            self.store.remove_tracked_release(rel.tracklist_id)
                        else:
                            rel.has_audio = next_has_audio
                            rel.has_timecodes = next_has_tc
                            rel.telegram_audio_message_id = (
                                next_record.telegram_audio_message_id
                            )
                            rel.telegram_tracklist_target = (
                                next_record.telegram_tracklist_target
                            )
                            self.store.save_tracked_release(rel)
            except Exception as exc:
                logger.warning(
                    "Tracked timecode update failed for %s: %s",
                    rel.tracklist_id,
                    exc,
                    exc_info=True,
                )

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
        should_stop: Callable[[], bool] | None = None,
        wait_fn: Callable[[float], Any] | None = None,
    ) -> None:
        token, channel_id = self.store.get_telegram_credentials()
        if not token or not channel_id or int(limit) <= 0:
            return
        if should_stop is not None and should_stop():
            return
        due = self.get_due_tracked_releases(
            limit=max(1, min(10, int(limit))),
            min_age_seconds=max(3600, int(min_age_seconds)),
            touch_updated_at=False,
        )
        from backend.core import inc_tracked_check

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
