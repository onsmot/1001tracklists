/** Supported audio platforms recognized by the parser and search engine. */
export type AudioPlatform =
	| "soundcloud"
	| "youtube"
	| "hearthis"
	| "mixcloud"
	| "bbc"
	| "apple"
	| "spotify"
	| "direct";

/** Completeness of tracklist cue points (in Prometheus metrics `none` is normalized to label `missing`). */
export type CueStatus = "none" | "partial" | "complete" | "manual";

/** Audio source link found on 1001Tracklists or via external search. */
export interface MediaSource {
	platform: AudioPlatform;
	url: string;
	label: string;
	downloadable: boolean;
}

/** Ranked candidate returned by `AudioSearchProvider`. */
export interface AudioSearchCandidate {
	platform: AudioPlatform;
	label: string;
	url: string;
	title: string;
	uploader: string;
	durationSeconds: number | null;
	score: number;
}

/** Single tracklist entry with an optional cue point. */
export interface TrackItem {
	position: string;
	cueSeconds: number | null;
	cueFormatted: string;
	title: string;
	label?: string;
}

/** Summary card for a set from the `Last Added` feed. */
export interface TracklistSummary {
	id: string;
	url: string;
	title: string;
	kicker?: string;
	date: string;
	duration: string;
	idedRatio: string;
	genres: string;
	artworkUrl: string;
	platforms: AudioPlatform[];
	hasDownloadableSource: boolean;
	audioStatus?: "available" | "none" | "unknown";
	published?: boolean;
}

/** Cached release feed snapshot stored in SQLite `settings.feed_cache`. */
export interface FeedCachePayload {
	updatedAt: string;
	source?: string;
	items: TracklistSummary[];
}

/** Full parsed tracklist data (cached in `tracklist_cache`). */
export interface TracklistDetails {
	id: string;
	url: string;
	title: string;
	performer: string;
	setTitle: string;
	date: string;
	duration: string;
	genres: string;
	artworkUrl: string;
	tracks: TrackItem[];
	mediaSources: MediaSource[];
	partialReason?: string;
}

/** Target audio file format for publishing. */
export type AudioFormat = "mp3" | "m4a";
/** Delivery layout for messages posted to the Telegram channel. */
export type PublishMode =
	"photo_then_audio" | "audio_with_tracklist" | "audio_only" | "plexamp";
/** Lifecycle state of a job in the SQLite `jobs` table. */
export type JobStatus =
	| "discovered"
	| "queued"
	| "scraping"
	| "ready"
	| "downloading"
	| "transcoding"
	| "uploading"
	| "completed"
	| "failed";

/** Publication queue entry (`queue_order ASC`). */
export interface PublishJob {
	id: string;
	tracklistId: string;
	tracklistUrl: string;
	title: string;
	performer: string;
	artworkUrl: string;
	format: AudioFormat;
	publishMode: PublishMode;
	sendToTelegram: boolean;
	status: JobStatus;
	progressText: string;
	error?: string;
	fileSizeBytes?: number;
	bitrateKbps?: number;
	durationSeconds?: number;
	downloadReady?: boolean;
	telegramMessageId?: number;
	telegramMessageUrl?: string;
	sourcePlatform?: AudioPlatform;
	customAudioUrl?: string;
	customArtworkUrl?: string;
	trackCount: number;
	queueOrder?: number;
	batchId?: string;
	retryCount?: number;
	maxRetries?: number;
	nextRetryAt?: string;
	leaseUntil?: string;
	enrichRateLimitHits?: number;
	enrichPreferLocal?: boolean;
	createdAt: string;
	updatedAt: string;
}

export interface QueueStats {
	discovered?: number;
	ready?: number;
	pending: number;
	active: number;
	completed: number;
	failed: number;
}

export interface TelegramTracklistTarget {
	chatId: string;
	placement: "audio_caption" | "messages";
	messageIds: number[];
	replyToMessageId?: number;
}

export interface PublishedRecord {
	id: string;
	tracklistId: string;
	tracklistUrl: string;
	title: string;
	performer: string;
	genres: string;
	date?: string;
	artworkUrl: string;
	format: AudioFormat;
	bitrateKbps: number;
	fileSizeBytes: number;
	durationSeconds: number;
	trackCount: number;
	sourcePlatform: AudioPlatform;
	publishMode?: PublishMode;
	telegramChannelId?: string;
	telegramMessageId?: number;
	telegramPhotoMessageId?: number;
	telegramAudioMessageId?: number;
	telegramTracklistTarget?: TelegramTracklistTarget;
	telegramMessageUrl?: string;
	tracks?: TrackItem[];
	cueStatus?: CueStatus;
	publishedAt: string;
	updatedAt?: string;
}

export type EnrichMode = "hybrid" | "external" | "local";

export interface AppSettings {
	audioFormat: AudioFormat;
	publishMode: PublishMode;
	autoPollEnabled: boolean;
	autoPollIntervalMinutes: number;
	collectorMaxEnqueue: number;
	enrichMode?: EnrichMode | "";
	enrichIntervalMinutes: number;
	enrichMaxPerRun: number;
	enrichMaxAhead: number;
	enrichRateLimitCooldownMinutes: number;
	trackedEnabled: boolean;
	trackedIntervalMinutes: number;
	trackedMinAgeHours: number;
	trackedMaxPerRun: number;
	autoPublishGenres: string[];
	includeGenresHashtags: boolean;
	includeSourceLink: boolean;
	customFooter: string;
	scraperProxyUrl?: string;
}

export const DEFAULT_SETTINGS: AppSettings = {
	audioFormat: "mp3",
	publishMode: "photo_then_audio",
	autoPollEnabled: true,
	autoPollIntervalMinutes: 30,
	collectorMaxEnqueue: 100,
	enrichMode: "",
	enrichIntervalMinutes: 30,
	enrichMaxPerRun: 10,
	enrichMaxAhead: 10,
	enrichRateLimitCooldownMinutes: 15,
	trackedEnabled: true,
	trackedIntervalMinutes: 20,
	trackedMinAgeHours: 6,
	trackedMaxPerRun: 3,
	autoPublishGenres: [],
	includeGenresHashtags: true,
	includeSourceLink: true,
	customFooter: "",
};

export interface PipelineRuntimeInfo {
	effectiveEnrichMode: EnrichMode;
	envEnrichMode: EnrichMode;
	envProxyConfigured: boolean;
	effectiveProxyMasked: string;
	ghaDispatchConfigured: boolean;
	activeSource: "ui" | "env";
}

export interface TelegramConfigStatus {
	configured: boolean;
	fromEnv: boolean;
	maskedToken: string;
	channelId: string;
	botUsername?: string;
	channelTitle?: string;
	linkedChatId?: string;
	numericChannelId?: string;
	webhookUrl?: string;
	webhookPendingCount?: number;
	webhookLastError?: string;
	connectionError?: string;
}

export interface AuthStatus {
	configured: boolean;
	needsSetup: boolean;
	mode: "env" | "password" | "setup";
}

export interface VpsHealthReport {
	ok: boolean;
	db: boolean;
	mode: string;
	queuePending: number;
	queueActive: number;
	queueFailed: number;
	workerRunning: boolean;
}

export interface GenreOption {
	slug: string;
	label: string;
}

export const GENRE_OPTIONS: GenreOption[] = [
	{ slug: "", label: "Все жанры" },
	{ slug: "melodic-house-techno", label: "Melodic House & Techno" },
	{ slug: "tech-house", label: "Tech House" },
	{ slug: "house", label: "House" },
	{ slug: "techno", label: "Techno" },
	{ slug: "trance", label: "Trance" },
	{ slug: "progressive-house", label: "Progressive House" },
	{ slug: "drum-n-bass", label: "Drum & Bass" },
	{ slug: "mainstage", label: "Mainstage" },
	{ slug: "afro-house", label: "Afro House" },
	{ slug: "deep-house", label: "Deep House" },
	{ slug: "organic-house-downtempo", label: "Organic House / Downtempo" },
	{ slug: "minimal-deeptech", label: "Minimal / Deep Tech" },
	{ slug: "dubstep", label: "Dubstep" },
	{ slug: "electro", label: "Electro" },
	{ slug: "hard-dance", label: "Hard Dance" },
	{ slug: "bass-house", label: "Bass House" },
];

export interface YouTubeCookiesStatus {
	configured: boolean;
	lineCount: number;
	updatedAt?: string;
}

export interface MixcloudCookiesStatus {
	configured: boolean;
	lineCount: number;
	updatedAt?: string;
}
