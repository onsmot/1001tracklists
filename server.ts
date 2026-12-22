import crypto from 'node:crypto';
import path from 'node:path';
import express, { type NextFunction, type Request, type Response } from 'express';
import { createServer as createViteServer } from 'vite';
import {
  DEFAULT_SETTINGS,
  GENRE_OPTIONS,
  type AppSettings,
  type AudioFormat,
  type EnrichMode,
  type PipelineRuntimeInfo,
  type PublishedRecord,
  type PublishJob,
  type PublishMode,
  type QueueStats,
  type TelegramConfigStatus,
  type TrackItem,
  type TracklistDetails,
  type TracklistSummary,
} from './shared/types.ts';

const PORT = Number(process.env.PORT || 3000);
const HOST = process.env.HOST || '0.0.0.0';
const SESSION_TTL_MS = 24 * 60 * 60 * 1000;
const SAFE_TRACKLIST_HOST_RE = /^(www\.)?1001tracklists\.com$/i;
const TRACKLIST_ID_RE = /\/tracklist\/([a-z0-9]+)\//i;

interface CookieMeta {
  content: string;
  lineCount: number;
  updatedAt: string;
}

interface SessionEntry {
  expiresAt: number;
}

interface MemoryState {
  adminSecret: string;
  adminPasswordHash: string;
  sessions: Map<string, SessionEntry>;
  settings: AppSettings;
  enrichModeEnv: EnrichMode;
  proxyEnv: string;
  telegramChannelOverride: string;
  webhookUrl: string;
  autoPollState: {
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  };
  youtubeCookies: CookieMeta | null;
  mixcloudCookies: CookieMeta | null;
  feedCache: { updatedAt: string; source: string; items: TracklistSummary[] } | null;
  detailsCache: Map<string, TracklistDetails>;
  jobs: PublishJob[];
  history: PublishedRecord[];
  nextQueueOrder: number;
}

function normalizeEnrichMode(raw: string | undefined): EnrichMode {
  const clean = (raw || 'local').trim().toLowerCase();
  if (clean === 'hybrid' || clean === 'external' || clean === 'local') {
    return clean;
  }
  return 'local';
}

function maskSecret(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return '';
  if (trimmed.length <= 8) return '***';
  return `${trimmed.slice(0, 4)}...${trimmed.slice(-4)}`;
}

function maskProxyUrl(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed);
    const auth = parsed.username ? '***@' : '';
    return `${parsed.protocol}//${auth}${parsed.host}`;
  } catch {
    return '***';
  }
}

function safeEqualString(a: string, b: string): boolean {
  const bufA = Buffer.from(a);
  const bufB = Buffer.from(b);
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

function hashPassword(password: string): string {
  const salt = crypto.randomBytes(16).toString('hex');
  const derived = crypto.scryptSync(password, salt, 64).toString('hex');
  return `scrypt:${salt}:${derived}`;
}

function verifyPassword(password: string, storedHash: string): boolean {
  if (!password || !storedHash.startsWith('scrypt:')) return false;
  const parts = storedHash.split(':');
  if (parts.length !== 3) return false;
  const [, salt, expectedHex] = parts;
  const derivedHex = crypto.scryptSync(password, salt, 64).toString('hex');
  return safeEqualString(derivedHex, expectedHex);
}

function parseCookiesPayload(value: unknown): CookieMeta | null {
  if (value === null || value === undefined) return null;
  const content =
    typeof value === 'string'
      ? value
      : typeof value === 'object' && value !== null && 'content' in value
        ? String((value as { content?: unknown }).content || '')
        : '';
  const lines = content
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#'));
  if (lines.length === 0) return null;
  return {
    content,
    lineCount: lines.length,
    updatedAt: new Date().toISOString(),
  };
}

function assertSafeTracklistUrl(rawUrl: string): URL {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error('Некорректный URL треклиста.');
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new Error('Разрешены только HTTP/HTTPS ссылки 1001tracklists.com.');
  }
  if (!SAFE_TRACKLIST_HOST_RE.test(parsed.hostname)) {
    throw new Error('Разрешены только ссылки с домена 1001tracklists.com.');
  }
  return parsed;
}

function extractTracklistId(url: string, fallback = ''): string {
  const cleanFallback = fallback.trim();
  if (cleanFallback) return cleanFallback;
  const match = url.match(TRACKLIST_ID_RE);
  return match ? match[1] : `tl_${crypto.randomBytes(4).toString('hex')}`;
}

function computeQueueStats(jobs: PublishJob[]): QueueStats {
  let discovered = 0;
  let ready = 0;
  let pending = 0;
  let active = 0;
  let completed = 0;
  let failed = 0;
  for (const job of jobs) {
    if (job.status === 'discovered') {
      discovered += 1;
      pending += 1;
    } else if (job.status === 'queued') {
      pending += 1;
    } else if (job.status === 'ready') {
      ready += 1;
      pending += 1;
    } else if (job.status === 'completed') {
      completed += 1;
    } else if (job.status === 'failed') {
      failed += 1;
    } else {
      active += 1;
    }
  }
  return { discovered, ready, pending, active, completed, failed };
}

function parseTracks(raw: unknown): TrackItem[] {
  if (!Array.isArray(raw)) return [];
  const out: TrackItem[] = [];
  raw.forEach((item, idx) => {
    if (!item || typeof item !== 'object') return;
    const obj = item as Record<string, unknown>;
    const title = String(obj.title || '').trim();
    if (!title) return;
    const cueNum = Number(obj.cueSeconds);
    out.push({
      position: String(obj.position || String(idx + 1).padStart(2, '0')).trim(),
      cueSeconds: Number.isFinite(cueNum) && cueNum >= 0 ? cueNum : null,
      cueFormatted: String(obj.cueFormatted || '').trim(),
      title,
      ...(obj.label ? { label: String(obj.label).trim() } : {}),
    });
  });
  return out;
}

async function telegramRequest(
  token: string,
  method: string,
  payload: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const res = await fetch(`https://api.telegram.org/bot${encodeURIComponent(token)}/${method}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(15_000),
  });
  const data = (await res.json()) as {
    ok?: boolean;
    result?: Record<string, unknown>;
    description?: string;
  };
  if (!res.ok || !data.ok) {
    throw new Error(data.description || `Telegram API error (${res.status})`);
  }
  return data.result || {};
}

const state: MemoryState = {
  adminSecret: (process.env.ADMIN_SECRET || '').trim(),
  adminPasswordHash: '',
  sessions: new Map(),
  settings: { ...DEFAULT_SETTINGS },
  enrichModeEnv: normalizeEnrichMode(process.env.ENRICH_MODE),
  proxyEnv: (process.env.TRACKLISTS_PROXY_URL || '').trim(),
  telegramChannelOverride: '',
  webhookUrl: '',
  autoPollState: {
    lastPollAt: null,
    lastPollResult: null,
  },
  youtubeCookies: null,
  mixcloudCookies: null,
  feedCache: null,
  detailsCache: new Map(),
  jobs: [],
  history: [],
  nextQueueOrder: 1,
};

function isAuthConfigured(): boolean {
  return Boolean(state.adminSecret || state.adminPasswordHash);
}

function authMode(): 'env' | 'password' | 'setup' {
  if (state.adminSecret) return 'env';
  if (state.adminPasswordHash) return 'password';
  return 'setup';
}

function verifyAdminPassword(candidate: string): boolean {
  if (!candidate) return false;
  if (state.adminSecret) return safeEqualString(candidate, state.adminSecret);
  return verifyPassword(candidate, state.adminPasswordHash);
}

function createSession(): { token: string; expiresAt: string } {
  const token = crypto.randomBytes(24).toString('base64url');
  const expiresMs = Date.now() + SESSION_TTL_MS;
  state.sessions.set(token, { expiresAt: expiresMs });
  return { token, expiresAt: new Date(expiresMs).toISOString() };
}

function extractBearer(req: Request): string {
  const header = req.headers.authorization || '';
  if (!header.startsWith('Bearer ')) return '';
  return header.slice(7).trim();
}

function isAuthorized(req: Request): boolean {
  const token = extractBearer(req);
  if (!token) return false;
  if (state.adminSecret && safeEqualString(token, state.adminSecret)) {
    return true;
  }
  const session = state.sessions.get(token);
  if (!session) return false;
  if (session.expiresAt < Date.now()) {
    state.sessions.delete(token);
    return false;
  }
  return true;
}

function requireAdmin(req: Request, res: Response, next: NextFunction): void {
  if (!isAuthorized(req)) {
    res.status(401).json({ error: 'Требуется авторизация администратора.' });
    return;
  }
  next();
}

function getTelegramCredentials(): { token: string; channelId: string } {
  const token = (process.env.TELEGRAM_BOT_TOKEN || '').trim();
  const channelId = (state.telegramChannelOverride || process.env.TELEGRAM_CHANNEL_ID || '').trim();
  return { token, channelId };
}

function getTelegramStatus(): TelegramConfigStatus {
  const { token, channelId } = getTelegramCredentials();
  return {
    configured: Boolean(token && channelId),
    fromEnv: Boolean(process.env.TELEGRAM_BOT_TOKEN),
    maskedToken: maskSecret(token),
    channelId,
    ...(state.webhookUrl ? { webhookUrl: state.webhookUrl } : {}),
  };
}

function buildPipelineRuntime(): PipelineRuntimeInfo {
  const uiMode = state.settings.enrichMode;
  const hasUiMode = uiMode === 'hybrid' || uiMode === 'external' || uiMode === 'local';
  const effectiveEnrichMode: EnrichMode = hasUiMode ? uiMode : state.enrichModeEnv;
  const effectiveProxy = state.settings.scraperProxyUrl || state.proxyEnv;
  return {
    effectiveEnrichMode,
    envEnrichMode: state.enrichModeEnv,
    envProxyConfigured: Boolean(state.proxyEnv),
    effectiveProxyMasked: maskProxyUrl(effectiveProxy),
    ghaDispatchConfigured: Boolean(process.env.GITHUB_TOKEN && process.env.GITHUB_REPO),
    activeSource: hasUiMode ? 'ui' : 'env',
  };
}

function buildBootstrap() {
  return {
    settings: state.settings,
    pipelineRuntime: buildPipelineRuntime(),
    autoPollState: state.autoPollState,
    youtubeCookies: state.youtubeCookies
      ? { lineCount: state.youtubeCookies.lineCount, updatedAt: state.youtubeCookies.updatedAt }
      : null,
    mixcloudCookies: state.mixcloudCookies
      ? { lineCount: state.mixcloudCookies.lineCount, updatedAt: state.mixcloudCookies.updatedAt }
      : null,
    telegramMeta: getTelegramStatus(),
    feedCache: state.feedCache,
    history: state.history,
    jobs: state.jobs,
    queueStats: computeQueueStats(state.jobs),
    trackedCount: 0,
  };
}

function registerApiRoutes(app: express.Express): void {
  app.use('/api', express.json({ limit: '4mb' }));

  app.get('/api/health', (_req, res) => {
    const qstats = computeQueueStats(state.jobs);
    res.json({
      ok: true,
      db: true,
      mode: 'in-memory',
      queuePending: qstats.pending,
      queueActive: qstats.active,
      queueFailed: qstats.failed,
      workerRunning: false,
    });
  });

  app.get('/api/auth/status', (_req, res) => {
    const configured = isAuthConfigured();
    res.json({
      configured,
      needsSetup: !configured,
      mode: authMode(),
    });
  });

  app.post('/api/auth/setup', (req, res) => {
    if (isAuthConfigured()) {
      res.status(409).json({ error: 'Пароль администратора уже задан.' });
      return;
    }
    const password = String(req.body?.password || '');
    if (password.length < 8) {
      res.status(400).json({ error: 'Пароль должен содержать минимум 8 символов.' });
      return;
    }
    state.adminPasswordHash = hashPassword(password);
    const session = createSession();
    res.json({ ...session, mode: 'password' });
  });

  app.post('/api/auth/login', (req, res) => {
    if (!isAuthConfigured()) {
      res.status(409).json({ error: 'Требуется первичная настройка пароля администратора.' });
      return;
    }
    const password = String(req.body?.password || '');
    if (!verifyAdminPassword(password)) {
      res.status(401).json({ error: 'Неверный пароль' });
      return;
    }
    const session = createSession();
    res.json({ ...session, mode: authMode() });
  });

  app.post('/api/auth/logout', (req, res) => {
    const token = extractBearer(req);
    if (token) state.sessions.delete(token);
    res.json({ ok: true });
  });

  app.get('/api/genres', (_req, res) => {
    res.json({ genres: GENRE_OPTIONS });
  });

  // Protected API routes
  app.get('/api/bootstrap', requireAdmin, (_req, res) => {
    res.json(buildBootstrap());
  });

  app.get('/api/tracklists', requireAdmin, (req, res) => {
    const genre = String(req.query.genre || '').trim().toLowerCase();
    const onlyAudio = ['1', 'true', 'yes'].includes(
      String(req.query.onlyAudio ?? '1').trim().toLowerCase(),
    );
    const publishedIds = new Set(state.history.map((h) => h.tracklistId));
    const items = (state.feedCache?.items || [])
      .filter((it) => {
        if (genre && !it.genres.toLowerCase().includes(genre.replace(/-/g, ' '))) {
          return false;
        }
        if (onlyAudio && !(it.hasDownloadableSource || it.audioStatus === 'unknown')) {
          return false;
        }
        return true;
      })
      .map((it) => ({ ...it, published: publishedIds.has(it.id) }));

    res.json({
      items,
      updatedAt: state.feedCache?.updatedAt || null,
      source: state.feedCache?.source || 'in-memory',
    });
  });

  app.post('/api/inspect', requireAdmin, (req, res) => {
    try {
      const safeUrl = assertSafeTracklistUrl(String(req.body?.url || ''));
      const tid = extractTracklistId(safeUrl.toString());
      const cached = state.detailsCache.get(tid);
      if (cached) {
        res.json({ details: cached, cached: true });
        return;
      }
      res.status(400).json({
        error:
          'Прямой парсинг 1001Tracklists недоступен в Node.js-среде без Python-воркера. Используйте импорт HTML страницы (Ctrl+U).',
      });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Некорректная ссылка' });
    }
  });

  app.post('/api/search-audio', requireAdmin, (req, res) => {
    const title = String(req.body?.title || '').trim();
    const performer = String(req.body?.performer || '').trim();
    if (!title && !performer) {
      res.status(400).json({ error: 'Укажите название или исполнителя для поиска.' });
      return;
    }
    res.json({ candidates: [] });
  });

  app.get('/api/jobs', requireAdmin, (_req, res) => {
    res.json({
      jobs: state.jobs,
      queueStats: computeQueueStats(state.jobs),
    });
  });

  app.post('/api/jobs', requireAdmin, (req, res) => {
    try {
      const rawUrl = String(req.body?.tracklistUrl || '').trim();
      const safeUrl = assertSafeTracklistUrl(rawUrl).toString();
      const tracklistId = extractTracklistId(safeUrl, String(req.body?.tracklistId || ''));
      const customAudioUrl = String(req.body?.customAudioUrl || '').trim();
      const format = (req.body?.format === 'm4a' ? 'm4a' : 'mp3') as AudioFormat;
      const publishMode: PublishMode =
        req.body?.publishMode === 'audio_with_tracklist' || req.body?.publishMode === 'audio_only'
          ? req.body.publishMode
          : 'photo_then_audio';
      const now = new Date().toISOString();
      const hasDetails = state.detailsCache.has(tracklistId);
      const cached = state.detailsCache.get(tracklistId);
      const job: PublishJob = {
        id: `job_${crypto.randomBytes(6).toString('hex')}`,
        tracklistId,
        tracklistUrl: safeUrl,
        title: String(req.body?.title || cached?.title || safeUrl).trim(),
        performer: String(req.body?.performer || cached?.performer || '').trim(),
        artworkUrl: String(req.body?.customArtworkUrl || req.body?.artworkUrl || cached?.artworkUrl || '').trim(),
        format,
        publishMode,
        sendToTelegram: Boolean(req.body?.sendToTelegram ?? true),
        status: customAudioUrl || hasDetails ? 'ready' : 'discovered',
        progressText:
          customAudioUrl || hasDetails
            ? 'Готов к обработке (нужен VPS-воркер для скачивания и отправки)'
            : 'Ожидает парсинг деталей или импорт HTML',
        customAudioUrl: customAudioUrl || undefined,
        customArtworkUrl: String(req.body?.customArtworkUrl || '').trim() || undefined,
        trackCount: cached?.tracks.length || 0,
        queueOrder: state.nextQueueOrder++,
        createdAt: now,
        updatedAt: now,
      };
      state.jobs.unshift(job);
      res.json({ job, queueStats: computeQueueStats(state.jobs) });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Ошибка постановки в очередь' });
    }
  });

  app.post('/api/jobs/:id/retry', requireAdmin, (req, res) => {
    const job = state.jobs.find((j) => j.id === req.params.id);
    if (!job) {
      res.status(404).json({ error: 'Задача не найдена' });
      return;
    }
    job.status = job.customAudioUrl || state.detailsCache.has(job.tracklistId) ? 'ready' : 'discovered';
    job.error = undefined;
    job.progressText = 'Возвращено в очередь';
    job.updatedAt = new Date().toISOString();
    res.json({ job, queueStats: computeQueueStats(state.jobs) });
  });

  app.post('/api/jobs/:id/details', requireAdmin, (req, res) => {
    const job = state.jobs.find((j) => j.id === req.params.id);
    if (!job) {
      res.status(404).json({ error: 'Задача не найдена' });
      return;
    }
    const raw = req.body?.details;
    if (!raw || typeof raw !== 'object') {
      res.status(400).json({ error: 'Поле details должно быть объектом.' });
      return;
    }
    const tracks = parseTracks(raw.tracks);
    const mediaSources = Array.isArray(raw.mediaSources) ? raw.mediaSources : [];
    const details: TracklistDetails = {
      id: String(raw.id || job.tracklistId).trim(),
      url: String(raw.url || job.tracklistUrl).trim(),
      title: String(raw.title || job.title).trim(),
      performer: String(raw.performer || job.performer).trim(),
      setTitle: String(raw.setTitle || job.title).trim(),
      date: String(raw.date || '').trim(),
      duration: String(raw.duration || '').trim(),
      genres: String(raw.genres || '').trim(),
      artworkUrl: String(raw.artworkUrl || job.artworkUrl).trim(),
      tracks,
      mediaSources,
    };
    state.detailsCache.set(details.id, details);
    job.title = details.title || job.title;
    job.performer = details.performer || job.performer;
    job.artworkUrl = details.artworkUrl || job.artworkUrl;
    job.trackCount = tracks.length;
    job.status = 'ready';
    job.progressText = `Импортировано ${tracks.length} треков`;
    job.updatedAt = new Date().toISOString();
    res.json({
      job,
      queueStats: computeQueueStats(state.jobs),
      trackCount: tracks.length,
      mediaSourceCount: mediaSources.length,
    });
  });

  app.delete('/api/jobs/:id', requireAdmin, (req, res) => {
    state.jobs = state.jobs.filter((j) => j.id !== req.params.id);
    res.json({ ok: true, jobs: state.jobs });
  });

  app.delete('/api/jobs', requireAdmin, (_req, res) => {
    state.jobs = state.jobs.filter((j) => j.status !== 'completed' && j.status !== 'failed');
    res.json({ ok: true, jobs: state.jobs });
  });

  app.post('/api/poll/now', requireAdmin, (_req, res) => {
    const lastPollAt = new Date().toISOString();
    const lastPollResult = { scanned: 0, enqueued: 0 };
    state.autoPollState = { lastPollAt, lastPollResult };
    res.json({
      ok: true,
      started: false,
      mode: buildPipelineRuntime().effectiveEnrichMode,
      lastPollAt,
      lastPollResult,
    });
  });

  app.get('/api/history', requireAdmin, (_req, res) => {
    res.json({ history: state.history });
  });

  app.delete('/api/history', requireAdmin, (_req, res) => {
    state.history = [];
    res.json({ ok: true, history: [] });
  });

  app.get('/api/telegram/status', requireAdmin, (_req, res) => {
    res.json({ config: getTelegramStatus() });
  });

  app.post('/api/telegram/verify', requireAdmin, async (req, res) => {
    const channelId = String(req.body?.channelId || '').trim();
    if (!channelId) {
      res.status(400).json({ error: 'Укажите Telegram Channel ID или @username.' });
      return;
    }
    const { token } = getTelegramCredentials();
    if (!token) {
      res.status(400).json({ error: 'TELEGRAM_BOT_TOKEN не задан в .env на сервере.' });
      return;
    }
    try {
      const me = await telegramRequest(token, 'getMe', {});
      const chat = await telegramRequest(token, 'getChat', { chat_id: channelId });
      state.telegramChannelOverride = channelId;
      res.json({
        config: {
          ...getTelegramStatus(),
          botUsername: String(me.username || ''),
          channelTitle: String(chat.title || channelId),
          numericChannelId: String(chat.id || ''),
        },
        verified: {
          botUsername: String(me.username || ''),
          channelTitle: String(chat.title || channelId),
        },
      });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Ошибка проверки Telegram' });
    }
  });

  app.post('/api/telegram/setup-webhook', requireAdmin, async (req, res) => {
    const { token } = getTelegramCredentials();
    if (!token) {
      res.status(400).json({ error: 'TELEGRAM_BOT_TOKEN не задан в .env.' });
      return;
    }
    const base = String(req.body?.publicBaseUrl || process.env.PUBLIC_BASE_URL || '')
      .trim()
      .replace(/\/+$/, '');
    if (!base.startsWith('https://')) {
      res.status(400).json({ error: 'Для Telegram webhook нужен HTTPS URL.' });
      return;
    }
    const webhookUrl = `${base}/webhook/telegram`;
    try {
      const payload: Record<string, unknown> = {
        url: webhookUrl,
        allowed_updates: ['message', 'channel_post'],
      };
      if (process.env.TELEGRAM_WEBHOOK_SECRET) {
        payload.secret_token = process.env.TELEGRAM_WEBHOOK_SECRET;
      }
      await telegramRequest(token, 'setWebhook', payload);
      state.webhookUrl = webhookUrl;
      res.json({ ok: true, webhookUrl, config: getTelegramStatus() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Ошибка настройки webhook' });
    }
  });

  app.post('/api/telegram/update-post', requireAdmin, (req, res) => {
    const tracklistId = String(req.body?.tracklistId || '').trim();
    const record = state.history.find((h) => h.tracklistId === tracklistId);
    if (!record) {
      res.status(404).json({ error: 'Запись не найдена.' });
      return;
    }
    if (Array.isArray(req.body?.tracks)) {
      const tracks = parseTracks(req.body.tracks);
      record.tracks = tracks;
      record.trackCount = tracks.length;
    }
    if (typeof req.body?.genres === 'string') record.genres = req.body.genres;
    if (typeof req.body?.date === 'string') record.date = req.body.date;
    record.updatedAt = new Date().toISOString();
    res.json({ record, deletedCommentCount: 0 });
  });

  app.post('/api/telegram/delete-post', requireAdmin, (req, res) => {
    const tracklistId = String(req.body?.tracklistId || '').trim();
    state.history = state.history.filter((h) => h.tracklistId !== tracklistId);
    res.json({ ok: true, deletedTelegramCount: 0 });
  });

  app.put('/api/settings', requireAdmin, (req, res) => {
    const key = String(req.body?.key || 'app_settings');
    const value = req.body?.value;

    if (key === 'app_settings') {
      const patch = value && typeof value === 'object' ? (value as Partial<AppSettings>) : {};
      state.settings = {
        ...state.settings,
        ...patch,
      };
      res.json({
        ok: true,
        settings: state.settings,
        pipelineRuntime: buildPipelineRuntime(),
      });
      return;
    }

    if (key === 'youtube_cookies' || key === 'mixcloud_cookies') {
      const parsed = parseCookiesPayload(value);
      if (key === 'youtube_cookies') {
        state.youtubeCookies = parsed;
      } else {
        state.mixcloudCookies = parsed;
      }
      res.json({
        ok: true,
        cookies: parsed
          ? { configured: true, lineCount: parsed.lineCount, updatedAt: parsed.updatedAt }
          : { configured: false, lineCount: 0 },
      });
      return;
    }

    res.status(400).json({ error: 'Unknown settings key' });
  });

  app.all('/api/*', (_req, res) => {
    res.status(404).json({ error: 'API endpoint not found' });
  });
}

async function startServer() {
  const app = express();

  registerApiRoutes(app);

  if (process.env.NODE_ENV !== 'production') {
    const hmrDisabled = process.env.DISABLE_HMR === 'true';
    const vite = await createViteServer({
      server: {
        middlewareMode: true,
        ...(hmrDisabled ? { hmr: false, ws: false } : {}),
      },
      appType: 'spa',
    });
    if (hmrDisabled) {
      app.get('/@vite/client', (_req, res) => {
        res.setHeader('Content-Type', 'application/javascript; charset=utf-8');
        res.setHeader('Cache-Control', 'no-store');
        res.send(`import "/node_modules/vite/dist/client/env.mjs";
const sheetsMap = new Map();
const linkSheetsMap = new Map();
if ("document" in globalThis) {
  document.querySelectorAll("style[data-vite-dev-id]").forEach((el) => {
    sheetsMap.set(el.getAttribute("data-vite-dev-id"), el);
  });
  document.querySelectorAll('link[rel="stylesheet"][data-vite-dev-id]').forEach((el) => {
    linkSheetsMap.set(el.getAttribute("data-vite-dev-id"), el);
  });
}
let lastInsertedStyle;
export function updateStyle(id, content) {
  if (linkSheetsMap.has(id)) return;
  let style = sheetsMap.get(id);
  if (!style) {
    style = document.createElement("style");
    style.setAttribute("type", "text/css");
    style.setAttribute("data-vite-dev-id", id);
    style.textContent = content;
    if (!lastInsertedStyle) {
      document.head.appendChild(style);
      setTimeout(() => {
        lastInsertedStyle = undefined;
      }, 0);
    } else {
      lastInsertedStyle.insertAdjacentElement("afterend", style);
    }
    lastInsertedStyle = style;
  } else if (style.textContent !== content) {
    style.textContent = content;
  }
  sheetsMap.set(id, style);
}
export function removeStyle(id) {
  if (linkSheetsMap.has(id)) {
    document
      .querySelectorAll(\`link[rel="stylesheet"][data-vite-dev-id="\${CSS.escape(id)}"]\`)
      .forEach((el) => el.remove());
    linkSheetsMap.delete(id);
  }
  const style = sheetsMap.get(id);
  if (style) {
    document.head.removeChild(style);
    sheetsMap.delete(id);
  }
}
export function createHotContext() {
  return {
    data: {},
    accept() {},
    acceptExports() {},
    dispose() {},
    prune() {},
    invalidate() {},
    on() {},
    off() {},
    send() {},
  };
}
export function injectQuery(url, queryToInject) {
  if (url[0] !== "." && url[0] !== "/") return url;
  const pathname = url.replace(/[?#].*$/, "");
  const { search, hash } = new URL(url, "http://vite.dev");
  return \`\${pathname}?\${queryToInject}\${search ? "&" + search.slice(1) : ""}\${hash || ""}\`;
}
export class ErrorOverlay extends HTMLElement {}
`);
      });
    }
    app.use(vite.middlewares);
  } else {
    const distDir = path.resolve(process.cwd(), 'dist');
    app.use(express.static(distDir));
    app.get('*', (_req, res) => {
      res.sendFile(path.resolve(distDir, 'index.html'));
    });
  }

  app.listen(PORT, HOST, () => {
    console.log(`SetCast server running on http://${HOST}:${PORT}`);
  });
}

void startServer();
