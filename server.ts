import crypto from "node:crypto";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import express, { type NextFunction, type Request, type Response } from "express";
import type {
	AppSettings,
	AudioFormat,
	AudioPlatform,
	AudioSearchCandidate,
	CueStatus,
	EnrichMode,
	FeedCachePayload,
	JobStatus,
	PipelineRuntimeInfo,
	PublishedRecord,
	PublishJob,
	PublishMode,
	QueueStats,
	TelegramConfigStatus,
	TrackItem,
	TracklistDetails,
	TracklistSummary,
} from "./contracts/types.ts";
import { DEFAULT_SETTINGS, GENRE_OPTIONS } from "./contracts/types.ts";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const PORT = Number(process.env.PORT || 3000);
const HOST = process.env.HOST || "0.0.0.0";
const IS_PROD = process.env.NODE_ENV === "production";
const DIST_DIR = process.env.DIST_DIR
	? path.resolve(process.env.DIST_DIR)
	: path.resolve(__dirname, "frontend/dist");

const ADMIN_SECRET = (process.env.ADMIN_SECRET || "").trim();
const INGEST_SECRET = (process.env.INGEST_SECRET || "").trim();
const ALLOWED_ORIGIN = (process.env.ALLOWED_ORIGIN || "").trim();
const PUBLIC_BASE_URL = (process.env.PUBLIC_BASE_URL || "").trim();
const WEBHOOK_SECRET = (process.env.TELEGRAM_WEBHOOK_SECRET || "").trim();
const ENV_TELEGRAM_TOKEN = (process.env.TELEGRAM_BOT_TOKEN || "").trim();
const ENV_TELEGRAM_CHANNEL = (process.env.TELEGRAM_CHANNEL_ID || "").trim();
const ENV_PROXY_URL = (process.env.TRACKLISTS_PROXY_URL || "").trim();
const ENV_ENRICH_MODE = normalizeEnrichMode(process.env.ENRICH_MODE) || "local";

const ALLOWED_TRACKLIST_HOSTS = new Set([
	"www.1001tracklists.com",
	"1001tracklists.com",
	"1001.tl",
]);
const SAFE_TRACKLIST_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
const SESSION_TTL_MS = 1000 * 60 * 60 * 24 * 7;

interface StoredCookies {
	content: string;
	lineCount: number;
	updatedAt: string;
}

interface CuePointRecord {
	tracklistId: string;
	tracks: TrackItem[];
	cueStatus: CueStatus;
	source: string;
	audioUrl: string | null;
	updatedAt: string;
	updatedBy: string | null;
}

interface SessionEntry {
	createdAt: number;
	expiresAt: number;
}

// In-memory state store (SQLite/WAL is replaced for ephemeral Node.js runtime).
const state = {
	adminPasswordHash: "",
	sessions: new Map<string, SessionEntry>(),
	settings: { ...DEFAULT_SETTINGS } as AppSettings,
	telegramChannelId: ENV_TELEGRAM_CHANNEL,
	telegramMetaCache: null as TelegramConfigStatus | null,
	telegramMetaCheckedAt: 0,
	youtubeCookies: null as StoredCookies | null,
	mixcloudCookies: null as StoredCookies | null,
	feedCache: null as FeedCachePayload | null,
	tracklistCache: new Map<string, TracklistDetails>(),
	jobs: [] as PublishJob[],
	nextQueueOrder: 1,
	history: [] as PublishedRecord[],
	cuePoints: new Map<string, CuePointRecord>(),
	autoPollState: {
		lastPollAt: null as string | null,
		lastPollResult: null as { scanned: number; enqueued: number } | null,
	},
	workerRunning: false,
};

function utcNowIso(): string {
	return new Date().toISOString();
}

function normalizeEnrichMode(raw: unknown): EnrichMode | "" {
	const val = String(raw || "").trim().toLowerCase();
	if (val === "hybrid" || val === "external" || val === "local") return val;
	return "";
}

function maskSecret(value: string): string {
	const clean = value.trim();
	if (!clean) return "";
	if (clean.length <= 8) return "****";
	return `${clean.slice(0, 4)}...${clean.slice(-4)}`;
}

function maskProxyUrl(raw: string): string {
	if (!raw.trim()) return "";
	try {
		const u = new URL(raw.trim());
		if (u.username || u.password) {
			u.username = "***";
			u.password = "***";
		}
		return u.toString();
	} catch {
		return "***";
	}
}

function validateProxyUrl(raw: string): string {
	const clean = raw.trim();
	if (!clean) return "";
	const parsed = new URL(clean);
	if (!["http:", "https:", "socks5:", "socks5h:"].includes(parsed.protocol)) {
		throw new Error("Поддерживаются только http, https, socks5 и socks5h прокси.");
	}
	return parsed.toString();
}

function assertSafeTracklistUrl(rawUrl: string): URL {
	let parsed: URL;
	try {
		parsed = new URL(rawUrl.trim());
	} catch {
		throw new Error(
			"Некорректный URL. Укажите ссылку вида https://www.1001tracklists.com/tracklist/...",
		);
	}
	if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
		throw new Error("Разрешены только HTTP/HTTPS ссылки.");
	}
	if (!ALLOWED_TRACKLIST_HOSTS.has(parsed.hostname.toLowerCase())) {
		throw new Error(
			"Разрешены только ссылки с домена 1001tracklists.com или 1001.tl.",
		);
	}
	return parsed;
}

function validateExternalMediaUrl(rawUrl: string): string {
	const parsed = new URL(rawUrl.trim());
	if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
		throw new Error("Разрешены только HTTP/HTTPS ссылки для аудио.");
	}
	return parsed.toString();
}

function extractTracklistIdFromUrl(url: string): string {
	const m =
		url.match(/\/tracklist\/([a-z0-9]+)/i) ||
		url.match(/^https?:\/\/1001\.tl\/([a-z0-9]+)/i);
	if (m?.[1]) return m[1];
	const hash = crypto.createHash("sha256").update(url).digest("hex").slice(0, 10);
	return `tl-${hash}`;
}

function parseBool(raw: unknown, fallback = false): boolean {
	if (typeof raw === "boolean") return raw;
	if (raw == null) return fallback;
	const clean = String(raw).trim().toLowerCase();
	if (["1", "true", "yes", "on"].includes(clean)) return true;
	if (["0", "false", "no", "off"].includes(clean)) return false;
	return fallback;
}

function clampInt(raw: unknown, fallback: number, lo: number, hi: number): number {
	const n = Number(raw);
	const val = Number.isFinite(n) && n !== 0 ? Math.trunc(n) : fallback;
	return Math.max(lo, Math.min(hi, val));
}

function hashPassword(password: string): string {
	const salt = crypto.randomBytes(16).toString("hex");
	const derived = crypto.scryptSync(password, salt, 64).toString("hex");
	return `scrypt:${salt}:${derived}`;
}

function verifyPassword(candidate: string, storedHash: string): boolean {
	if (!candidate || !storedHash.startsWith("scrypt:")) return false;
	const parts = storedHash.split(":");
	if (parts.length !== 3) return false;
	const [, salt, expectedHex] = parts;
	const actual = crypto.scryptSync(candidate, salt, 64);
	const expected = Buffer.from(expectedHex, "hex");
	if (actual.length !== expected.length) return false;
	return crypto.timingSafeEqual(actual, expected);
}

function timingSafeEquals(a: string, b: string): boolean {
	const ba = Buffer.from(a);
	const bb = Buffer.from(b);
	if (ba.length !== bb.length) return false;
	return crypto.timingSafeEqual(ba, bb);
}

function isAuthConfigured(): boolean {
	return Boolean(ADMIN_SECRET || state.adminPasswordHash);
}

function authMode(): "env" | "password" | "setup" {
	if (ADMIN_SECRET) return "env";
	if (state.adminPasswordHash) return "password";
	return "setup";
}

function verifyAdminPassword(candidate: string): boolean {
	if (!candidate) return false;
	if (ADMIN_SECRET) return timingSafeEquals(candidate, ADMIN_SECRET);
	return verifyPassword(candidate, state.adminPasswordHash);
}

function createSession(): { token: string; expiresAt: string } {
	const token = crypto.randomBytes(32).toString("base64url");
	const now = Date.now();
	const expiresAt = now + SESSION_TTL_MS;
	state.sessions.set(token, { createdAt: now, expiresAt });
	return { token, expiresAt: new Date(expiresAt).toISOString() };
}

function isSessionValid(token: string): boolean {
	const entry = state.sessions.get(token);
	if (!entry) return false;
	if (entry.expiresAt <= Date.now()) {
		state.sessions.delete(token);
		return false;
	}
	return true;
}

function verifyBearer(authHeader: string | undefined): { ok: boolean; token: string } {
	if (!authHeader || !authHeader.startsWith("Bearer ")) {
		return { ok: false, token: "" };
	}
	const token = authHeader.slice(7).trim();
	if (!token) return { ok: false, token: "" };
	if (ADMIN_SECRET && timingSafeEquals(token, ADMIN_SECRET)) {
		return { ok: true, token };
	}
	if (isSessionValid(token)) {
		return { ok: true, token };
	}
	return { ok: false, token: "" };
}

function computeQueueStats(): QueueStats {
	let discovered = 0;
	let ready = 0;
	let pending = 0;
	let active = 0;
	let completed = 0;
	let failed = 0;
	for (const job of state.jobs) {
		if (job.status === "discovered") {
			discovered += 1;
			pending += 1;
		} else if (job.status === "ready") {
			ready += 1;
			pending += 1;
		} else if (job.status === "queued") {
			pending += 1;
		} else if (job.status === "completed") {
			completed += 1;
		} else if (job.status === "failed") {
			failed += 1;
		} else {
			active += 1;
		}
	}
	return { discovered, ready, pending, active, completed, failed };
}

function computeCueStatus(tracks: TrackItem[]): CueStatus {
	if (!tracks.length) return "none";
	const withCue = tracks.filter(
		(t) =>
			(typeof t.cueSeconds === "number" && Number.isFinite(t.cueSeconds) && t.cueSeconds > 0) ||
			Boolean(t.cueFormatted && t.cueFormatted.trim() && t.cueFormatted.trim() !== "00:00"),
	).length;
	if (withCue === 0) return "none";
	if (withCue >= tracks.length - 1) return "complete";
	return "partial";
}

function effectiveEnrichMode(): EnrichMode {
	return normalizeEnrichMode(state.settings.enrichMode) || ENV_ENRICH_MODE;
}

function buildPipelineRuntime(): PipelineRuntimeInfo {
	const uiMode = normalizeEnrichMode(state.settings.enrichMode);
	const effProxy = state.settings.scraperProxyUrl || ENV_PROXY_URL;
	return {
		effectiveEnrichMode: uiMode || ENV_ENRICH_MODE,
		envEnrichMode: ENV_ENRICH_MODE,
		envProxyConfigured: Boolean(ENV_PROXY_URL),
		effectiveProxyMasked: maskProxyUrl(effProxy),
		ghaDispatchConfigured: Boolean(
			process.env.GITHUB_TOKEN && process.env.GITHUB_REPO,
		),
		activeSource: uiMode ? "ui" : "env",
	};
}

function parseTracksPayload(raw: unknown): TrackItem[] {
	if (!Array.isArray(raw)) return [];
	const out: TrackItem[] = [];
	raw.forEach((item, idx) => {
		if (!item || typeof item !== "object") return;
		const rec = item as Record<string, unknown>;
		const title = String(rec.title || "").trim();
		if (!title) return;
		const cueNum =
			typeof rec.cueSeconds === "number" && Number.isFinite(rec.cueSeconds)
				? Math.max(0, Math.floor(rec.cueSeconds))
				: null;
		const cueFormatted = String(rec.cueFormatted || "").trim();
		const label = rec.label ? String(rec.label).trim() : undefined;
		out.push({
			position: String(rec.position || "").trim() || String(idx + 1).padStart(2, "0"),
			cueSeconds: cueNum,
			cueFormatted,
			title,
			...(label ? { label } : {}),
		});
	});
	return out;
}

function detectPlatform(url: string): AudioPlatform {
	const lower = url.toLowerCase();
	if (lower.includes("soundcloud.com")) return "soundcloud";
	if (lower.includes("youtube.com") || lower.includes("youtu.be")) return "youtube";
	if (lower.includes("hearthis.at")) return "hearthis";
	if (lower.includes("mixcloud.com")) return "mixcloud";
	if (lower.includes("bbc.co.uk") || lower.includes("bbc.com")) return "bbc";
	if (lower.includes("podcasts.apple.com")) return "apple";
	if (lower.includes("spotify.com")) return "spotify";
	return "direct";
}

function parseCookiesPayload(
	raw: unknown,
): StoredCookies | null {
	if (raw == null) return null;
	if (typeof raw !== "object") {
		throw new Error("Некорректный формат cookies.");
	}
	const content = String((raw as Record<string, unknown>).content || "").trim();
	if (!content) return null;
	const lineCount = content
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter((l) => l && !l.startsWith("#")).length;
	return {
		content,
		lineCount,
		updatedAt: utcNowIso(),
	};
}

function matchesGenreFilter(item: TracklistSummary, genreSlug: string): boolean {
	const needle = genreSlug.toLowerCase().replace(/-/g, " ").trim();
	if (!needle) return true;
	return item.genres.toLowerCase().includes(needle);
}

async function telegramRequest<T = Record<string, unknown>>(
	token: string,
	method: string,
	payload: Record<string, unknown> = {},
	timeoutMs = 15000,
): Promise<T> {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeoutMs);
	try {
		const res = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(payload),
			signal: controller.signal,
		});
		const data = (await res.json()) as {
			ok?: boolean;
			result?: T;
			description?: string;
		};
		if (!res.ok || !data.ok) {
			throw new Error(data.description || `Telegram API error (${res.status})`);
		}
		return (data.result || ({} as T)) as T;
	} finally {
		clearTimeout(timer);
	}
}

async function getTelegramStatus(force = false): Promise<TelegramConfigStatus> {
	const token = ENV_TELEGRAM_TOKEN;
	const channelId = state.telegramChannelId || ENV_TELEGRAM_CHANNEL;
	if (!token || !channelId) {
		return {
			configured: false,
			fromEnv: Boolean(ENV_TELEGRAM_TOKEN),
			maskedToken: maskSecret(token),
			channelId,
		};
	}
	const now = Date.now();
	if (!force && state.telegramMetaCache && now - state.telegramMetaCheckedAt < 300_000) {
		return { ...state.telegramMetaCache };
	}
	const status: TelegramConfigStatus = {
		configured: true,
		fromEnv: Boolean(ENV_TELEGRAM_TOKEN),
		maskedToken: maskSecret(token),
		channelId,
	};
	try {
		const me = await telegramRequest<{ username?: string }>(token, "getMe");
		const chat = await telegramRequest<{
			title?: string;
			linked_chat_id?: number;
			id?: number;
		}>(token, "getChat", { chat_id: channelId });
		status.botUsername = me.username || "";
		status.channelTitle = chat.title || channelId;
		if (chat.linked_chat_id) status.linkedChatId = String(chat.linked_chat_id);
		if (chat.id) status.numericChannelId = String(chat.id);
		try {
			const wh = await telegramRequest<{
				url?: string;
				pending_update_count?: number;
				last_error_message?: string;
			}>(token, "getWebhookInfo", {}, 10000);
			status.webhookUrl = String(wh.url || "");
			status.webhookPendingCount = Number(wh.pending_update_count || 0);
			if (wh.last_error_message) {
				status.webhookLastError = String(wh.last_error_message);
			}
		} catch {
			// non-fatal webhook metadata fetch failure
		}
		state.telegramMetaCache = { ...status };
		state.telegramMetaCheckedAt = now;
	} catch (err) {
		status.connectionError = err instanceof Error ? err.message : String(err);
		state.telegramMetaCache = { ...status };
		state.telegramMetaCheckedAt = now - 270_000;
	}
	return status;
}

function escapeHtml(text: string): string {
	return text
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;");
}

function buildTracklistCaptionHtml(params: {
	title: string;
	url: string;
	date: string;
	genres: string;
	tracks: TrackItem[];
	settings: AppSettings;
}): string {
	const lines: string[] = [`<b>${escapeHtml(params.title)}</b>`];
	if (params.date) lines.push(`📅 ${escapeHtml(params.date)}`);
	if (params.settings.includeGenresHashtags && params.genres) {
		const tags = params.genres
			.split(/[,/]+/)
			.map((g) => g.trim().replace(/[^A-Za-zА-Яа-я0-9]+/g, ""))
			.filter(Boolean)
			.map((g) => `#${g}`)
			.join(" ");
		if (tags) lines.push(tags);
	}
	if (params.tracks.length > 0) {
		lines.push("");
		for (const t of params.tracks.slice(0, 80)) {
			const prefix = t.cueFormatted ? `[${t.cueFormatted}]` : `${t.position}.`;
			lines.push(`${escapeHtml(prefix)} ${escapeHtml(t.title)}`);
		}
	}
	if (params.settings.includeSourceLink && params.url) {
		lines.push("", `<a href="${escapeHtml(params.url)}">1001Tracklists</a>`);
	}
	if (params.settings.customFooter.trim()) {
		lines.push("", escapeHtml(params.settings.customFooter.trim()));
	}
	return lines.join("\n").slice(0, 1024);
}

async function buildBootstrapPayload() {
	return {
		settings: state.settings,
		pipelineRuntime: buildPipelineRuntime(),
		autoPollState: state.autoPollState,
		youtubeCookies: state.youtubeCookies
			? {
					lineCount: state.youtubeCookies.lineCount,
					updatedAt: state.youtubeCookies.updatedAt,
				}
			: null,
		mixcloudCookies: state.mixcloudCookies
			? {
					lineCount: state.mixcloudCookies.lineCount,
					updatedAt: state.mixcloudCookies.updatedAt,
				}
			: null,
		telegramMeta: await getTelegramStatus(false),
		feedCache: state.feedCache,
		history: state.history,
		jobs: state.jobs.slice(0, 120),
		queueStats: computeQueueStats(),
		trackedCount: state.history.length,
	};
}

function getJobsSorted(): PublishJob[] {
	return [...state.jobs].sort(
		(a, b) => (a.queueOrder ?? 0) - (b.queueOrder ?? 0),
	);
}

function requireAdmin(req: Request, res: Response, next: NextFunction): void {
	const { ok } = verifyBearer(req.headers.authorization);
	if (!ok) {
		res.status(401).json({ error: "Требуется авторизация." });
		return;
	}
	next();
}

function requireIngestSecret(req: Request, res: Response, next: NextFunction): void {
	if (!INGEST_SECRET) {
		res.status(503).json({ error: "INGEST_SECRET is not configured on the server." });
		return;
	}
	const authHeader = req.headers.authorization || "";
	if (!authHeader.startsWith("Bearer ")) {
		res.status(401).json({ error: "Authorization: Bearer header is required." });
		return;
	}
	const token = authHeader.slice(7).trim();
	if (!token || !timingSafeEquals(token, INGEST_SECRET)) {
		res.status(401).json({ error: "Invalid INGEST_SECRET." });
		return;
	}
	next();
}

async function createApp() {
	const app = express();
	app.use(express.json({ limit: "4mb" }));

	// Common security & CORS headers
	app.use((req: Request, res: Response, next: NextFunction) => {
		res.setHeader("X-Content-Type-Options", "nosniff");
		if (ALLOWED_ORIGIN) {
			res.setHeader("Access-Control-Allow-Origin", ALLOWED_ORIGIN);
			res.setHeader(
				"Access-Control-Allow-Headers",
				"Authorization, Content-Type, X-Telegram-Bot-Api-Secret-Token",
			);
			res.setHeader("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS");
		}
		if (req.method === "OPTIONS") {
			res.status(204).end();
			return;
		}
		next();
	});

	// Public observability & health endpoints
	app.get("/metrics", (_req: Request, res: Response) => {
		const stats = computeQueueStats();
		res.setHeader("Content-Type", "text/plain; version=0.0.4; charset=utf-8");
		res.setHeader("Cache-Control", "no-store");
		res.send(
			[
				"# HELP setcast_queue_pending Pending jobs in queue",
				"# TYPE setcast_queue_pending gauge",
				`setcast_queue_pending ${stats.pending}`,
				"# HELP setcast_queue_active Active jobs in queue",
				"# TYPE setcast_queue_active gauge",
				`setcast_queue_active ${stats.active}`,
				"# HELP setcast_history_total Total published records",
				"# TYPE setcast_history_total gauge",
				`setcast_history_total ${state.history.length}`,
				"",
			].join("\n"),
		);
	});

	app.get("/api/health", (_req: Request, res: Response) => {
		const qstats = computeQueueStats();
		res.json({
			ok: true,
			db: true,
			mode: "node-memory",
			queuePending: qstats.pending,
			queueActive: qstats.active,
			queueFailed: qstats.failed,
			workerRunning: state.workerRunning,
		});
	});

	app.get("/api/auth/status", (_req: Request, res: Response) => {
		res.json({
			configured: isAuthConfigured(),
			needsSetup: !isAuthConfigured(),
			mode: authMode(),
		});
	});

	app.get("/api/genres", (_req: Request, res: Response) => {
		res.json({ genres: GENRE_OPTIONS });
	});

	// Auth endpoints
	app.post("/api/auth/setup", (req: Request, res: Response) => {
		if (isAuthConfigured()) {
			res.status(409).json({ error: "Пароль администратора уже настроен." });
			return;
		}
		const password = String(req.body?.password || "");
		if (password.length < 8) {
			res.status(400).json({ error: "Пароль должен содержать минимум 8 символов." });
			return;
		}
		state.adminPasswordHash = hashPassword(password);
		const session = createSession();
		res.json({ ...session, mode: "password" });
	});

	app.post("/api/auth/login", (req: Request, res: Response) => {
		if (!isAuthConfigured()) {
			res.status(409).json({ error: "Требуется первоначальная настройка пароля." });
			return;
		}
		const password = String(req.body?.password || "");
		if (!verifyAdminPassword(password)) {
			res.status(401).json({ error: "Неверный пароль" });
			return;
		}
		const session = createSession();
		res.json({ ...session, mode: authMode() });
	});

	app.post("/api/auth/logout", (req: Request, res: Response) => {
		const { ok, token } = verifyBearer(req.headers.authorization);
		if (ok && token) state.sessions.delete(token);
		res.json({ ok: true });
	});

	// Telegram webhook endpoint
	app.post("/webhook/telegram", (req: Request, res: Response) => {
		if (WEBHOOK_SECRET) {
			const header = String(req.headers["x-telegram-bot-api-secret-token"] || "").trim();
			if (!timingSafeEquals(header, WEBHOOK_SECRET)) {
				res.status(401).json({ error: "Invalid webhook secret" });
				return;
			}
		}
		res.json({ ok: true });
	});

	// Internal worker/collector endpoints (in-memory stubs)
	app.get("/api/internal/status", requireIngestSecret, (_req: Request, res: Response) => {
		res.json({ ok: true, mode: effectiveEnrichMode(), queueStats: computeQueueStats() });
	});

	app.get("/api/internal/config", requireIngestSecret, (_req: Request, res: Response) => {
		res.json({
			settings: state.settings,
			pipelineRuntime: buildPipelineRuntime(),
		});
	});

	app.get("/api/internal/enrich/next", requireIngestSecret, (_req: Request, res: Response) => {
		res.json({ jobs: [] });
	});

	app.get("/api/internal/tracked/next", requireIngestSecret, (_req: Request, res: Response) => {
		res.json({ releases: [] });
	});

	app.post("/api/internal/feed/ingest", requireIngestSecret, (req: Request, res: Response) => {
		const items = Array.isArray(req.body?.items)
			? (req.body.items as TracklistSummary[])
			: [];
		state.feedCache = {
			updatedAt: utcNowIso(),
			source: String(req.body?.source || "ingest"),
			items: items.slice(0, 60),
		};
		res.json({ ok: true, count: state.feedCache.items.length });
	});

	app.post("/api/internal/enrich/result", requireIngestSecret, (req: Request, res: Response) => {
		const jobId = String(req.body?.jobId || "").trim();
		const details = req.body?.details as TracklistDetails | undefined;
		if (details?.id) state.tracklistCache.set(details.id, details);
		const job = state.jobs.find((j) => j.id === jobId);
		if (job && details) {
			job.status = "ready";
			job.title = details.title || job.title;
			job.performer = details.performer || job.performer;
			job.artworkUrl = details.artworkUrl || job.artworkUrl;
			job.trackCount = Array.isArray(details.tracks) ? details.tracks.length : job.trackCount;
			job.progressText = "Детали получены";
			job.updatedAt = utcNowIso();
		}
		res.json({ ok: true });
	});

	app.post("/api/internal/tracked/result", requireIngestSecret, (_req: Request, res: Response) => {
		res.json({ ok: true });
	});

	// Admin-authenticated API endpoints
	app.get("/api/bootstrap", requireAdmin, async (_req: Request, res: Response) => {
		res.json(await buildBootstrapPayload());
	});

	app.get("/api/tracklists", requireAdmin, (req: Request, res: Response) => {
		const genre = String(req.query.genre || "").trim();
		const onlyAudio = parseBool(req.query.onlyAudio, true);
		const cachedItems = state.feedCache?.items || [];
		const publishedIds = new Set(state.history.map((r) => r.tracklistId));

		const filtered = cachedItems
			.filter((it) => (!genre ? true : matchesGenreFilter(it, genre)))
			.filter((it) =>
				!onlyAudio ? true : it.hasDownloadableSource || it.audioStatus === "unknown",
			)
			.map((it) => ({
				...it,
				published: publishedIds.has(it.id),
			}));

		res.json({
			items: filtered,
			updatedAt: state.feedCache?.updatedAt || null,
			source: state.feedCache?.source || "node-memory",
		});
	});

	app.post("/api/inspect", requireAdmin, (req: Request, res: Response) => {
		const rawUrl = String(req.body?.url || "").trim();
		try {
			const safeUrl = assertSafeTracklistUrl(rawUrl).toString();
			const tid = extractTracklistIdFromUrl(safeUrl);
			const cached = state.tracklistCache.get(tid);
			if (cached && !req.body?.forceRefresh) {
				res.json({ details: cached, cached: true });
				return;
			}
			res.status(503).json({
				error:
					"Прямой парсинг 1001Tracklists недоступен в Node.js среде (требуется Python-воркер или браузерный fallback). Используйте импорт HTML страницы треклиста.",
			});
		} catch (err) {
			res.status(400).json({
				error: err instanceof Error ? err.message : "Некорректный URL",
			});
		}
	});

	app.post("/api/search-audio", requireAdmin, (req: Request, res: Response) => {
		const title = String(req.body?.title || "").trim();
		const performer = String(req.body?.performer || "").trim();
		if (!title && !performer) {
			res.status(400).json({ error: "Укажите название или исполнителя для поиска." });
			return;
		}
		const candidates: AudioSearchCandidate[] = [];
		res.json({ candidates });
	});

	app.get("/api/jobs", requireAdmin, (_req: Request, res: Response) => {
		res.json({
			jobs: getJobsSorted().slice(0, 120),
			queueStats: computeQueueStats(),
		});
	});

	app.post("/api/jobs", requireAdmin, (req: Request, res: Response) => {
		try {
			const rawUrl = String(req.body?.tracklistUrl || "").trim();
			const safeUrl = assertSafeTracklistUrl(rawUrl).toString();
			const customAudio = String(req.body?.customAudioUrl || "").trim();
			if (customAudio) validateExternalMediaUrl(customAudio);

			const tracklistId =
				String(req.body?.tracklistId || "").trim() ||
				extractTracklistIdFromUrl(safeUrl);
			const cachedDetails = state.tracklistCache.get(tracklistId);
			const formatRaw = String(req.body?.format || state.settings.audioFormat).toLowerCase();
			const format: AudioFormat = formatRaw === "m4a" ? "m4a" : "mp3";
			const publishModeRaw = String(req.body?.publishMode || state.settings.publishMode);
			const publishMode: PublishMode =
				publishModeRaw === "audio_with_tracklist" || publishModeRaw === "audio_only"
					? publishModeRaw
					: "photo_then_audio";

			const status: JobStatus = customAudio || cachedDetails ? "ready" : "discovered";
			const now = utcNowIso();
			const job: PublishJob = {
				id: `job-${crypto.randomUUID().slice(0, 8)}`,
				tracklistId,
				tracklistUrl: safeUrl,
				title: String(req.body?.title || cachedDetails?.title || safeUrl).trim(),
				performer: String(req.body?.performer || cachedDetails?.performer || "").trim(),
				artworkUrl: String(
					req.body?.customArtworkUrl ||
						req.body?.artworkUrl ||
						cachedDetails?.artworkUrl ||
						"",
				).trim(),
				format,
				publishMode,
				sendToTelegram: Boolean(req.body?.sendToTelegram ?? true),
				status,
				progressText:
					status === "ready"
						? "Готово к обработке (треклист/аудио заданы)"
						: "В очереди — ожидает импорта HTML или воркера",
				sourcePlatform: customAudio ? detectPlatform(customAudio) : undefined,
				customAudioUrl: customAudio || undefined,
				customArtworkUrl: String(req.body?.customArtworkUrl || "").trim() || undefined,
				trackCount: cachedDetails?.tracks.length ?? 0,
				queueOrder: state.nextQueueOrder++,
				retryCount: 0,
				maxRetries: 3,
				createdAt: now,
				updatedAt: now,
			};
			state.jobs.unshift(job);
			res.json({ job, queueStats: computeQueueStats() });
		} catch (err) {
			res.status(400).json({
				error: err instanceof Error ? err.message : "Ошибка создания задачи",
			});
		}
	});

	app.post("/api/jobs/:id/retry", requireAdmin, (req: Request, res: Response) => {
		const jobId = decodeURIComponent(String(req.params.id || ""));
		const job = state.jobs.find((j) => j.id === jobId);
		if (!job) {
			res.status(404).json({ error: "Задача не найдена" });
			return;
		}
		const hasDetails = state.tracklistCache.has(job.tracklistId);
		job.status = job.customAudioUrl || hasDetails ? "ready" : "discovered";
		job.error = undefined;
		job.retryCount = (job.retryCount || 0) + 1;
		job.progressText = "Перезапущено в очереди";
		job.updatedAt = utcNowIso();
		res.json({ job, queueStats: computeQueueStats() });
	});

	app.post("/api/jobs/:id/details", requireAdmin, (req: Request, res: Response) => {
		const jobId = decodeURIComponent(String(req.params.id || ""));
		const job = state.jobs.find((j) => j.id === jobId);
		if (!job) {
			res.status(404).json({ error: "Задача не найдена" });
			return;
		}
		const rawDetails = req.body?.details as Partial<TracklistDetails> | undefined;
		if (!rawDetails || typeof rawDetails !== "object") {
			res.status(400).json({ error: "Field details must be an object." });
			return;
		}
		const detailId = String(rawDetails.id || "").trim() || job.tracklistId;
		if (detailId !== job.tracklistId) {
			res.status(400).json({
				error: `HTML принадлежит другому треклисту: получен ${detailId}, ожидался ${job.tracklistId}.`,
			});
			return;
		}
		const tracks = parseTracksPayload(rawDetails.tracks);
		const mediaSources = Array.isArray(rawDetails.mediaSources)
			? rawDetails.mediaSources
			: [];
		const details: TracklistDetails = {
			id: detailId,
			url: String(rawDetails.url || job.tracklistUrl),
			title: String(rawDetails.title || job.title),
			performer: String(rawDetails.performer || job.performer),
			setTitle: String(rawDetails.setTitle || ""),
			date: String(rawDetails.date || ""),
			duration: String(rawDetails.duration || ""),
			genres: String(rawDetails.genres || ""),
			artworkUrl: String(rawDetails.artworkUrl || job.artworkUrl),
			tracks,
			mediaSources,
		};
		state.tracklistCache.set(details.id, details);
		job.title = details.title;
		job.performer = details.performer;
		job.artworkUrl = details.artworkUrl || job.artworkUrl;
		job.trackCount = tracks.length;
		job.status = "ready";
		job.error = undefined;
		job.progressText = `Импортировано: ${tracks.length} треков, ${mediaSources.length} источников`;
		job.updatedAt = utcNowIso();

		res.json({
			job,
			queueStats: computeQueueStats(),
			trackCount: tracks.length,
			mediaSourceCount: mediaSources.length,
		});
	});

	app.delete("/api/jobs", requireAdmin, (_req: Request, res: Response) => {
		state.jobs = state.jobs.filter(
			(j) => j.status !== "completed" && j.status !== "failed",
		);
		res.json({ ok: true, jobs: getJobsSorted().slice(0, 120) });
	});

	app.delete("/api/jobs/:id", requireAdmin, (req: Request, res: Response) => {
		const jobId = decodeURIComponent(String(req.params.id || "")).trim();
		state.jobs = state.jobs.filter((j) => j.id !== jobId);
		res.json({ ok: true, jobs: getJobsSorted().slice(0, 120) });
	});

	app.post("/api/poll/now", requireAdmin, (_req: Request, res: Response) => {
		const lastPollAt = utcNowIso();
		const lastPollResult = { scanned: 0, enqueued: 0 };
		state.autoPollState = { lastPollAt, lastPollResult };
		res.json({
			ok: true,
			started: true,
			mode: effectiveEnrichMode(),
			lastPollAt,
			lastPollResult,
		});
	});

	app.get("/api/history", requireAdmin, (_req: Request, res: Response) => {
		res.json({ history: state.history });
	});

	app.delete("/api/history", requireAdmin, (_req: Request, res: Response) => {
		state.history = [];
		res.json({ ok: true, history: [] });
	});

	app.get("/api/telegram/status", requireAdmin, async (req: Request, res: Response) => {
		const force = parseBool(req.query.force, false);
		res.json({ config: await getTelegramStatus(force) });
	});

	app.post("/api/telegram/verify", requireAdmin, async (req: Request, res: Response) => {
		const channelId = String(req.body?.channelId || "").trim();
		if (!channelId) {
			res.status(400).json({ error: "Укажите Telegram Channel ID или @username." });
			return;
		}
		if (!ENV_TELEGRAM_TOKEN) {
			res.status(400).json({
				error: "TELEGRAM_BOT_TOKEN не задан в переменных окружения сервера.",
			});
			return;
		}
		try {
			const me = await telegramRequest<{ username?: string }>(
				ENV_TELEGRAM_TOKEN,
				"getMe",
			);
			const chat = await telegramRequest<{ title?: string }>(
				ENV_TELEGRAM_TOKEN,
				"getChat",
				{ chat_id: channelId },
			);
			state.telegramChannelId = channelId;
			const config = await getTelegramStatus(true);
			res.json({
				config,
				verified: {
					botUsername: me.username || "",
					channelTitle: chat.title || channelId,
				},
			});
		} catch (err) {
			res.status(400).json({
				error: err instanceof Error ? err.message : String(err),
			});
		}
	});

	app.post(
		"/api/telegram/setup-webhook",
		requireAdmin,
		async (req: Request, res: Response) => {
			if (!ENV_TELEGRAM_TOKEN) {
				res.status(400).json({
					error: "TELEGRAM_BOT_TOKEN не задан в переменных окружения сервера.",
				});
				return;
			}
			const base = (
				String(req.body?.publicBaseUrl || "").trim() || PUBLIC_BASE_URL
			).replace(/\/+$/, "");
			if (!base.startsWith("https://")) {
				res.status(400).json({
					error: "Для Telegram webhook требуется HTTPS URL.",
				});
				return;
			}
			const webhookUrl = `${base}/webhook/telegram`;
			const reqBody: Record<string, unknown> = {
				url: webhookUrl,
				allowed_updates: ["message", "channel_post"],
			};
			if (WEBHOOK_SECRET) reqBody.secret_token = WEBHOOK_SECRET;
			try {
				await telegramRequest(ENV_TELEGRAM_TOKEN, "setWebhook", reqBody, 20000);
				const config = await getTelegramStatus(true);
				res.json({ ok: true, webhookUrl, config });
			} catch (err) {
				res.status(400).json({
					error: err instanceof Error ? err.message : String(err),
				});
			}
		},
	);

	app.post(
		"/api/telegram/update-post",
		requireAdmin,
		async (req: Request, res: Response) => {
			const tracklistId = String(req.body?.tracklistId || "").trim();
			const record = state.history.find((h) => h.tracklistId === tracklistId);
			if (!record) {
				res.status(404).json({ error: "Запись не найдена в истории." });
				return;
			}
			const tracks = req.body?.tracks
				? parseTracksPayload(req.body.tracks)
				: record.tracks || [];
			const genres =
				req.body?.genres !== undefined ? String(req.body.genres) : record.genres;
			const date =
				req.body?.date !== undefined ? String(req.body.date) : record.date || "";
			const targetPlacement =
				req.body?.targetPlacement === "audio_caption" ||
				req.body?.targetPlacement === "messages"
					? req.body.targetPlacement
					: record.telegramTracklistTarget?.placement || "audio_caption";

			const effSettings: AppSettings = {
				...state.settings,
				includeGenresHashtags: Boolean(
					req.body?.includeGenresHashtags ?? state.settings.includeGenresHashtags,
				),
				includeSourceLink: Boolean(
					req.body?.includeSourceLink ?? state.settings.includeSourceLink,
				),
				customFooter:
					req.body?.customFooter !== undefined
						? String(req.body.customFooter)
						: state.settings.customFooter,
			};

			if (
				ENV_TELEGRAM_TOKEN &&
				record.telegramChannelId &&
				record.telegramAudioMessageId &&
				targetPlacement === "audio_caption"
			) {
				try {
					const caption = buildTracklistCaptionHtml({
						title: record.title,
						url: record.tracklistUrl,
						date,
						genres,
						tracks,
						settings: effSettings,
					});
					await telegramRequest(ENV_TELEGRAM_TOKEN, "editMessageCaption", {
						chat_id: record.telegramChannelId,
						message_id: record.telegramAudioMessageId,
						caption,
						parse_mode: "HTML",
					});
				} catch (err) {
					res.status(500).json({
						error: err instanceof Error ? err.message : String(err),
					});
					return;
				}
			}

			record.tracks = tracks;
			record.trackCount = tracks.length;
			record.genres = genres;
			record.date = date;
			record.cueStatus = computeCueStatus(tracks);
			record.updatedAt = utcNowIso();
			record.telegramTracklistTarget = {
				chatId:
					record.telegramTracklistTarget?.chatId ||
					record.telegramChannelId ||
					state.telegramChannelId,
				placement: targetPlacement,
				messageIds: record.telegramTracklistTarget?.messageIds || [],
				replyToMessageId: record.telegramTracklistTarget?.replyToMessageId,
			};

			res.json({ record, deletedCommentCount: 0 });
		},
	);

	app.post(
		"/api/telegram/delete-post",
		requireAdmin,
		async (req: Request, res: Response) => {
			const tracklistId = String(req.body?.tracklistId || "").trim();
			const deleteFromTelegram = Boolean(req.body?.deleteFromTelegram);
			const record = state.history.find((h) => h.tracklistId === tracklistId);
			let deletedTelegramCount = 0;
			let telegramWarning: string | undefined;

			if (deleteFromTelegram && record && ENV_TELEGRAM_TOKEN) {
				const chatId = record.telegramChannelId || state.telegramChannelId;
				const ids = Array.from(
					new Set(
						[
							record.telegramPhotoMessageId,
							record.telegramAudioMessageId,
							record.telegramMessageId,
						].filter((id): id is number => typeof id === "number" && id > 0),
					),
				);
				if (chatId && ids.length > 0) {
					for (const msgId of ids) {
						try {
							await telegramRequest(ENV_TELEGRAM_TOKEN, "deleteMessage", {
								chat_id: chatId,
								message_id: msgId,
							});
							deletedTelegramCount += 1;
						} catch (err) {
							telegramWarning = err instanceof Error ? err.message : String(err);
						}
					}
				}
			}

			state.history = state.history.filter((h) => h.tracklistId !== tracklistId);
			res.json({
				ok: true,
				deletedTelegramCount,
				...(telegramWarning ? { telegramWarning } : {}),
			});
		},
	);

	app.get("/api/cue-points/:id", requireAdmin, (req: Request, res: Response) => {
		const tid = decodeURIComponent(String(req.params.id || "")).trim();
		if (!SAFE_TRACKLIST_ID_RE.test(tid)) {
			res.status(400).json({ error: "Invalid tracklist ID" });
			return;
		}
		const existing = state.cuePoints.get(tid);
		const record = state.history.find((h) => h.tracklistId === tid);
		if (existing) {
			res.json({ cuePoints: existing, title: record?.title || "" });
			return;
		}
		if (record) {
			res.json({
				cuePoints: {
					tracklistId: record.tracklistId,
					tracks: record.tracks || [],
					cueStatus: record.cueStatus || computeCueStatus(record.tracks || []),
					source: "history",
					audioUrl: null,
					updatedAt: record.updatedAt || record.publishedAt,
					updatedBy: null,
				},
				title: record.title,
			});
			return;
		}
		res.status(404).json({ error: "Tracklist not found" });
	});

	app.put("/api/cue-points/:id", requireAdmin, (req: Request, res: Response) => {
		const tid = decodeURIComponent(String(req.params.id || "")).trim();
		if (!SAFE_TRACKLIST_ID_RE.test(tid)) {
			res.status(400).json({ error: "Invalid tracklist ID" });
			return;
		}
		const tracks = parseTracksPayload(req.body?.tracks);
		const cueStatus = (String(req.body?.cueStatus || "").trim() ||
			computeCueStatus(tracks) ||
			"manual") as CueStatus;
		let safeAudioUrl: string | null = null;
		const audioUrlRaw = String(req.body?.audioUrl || "").trim();
		if (audioUrlRaw) {
			try {
				safeAudioUrl = validateExternalMediaUrl(audioUrlRaw);
			} catch (err) {
				res.status(400).json({
					error: err instanceof Error ? err.message : "Invalid audio URL",
				});
				return;
			}
		}
		const saved: CuePointRecord = {
			tracklistId: tid,
			tracks,
			cueStatus,
			source: "admin",
			audioUrl: safeAudioUrl,
			updatedAt: utcNowIso(),
			updatedBy: "admin",
		};
		state.cuePoints.set(tid, saved);
		const record = state.history.find((h) => h.tracklistId === tid);
		if (record) {
			record.tracks = tracks;
			record.trackCount = tracks.length;
			record.cueStatus = cueStatus;
			record.updatedAt = saved.updatedAt;
		}
		res.json({ cuePoints: saved, telegramWarning: null });
	});

	app.post("/api/cue-editor/analyze", requireAdmin, (req: Request, res: Response) => {
		const rawUrl = String(req.body?.url || "").trim();
		try {
			assertSafeTracklistUrl(rawUrl);
		} catch (err) {
			res.status(400).json({
				error: err instanceof Error ? err.message : "Некорректный URL",
			});
			return;
		}
		res.status(503).json({
			error:
				"Фоновый анализ librosa (pipeline_one_set.py + setcast-splitter:arm64) запускается на Python-бэкенде VPS. В Node.js превью используйте импорт HTML/текста или локальное аудио.",
		});
	});

	app.get("/api/cue-editor/jobs/:id", requireAdmin, (req: Request, res: Response) => {
		const jobId = decodeURIComponent(String(req.params.id || "")).trim();
		if (!/^cue-[a-f0-9]{12}$/.test(jobId)) {
			res.status(400).json({ error: "Invalid analysis job ID" });
			return;
		}
		res.status(404).json({ error: "Analysis job not found" });
	});

	app.get("/api/cue-editor/media/:id", requireAdmin, (req: Request, res: Response) => {
		const tid = decodeURIComponent(String(req.params.id || "")).trim();
		if (!SAFE_TRACKLIST_ID_RE.test(tid)) {
			res.status(400).json({ error: "Invalid tracklist ID" });
			return;
		}
		res.json({
			hasAudio: false,
			audioUrl: null,
			peaks: null,
			durationSeconds: null,
		});
	});

	app.get("/api/cue-editor/history", requireAdmin, (_req: Request, res: Response) => {
		const items = Array.from(state.cuePoints.values())
			.map((cp) => {
				const rec = state.history.find((h) => h.tracklistId === cp.tracklistId);
				const cached = state.tracklistCache.get(cp.tracklistId);
				return {
					tracklistId: cp.tracklistId,
					url:
						cached?.url ||
						rec?.tracklistUrl ||
						`https://www.1001tracklists.com/tracklist/${cp.tracklistId}/`,
					title: cached?.title || rec?.title || cp.tracklistId,
					performer: cached?.performer || rec?.performer || "",
					mode: cp.source || "manual",
					trackCount: cp.tracks.length,
					durationSeconds: rec?.durationSeconds ?? null,
					cueStatus: cp.cueStatus,
					updatedAt: cp.updatedAt,
					hasAudio: false,
				};
			})
			.sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
			.slice(0, 40);
		res.json({ items });
	});

	app.delete("/api/cue-editor/history/:id", requireAdmin, (req: Request, res: Response) => {
		const tid = decodeURIComponent(String(req.params.id || "")).trim();
		if (!SAFE_TRACKLIST_ID_RE.test(tid)) {
			res.status(400).json({ error: "Invalid tracklist ID" });
			return;
		}
		state.cuePoints.delete(tid);
		res.json({ ok: true, tracklistId: tid });
	});

	app.put("/api/settings", requireAdmin, (req: Request, res: Response) => {
		const key = String(req.body?.key || "app_settings");
		const val = req.body?.value;
		try {
			if (key === "app_settings") {
				const raw =
					val && typeof val === "object"
						? (val as Record<string, unknown>)
						: (req.body as Record<string, unknown>);
				const scraperProxyUrl = validateProxyUrl(
					String(raw.scraperProxyUrl || ""),
				);
				const next: AppSettings = {
					audioFormat: raw.audioFormat === "m4a" ? "m4a" : "mp3",
					publishMode:
						raw.publishMode === "audio_with_tracklist" ||
						raw.publishMode === "audio_only"
							? raw.publishMode
							: "photo_then_audio",
					autoPollEnabled: parseBool(
						raw.autoPollEnabled,
						state.settings.autoPollEnabled,
					),
					autoPollIntervalMinutes: clampInt(raw.autoPollIntervalMinutes, 30, 5, 360),
					collectorMaxEnqueue: clampInt(raw.collectorMaxEnqueue, 100, 1, 100),
					enrichMode: normalizeEnrichMode(raw.enrichMode),
					enrichIntervalMinutes: clampInt(raw.enrichIntervalMinutes, 30, 5, 180),
					enrichMaxPerRun: clampInt(raw.enrichMaxPerRun, 10, 1, 20),
					enrichMaxAhead: clampInt(raw.enrichMaxAhead, 10, 1, 50),
					enrichRateLimitCooldownMinutes: clampInt(
						raw.enrichRateLimitCooldownMinutes,
						15,
						5,
						120,
					),
					trackedEnabled: parseBool(
						raw.trackedEnabled,
						state.settings.trackedEnabled,
					),
					trackedIntervalMinutes: clampInt(raw.trackedIntervalMinutes, 20, 10, 720),
					trackedMinAgeHours: clampInt(raw.trackedMinAgeHours, 6, 1, 48),
					trackedMaxPerRun: Math.max(
						0,
						Math.min(10, Number(raw.trackedMaxPerRun ?? state.settings.trackedMaxPerRun)),
					),
					autoPublishGenres: Array.isArray(raw.autoPublishGenres)
						? raw.autoPublishGenres.map((g) => String(g || "").trim()).filter(Boolean)
						: [],
					includeGenresHashtags: parseBool(
						raw.includeGenresHashtags,
						state.settings.includeGenresHashtags,
					),
					includeSourceLink: parseBool(
						raw.includeSourceLink,
						state.settings.includeSourceLink,
					),
					customFooter: String(raw.customFooter ?? ""),
					...(scraperProxyUrl ? { scraperProxyUrl } : {}),
				};
				state.settings = next;
				res.json({
					ok: true,
					settings: next,
					pipelineRuntime: buildPipelineRuntime(),
				});
				return;
			}
			if (key === "youtube_cookies" || key === "mixcloud_cookies") {
				const parsed = parseCookiesPayload(val);
				if (key === "youtube_cookies") {
					state.youtubeCookies = parsed;
				} else {
					state.mixcloudCookies = parsed;
				}
				res.json({
					ok: true,
					cookies: parsed
						? {
								configured: true,
								lineCount: parsed.lineCount,
								updatedAt: parsed.updatedAt,
							}
						: { configured: false, lineCount: 0 },
				});
				return;
			}
			res.status(400).json({ error: "Unknown settings key" });
		} catch (err) {
			res.status(400).json({
				error: err instanceof Error ? err.message : "Ошибка сохранения настроек",
			});
		}
	});

	// Unknown API route handler (must stay JSON, not SPA HTML)
	app.use("/api", (_req: Request, res: Response) => {
		res.status(404).json({ error: "API endpoint not found" });
	});

	// Mount Vite dev middleware in development, static dist in production
	if (!IS_PROD) {
		const frontendRequire = createRequire(
			path.resolve(__dirname, "frontend/package.json"),
		);
		const viteEntry = frontendRequire.resolve("vite");
		const { createServer: createViteServer } = (await import(
			pathToFileURL(viteEntry).href
		)) as {
			createServer: (opts: Record<string, unknown>) => Promise<{
				middlewares: express.RequestHandler;
			}>;
		};
		const vite = await createViteServer({
			configFile: path.resolve(__dirname, "frontend/vite.config.ts"),
			server: { middlewareMode: true },
			appType: "spa",
		});
		app.use(vite.middlewares);
	} else if (fs.existsSync(DIST_DIR)) {
		app.use(express.static(DIST_DIR));
		app.get("/{*splat}", (_req: Request, res: Response) => {
			res.sendFile(path.join(DIST_DIR, "index.html"));
		});
	}

	app.listen(PORT, HOST, () => {
		console.log(`SetCast server listening on http://${HOST}:${PORT}`);
	});
}

createApp().catch((err) => {
	console.error("Failed to start SetCast server:", err);
	process.exit(1);
});
