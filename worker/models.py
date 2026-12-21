"""Data models and JSON serialization contracts matching shared/types.ts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

GENRE_OPTIONS: list[dict[str, str]] = [
    {"slug": "", "label": "Все жанры"},
    {"slug": "melodic-house-techno", "label": "Melodic House & Techno"},
    {"slug": "tech-house", "label": "Tech House"},
    {"slug": "house", "label": "House"},
    {"slug": "techno", "label": "Techno"},
    {"slug": "trance", "label": "Trance"},
    {"slug": "progressive-house", "label": "Progressive House"},
    {"slug": "drum-n-bass", "label": "Drum & Bass"},
    {"slug": "mainstage", "label": "Mainstage"},
    {"slug": "afro-house", "label": "Afro House"},
    {"slug": "deep-house", "label": "Deep House"},
    {"slug": "organic-house-downtempo", "label": "Organic House / Downtempo"},
    {"slug": "minimal-deeptech", "label": "Minimal / Deep Tech"},
    {"slug": "dubstep", "label": "Dubstep"},
    {"slug": "electro", "label": "Electro"},
    {"slug": "hard-dance", "label": "Hard Dance"},
    {"slug": "bass-house", "label": "Bass House"},
]


@dataclass
class TrackItem:
    position: str
    cue_seconds: int | None
    cue_formatted: str
    title: str
    label: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "position": self.position,
            "cueSeconds": self.cue_seconds,
            "cueFormatted": self.cue_formatted,
            "title": self.title,
        }
        if self.label:
            d["label"] = self.label
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TrackItem:
        cue_sec = raw.get("cueSeconds")
        if cue_sec is not None:
            try:
                cue_sec = int(float(cue_sec))
            except (TypeError, ValueError):
                cue_sec = None
        return cls(
            position=str(raw.get("position") or ""),
            cue_seconds=cue_sec,
            cue_formatted=str(raw.get("cueFormatted") or ""),
            title=str(raw.get("title") or ""),
            label=str(raw["label"]) if raw.get("label") else None,
        )


@dataclass
class MediaSource:
    platform: str
    url: str
    label: str
    downloadable: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "url": self.url,
            "label": self.label,
            "downloadable": bool(self.downloadable),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MediaSource:
        return cls(
            platform=str(raw.get("platform") or "direct"),
            url=str(raw.get("url") or ""),
            label=str(raw.get("label") or ""),
            downloadable=bool(raw.get("downloadable", True)),
        )


@dataclass
class TracklistSummary:
    id: str
    url: str
    title: str
    date: str = ""
    duration: str = ""
    ided_ratio: str = ""
    genres: str = ""
    artwork_url: str = ""
    platforms: list[str] = field(default_factory=list)
    has_downloadable_source: bool = False
    audio_status: str = "unknown"
    kicker: str | None = None
    published: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "date": self.date,
            "duration": self.duration,
            "idedRatio": self.ided_ratio,
            "genres": self.genres,
            "artworkUrl": self.artwork_url,
            "platforms": list(self.platforms),
            "hasDownloadableSource": bool(self.has_downloadable_source),
            "audioStatus": self.audio_status,
        }
        if self.kicker:
            d["kicker"] = self.kicker
        if self.published is not None:
            d["published"] = bool(self.published)
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TracklistSummary:
        return cls(
            id=str(raw.get("id") or ""),
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ""),
            kicker=str(raw["kicker"]) if raw.get("kicker") else None,
            date=str(raw.get("date") or ""),
            duration=str(raw.get("duration") or ""),
            ided_ratio=str(raw.get("idedRatio") or ""),
            genres=str(raw.get("genres") or ""),
            artwork_url=str(raw.get("artworkUrl") or ""),
            platforms=[str(p) for p in (raw.get("platforms") or [])],
            has_downloadable_source=bool(raw.get("hasDownloadableSource", False)),
            audio_status=str(raw.get("audioStatus") or "unknown"),
            published=raw.get("published"),
        )


@dataclass
class TracklistDetails:
    id: str
    url: str
    title: str
    performer: str
    set_title: str
    date: str = ""
    duration: str = ""
    genres: str = ""
    artwork_url: str = ""
    tracks: list[TrackItem] = field(default_factory=list)
    media_sources: list[MediaSource] = field(default_factory=list)
    partial_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "performer": self.performer,
            "setTitle": self.set_title,
            "date": self.date,
            "duration": self.duration,
            "genres": self.genres,
            "artworkUrl": self.artwork_url,
            "tracks": [t.to_dict() for t in self.tracks],
            "mediaSources": [s.to_dict() for s in self.media_sources],
        }
        if self.partial_reason:
            d["partialReason"] = self.partial_reason
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TracklistDetails:
        return cls(
            id=str(raw.get("id") or ""),
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ""),
            performer=str(raw.get("performer") or ""),
            set_title=str(raw.get("setTitle") or ""),
            date=str(raw.get("date") or ""),
            duration=str(raw.get("duration") or ""),
            genres=str(raw.get("genres") or ""),
            artwork_url=str(raw.get("artworkUrl") or ""),
            tracks=[TrackItem.from_dict(t) for t in (raw.get("tracks") or []) if isinstance(t, dict)],
            media_sources=[
                MediaSource.from_dict(s) for s in (raw.get("mediaSources") or []) if isinstance(s, dict)
            ],
            partial_reason=str(raw["partialReason"]) if raw.get("partialReason") else None,
        )


@dataclass
class TelegramTracklistTarget:
    chat_id: str
    placement: str  # 'audio_caption' | 'messages'
    message_ids: list[int] = field(default_factory=list)
    reply_to_message_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "chatId": self.chat_id,
            "placement": self.placement,
            "messageIds": [int(m) for m in self.message_ids],
        }
        if self.reply_to_message_id is not None:
            d["replyToMessageId"] = int(self.reply_to_message_id)
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TelegramTracklistTarget:
        reply_id = raw.get("replyToMessageId")
        return cls(
            chat_id=str(raw.get("chatId") or ""),
            placement=str(raw.get("placement") or "messages"),
            message_ids=[int(m) for m in (raw.get("messageIds") or [])],
            reply_to_message_id=int(reply_id) if reply_id is not None else None,
        )


@dataclass
class PublishJob:
    id: str
    tracklist_id: str
    tracklist_url: str
    title: str
    performer: str = ""
    artwork_url: str = ""
    format: str = "mp3"
    publish_mode: str = "photo_then_audio"
    send_to_telegram: bool = True
    status: str = "queued"
    progress_text: str = "В очереди на обработку..."
    error: str | None = None
    file_size_bytes: int | None = None
    bitrate_kbps: int | None = None
    duration_seconds: int | None = None
    download_ready: bool | None = None
    telegram_message_id: int | None = None
    telegram_message_url: str | None = None
    source_platform: str | None = None
    custom_audio_url: str | None = None
    custom_artwork_url: str | None = None
    track_count: int = 0
    queue_order: int = 0
    batch_id: str | None = None
    retry_count: int = 0
    max_retries: int = 2
    next_retry_at: str | None = None
    lease_until: str | None = None
    enrich_rate_limit_hits: int = 0
    enrich_prefer_local: bool = False
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "tracklistId": self.tracklist_id,
            "tracklistUrl": self.tracklist_url,
            "title": self.title,
            "performer": self.performer,
            "artworkUrl": self.artwork_url,
            "format": self.format,
            "publishMode": self.publish_mode,
            "sendToTelegram": bool(self.send_to_telegram),
            "status": self.status,
            "progressText": self.progress_text,
            "trackCount": int(self.track_count or 0),
            "queueOrder": int(self.queue_order or 0),
            "retryCount": int(self.retry_count or 0),
            "maxRetries": int(self.max_retries if self.max_retries is not None else 2),
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }
        if self.batch_id is not None:
            d["batchId"] = self.batch_id
        if self.next_retry_at is not None:
            d["nextRetryAt"] = self.next_retry_at
        if self.lease_until is not None:
            d["leaseUntil"] = self.lease_until
        if self.enrich_rate_limit_hits > 0:
            d["enrichRateLimitHits"] = int(self.enrich_rate_limit_hits)
        if self.enrich_prefer_local:
            d["enrichPreferLocal"] = True
        if self.error is not None:
            d["error"] = self.error
        if self.file_size_bytes is not None:
            d["fileSizeBytes"] = int(self.file_size_bytes)
        if self.bitrate_kbps is not None:
            d["bitrateKbps"] = int(self.bitrate_kbps)
        if self.duration_seconds is not None:
            d["durationSeconds"] = int(self.duration_seconds)
        if self.download_ready is not None:
            d["downloadReady"] = bool(self.download_ready)
        if self.telegram_message_id is not None:
            d["telegramMessageId"] = int(self.telegram_message_id)
        if self.telegram_message_url is not None:
            d["telegramMessageUrl"] = self.telegram_message_url
        if self.source_platform is not None:
            d["sourcePlatform"] = self.source_platform
        if self.custom_audio_url is not None:
            d["customAudioUrl"] = self.custom_audio_url
        if self.custom_artwork_url is not None:
            d["customArtworkUrl"] = self.custom_artwork_url
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PublishJob:
        return cls(
            id=str(raw.get("id") or ""),
            tracklist_id=str(raw.get("tracklistId") or ""),
            tracklist_url=str(raw.get("tracklistUrl") or ""),
            title=str(raw.get("title") or ""),
            performer=str(raw.get("performer") or ""),
            artwork_url=str(raw.get("artworkUrl") or ""),
            format=str(raw.get("format") or "mp3"),
            publish_mode=str(raw.get("publishMode") or "photo_then_audio"),
            send_to_telegram=bool(raw.get("sendToTelegram", True)),
            status=str(raw.get("status") or "queued"),
            progress_text=str(raw.get("progressText") or ""),
            error=str(raw["error"]) if raw.get("error") is not None else None,
            file_size_bytes=int(raw["fileSizeBytes"]) if raw.get("fileSizeBytes") is not None else None,
            bitrate_kbps=int(raw["bitrateKbps"]) if raw.get("bitrateKbps") is not None else None,
            duration_seconds=int(raw["durationSeconds"]) if raw.get("durationSeconds") is not None else None,
            download_ready=bool(raw["downloadReady"]) if raw.get("downloadReady") is not None else None,
            telegram_message_id=int(raw["telegramMessageId"]) if raw.get("telegramMessageId") is not None else None,
            telegram_message_url=str(raw["telegramMessageUrl"]) if raw.get("telegramMessageUrl") is not None else None,
            source_platform=str(raw["sourcePlatform"]) if raw.get("sourcePlatform") is not None else None,
            custom_audio_url=str(raw["customAudioUrl"]) if raw.get("customAudioUrl") is not None else None,
            custom_artwork_url=str(raw["customArtworkUrl"]) if raw.get("customArtworkUrl") is not None else None,
            track_count=int(raw.get("trackCount") or 0),
            queue_order=int(raw.get("queueOrder") or 0),
            batch_id=str(raw["batchId"]) if raw.get("batchId") is not None else None,
            retry_count=int(raw.get("retryCount") or 0),
            max_retries=int(raw.get("maxRetries") if raw.get("maxRetries") is not None else 2),
            next_retry_at=str(raw["nextRetryAt"]) if raw.get("nextRetryAt") is not None else None,
            lease_until=str(raw["leaseUntil"]) if raw.get("leaseUntil") is not None else None,
            enrich_rate_limit_hits=int(raw.get("enrichRateLimitHits") or 0),
            enrich_prefer_local=bool(raw.get("enrichPreferLocal", False)),
            created_at=str(raw.get("createdAt") or ""),
            updated_at=str(raw.get("updatedAt") or ""),
        )


@dataclass
class PublishedRecord:
    id: str
    tracklist_id: str
    tracklist_url: str
    title: str
    performer: str
    genres: str
    artwork_url: str
    format: str
    bitrate_kbps: int
    file_size_bytes: int
    duration_seconds: int
    track_count: int
    source_platform: str
    published_at: str
    date: str | None = None
    publish_mode: str | None = None
    telegram_channel_id: str | None = None
    telegram_message_id: int | None = None
    telegram_photo_message_id: int | None = None
    telegram_audio_message_id: int | None = None
    telegram_tracklist_target: TelegramTracklistTarget | None = None
    telegram_message_url: str | None = None
    tracks: list[TrackItem] | None = None
    cue_status: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "tracklistId": self.tracklist_id,
            "tracklistUrl": self.tracklist_url,
            "title": self.title,
            "performer": self.performer,
            "genres": self.genres,
            "artworkUrl": self.artwork_url,
            "format": self.format,
            "bitrateKbps": int(self.bitrate_kbps),
            "fileSizeBytes": int(self.file_size_bytes),
            "durationSeconds": int(self.duration_seconds),
            "trackCount": int(self.track_count),
            "sourcePlatform": self.source_platform,
            "publishedAt": self.published_at,
        }
        if self.date is not None:
            d["date"] = self.date
        if self.publish_mode is not None:
            d["publishMode"] = self.publish_mode
        if self.telegram_channel_id is not None:
            d["telegramChannelId"] = self.telegram_channel_id
        if self.telegram_message_id is not None:
            d["telegramMessageId"] = int(self.telegram_message_id)
        if self.telegram_photo_message_id is not None:
            d["telegramPhotoMessageId"] = int(self.telegram_photo_message_id)
        if self.telegram_audio_message_id is not None:
            d["telegramAudioMessageId"] = int(self.telegram_audio_message_id)
        if self.telegram_tracklist_target is not None:
            d["telegramTracklistTarget"] = self.telegram_tracklist_target.to_dict()
        if self.telegram_message_url is not None:
            d["telegramMessageUrl"] = self.telegram_message_url
        if self.tracks is not None:
            d["tracks"] = [t.to_dict() for t in self.tracks]
        if self.cue_status is not None:
            d["cueStatus"] = self.cue_status
        if self.updated_at is not None:
            d["updatedAt"] = self.updated_at
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PublishedRecord:
        target_raw = raw.get("telegramTracklistTarget")
        tracks_raw = raw.get("tracks")
        return cls(
            id=str(raw.get("id") or ""),
            tracklist_id=str(raw.get("tracklistId") or ""),
            tracklist_url=str(raw.get("tracklistUrl") or ""),
            title=str(raw.get("title") or ""),
            performer=str(raw.get("performer") or ""),
            genres=str(raw.get("genres") or ""),
            date=str(raw["date"]) if raw.get("date") is not None else None,
            artwork_url=str(raw.get("artworkUrl") or ""),
            format=str(raw.get("format") or "mp3"),
            bitrate_kbps=int(raw.get("bitrateKbps") or 0),
            file_size_bytes=int(raw.get("fileSizeBytes") or 0),
            duration_seconds=int(raw.get("durationSeconds") or 0),
            track_count=int(raw.get("trackCount") or 0),
            source_platform=str(raw.get("sourcePlatform") or "direct"),
            publish_mode=str(raw["publishMode"]) if raw.get("publishMode") is not None else None,
            telegram_channel_id=str(raw["telegramChannelId"]) if raw.get("telegramChannelId") is not None else None,
            telegram_message_id=int(raw["telegramMessageId"]) if raw.get("telegramMessageId") is not None else None,
            telegram_photo_message_id=int(raw["telegramPhotoMessageId"]) if raw.get("telegramPhotoMessageId") is not None else None,
            telegram_audio_message_id=int(raw["telegramAudioMessageId"]) if raw.get("telegramAudioMessageId") is not None else None,
            telegram_tracklist_target=(
                TelegramTracklistTarget.from_dict(target_raw) if isinstance(target_raw, dict) else None
            ),
            telegram_message_url=str(raw["telegramMessageUrl"]) if raw.get("telegramMessageUrl") is not None else None,
            tracks=(
                [TrackItem.from_dict(t) for t in tracks_raw if isinstance(t, dict)]
                if isinstance(tracks_raw, list)
                else None
            ),
            cue_status=str(raw["cueStatus"]) if raw.get("cueStatus") is not None else None,
            published_at=str(raw.get("publishedAt") or ""),
            updated_at=str(raw["updatedAt"]) if raw.get("updatedAt") is not None else None,
        )


@dataclass
class TrackedRelease:
    tracklist_id: str
    url: str
    title: str
    performer: str
    artwork_url: str
    has_audio: bool
    has_timecodes: bool
    updated_at: str
    telegram_message_id: int | None = None
    telegram_audio_message_id: int | None = None
    telegram_tracklist_target: TelegramTracklistTarget | None = None
    created_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "tracklistId": self.tracklist_id,
            "url": self.url,
            "title": self.title,
            "performer": self.performer,
            "artworkUrl": self.artwork_url,
            "hasAudio": bool(self.has_audio),
            "hasTimecodes": bool(self.has_timecodes),
            "updatedAt": self.updated_at,
        }
        if self.telegram_message_id is not None:
            d["telegramMessageId"] = int(self.telegram_message_id)
        if self.telegram_audio_message_id is not None:
            d["telegramAudioMessageId"] = int(self.telegram_audio_message_id)
        if self.telegram_tracklist_target is not None:
            d["telegramTracklistTarget"] = self.telegram_tracklist_target.to_dict()
        if self.created_at is not None:
            d["createdAt"] = self.created_at
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TrackedRelease:
        target_raw = raw.get("telegramTracklistTarget")
        return cls(
            tracklist_id=str(raw.get("tracklistId") or ""),
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ""),
            performer=str(raw.get("performer") or ""),
            artwork_url=str(raw.get("artworkUrl") or ""),
            has_audio=bool(raw.get("hasAudio", False)),
            has_timecodes=bool(raw.get("hasTimecodes", False)),
            telegram_message_id=int(raw["telegramMessageId"]) if raw.get("telegramMessageId") is not None else None,
            telegram_audio_message_id=int(raw["telegramAudioMessageId"]) if raw.get("telegramAudioMessageId") is not None else None,
            telegram_tracklist_target=(
                TelegramTracklistTarget.from_dict(target_raw) if isinstance(target_raw, dict) else None
            ),
            created_at=str(raw["createdAt"]) if raw.get("createdAt") is not None else None,
            updated_at=str(raw.get("updatedAt") or ""),
        )


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        parsed = default
    return max(lo, min(hi, parsed))


@dataclass
class AppSettings:
    audio_format: str = "mp3"
    publish_mode: str = "photo_then_audio"
    split_long_sets: bool = False
    auto_poll_enabled: bool = True
    auto_poll_interval_minutes: int = 30
    collector_max_enqueue: int = 100
    enrich_mode: str = ""  # "" means inherit ENRICH_MODE from .env
    enrich_interval_minutes: int = 30
    enrich_max_per_run: int = 10
    enrich_max_ahead: int = 10
    enrich_rate_limit_cooldown_minutes: int = 15
    tracked_enabled: bool = True
    tracked_interval_minutes: int = 20
    tracked_min_age_hours: int = 6
    tracked_max_per_run: int = 3
    auto_publish_genres: list[str] = field(default_factory=list)
    include_genres_hashtags: bool = True
    include_source_link: bool = True
    custom_footer: str = ""
    execution_backend: str = "vps"
    scraper_proxy_url: str = ""

    def effective_enrich_mode(self, env_default: str = "local") -> str:
        """Return DB override when valid, otherwise normalized env fallback."""
        if self.enrich_mode in ("hybrid", "external", "local"):
            return self.enrich_mode
        clean_env = (env_default or "local").strip().lower()
        return clean_env if clean_env in ("hybrid", "external", "local") else "local"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "audioFormat": self.audio_format,
            "publishMode": self.publish_mode,
            "splitLongSets": False,
            "autoPollEnabled": bool(self.auto_poll_enabled),
            "autoPollIntervalMinutes": int(self.auto_poll_interval_minutes),
            "collectorMaxEnqueue": int(self.collector_max_enqueue),
            "enrichMode": self.enrich_mode if self.enrich_mode in ("hybrid", "external", "local") else "",
            "enrichIntervalMinutes": int(self.enrich_interval_minutes),
            "enrichMaxPerRun": int(self.enrich_max_per_run),
            "enrichMaxAhead": int(self.enrich_max_ahead),
            "enrichRateLimitCooldownMinutes": int(self.enrich_rate_limit_cooldown_minutes),
            "trackedEnabled": bool(self.tracked_enabled),
            "trackedIntervalMinutes": int(self.tracked_interval_minutes),
            "trackedMinAgeHours": int(self.tracked_min_age_hours),
            "trackedMaxPerRun": int(self.tracked_max_per_run),
            "autoPublishGenres": list(self.auto_publish_genres),
            "includeGenresHashtags": bool(self.include_genres_hashtags),
            "includeSourceLink": bool(self.include_source_link),
            "customFooter": self.custom_footer,
            "executionBackend": "vps",
        }
        if self.scraper_proxy_url:
            d["scraperProxyUrl"] = self.scraper_proxy_url
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> AppSettings:
        if not isinstance(raw, dict):
            return cls()
        auto_poll = raw.get("autoPollEnabled")
        tracked_en = raw.get("trackedEnabled")
        raw_mode = str(raw.get("enrichMode") or "").strip().lower()
        enrich_mode = raw_mode if raw_mode in ("hybrid", "external", "local") else ""
        return cls(
            audio_format="m4a" if raw.get("audioFormat") == "m4a" else "mp3",
            publish_mode=str(raw.get("publishMode") or "photo_then_audio"),
            split_long_sets=False,
            auto_poll_enabled=True if auto_poll is None else bool(auto_poll),
            auto_poll_interval_minutes=_clamp_int(raw.get("autoPollIntervalMinutes", 30), 30, 5, 360),
            collector_max_enqueue=_clamp_int(raw.get("collectorMaxEnqueue", 100), 100, 1, 100),
            enrich_mode=enrich_mode,
            enrich_interval_minutes=_clamp_int(raw.get("enrichIntervalMinutes", 30), 30, 5, 180),
            enrich_max_per_run=_clamp_int(raw.get("enrichMaxPerRun", 10), 10, 1, 20),
            enrich_max_ahead=_clamp_int(raw.get("enrichMaxAhead", 10), 10, 1, 50),
            enrich_rate_limit_cooldown_minutes=_clamp_int(
                raw.get("enrichRateLimitCooldownMinutes", 15), 15, 5, 120
            ),
            tracked_enabled=True if tracked_en is None else bool(tracked_en),
            tracked_interval_minutes=_clamp_int(raw.get("trackedIntervalMinutes", 20), 20, 10, 720),
            tracked_min_age_hours=_clamp_int(raw.get("trackedMinAgeHours", 6), 6, 1, 48),
            tracked_max_per_run=_clamp_int(raw.get("trackedMaxPerRun", 3), 3, 0, 10),
            auto_publish_genres=[str(g) for g in (raw.get("autoPublishGenres") or []) if g],
            include_genres_hashtags=bool(raw.get("includeGenresHashtags", True)),
            include_source_link=bool(raw.get("includeSourceLink", True)),
            custom_footer=str(raw.get("customFooter") or ""),
            execution_backend="vps",
            scraper_proxy_url=str(raw.get("scraperProxyUrl") or "").strip(),
        )


@dataclass
class AutoPollState:
    last_poll_at: str | None = None
    last_poll_result: dict[str, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lastPollAt": self.last_poll_at,
            "lastPollResult": self.last_poll_result,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> AutoPollState:
        if not isinstance(raw, dict):
            return cls()
        res = raw.get("lastPollResult")
        parsed_res = None
        if isinstance(res, dict):
            parsed_res = {
                "scanned": int(res.get("scanned") or 0),
                "enqueued": int(res.get("enqueued") or 0),
            }
        return cls(
            last_poll_at=str(raw["lastPollAt"]) if raw.get("lastPollAt") else None,
            last_poll_result=parsed_res,
        )


@dataclass
class CookiesPayload:
    content: str
    line_count: int
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "lineCount": int(self.line_count),
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> CookiesPayload | None:
        if not isinstance(raw, dict) or not raw.get("content"):
            return None
        return cls(
            content=str(raw["content"]),
            line_count=int(raw.get("lineCount") or 0),
            updated_at=str(raw.get("updatedAt") or ""),
        )
