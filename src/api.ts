import {
  GENRE_OPTIONS,
  type AppSettings,
  type AudioFormat,
  type AudioSearchCandidate,
  type AuthStatus,
  type FeedCachePayload,
  type GenreOption,
  type MixcloudCookiesStatus,
  type PipelineRuntimeInfo,
  type PublishedRecord,
  type PublishJob,
  type PublishMode,
  type QueueStats,
  type TelegramConfigStatus,
  type TrackItem,
  type TracklistDetails,
  type TracklistSummary,
  type VpsHealthReport,
  type YouTubeCookiesStatus,
} from '../shared/types.ts';
import {
  assertSafeTracklistUrl,
  importTracklistDetailsFromHtml,
} from './utils/tracklistHtmlParser.ts';

interface BootstrapPayload {
  settings: Partial<AppSettings> | null;
  pipelineRuntime?: PipelineRuntimeInfo | null;
  autoPollState: {
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  } | null;
  youtubeCookies: {
    lineCount?: number;
    updatedAt?: string;
  } | null;
  mixcloudCookies?: {
    lineCount?: number;
    updatedAt?: string;
  } | null;
  telegramMeta?: TelegramConfigStatus | null;
  feedCache?: FeedCachePayload | null;
  history: PublishedRecord[];
  jobs: PublishJob[];
  queueStats?: QueueStats;
  trackedCount?: number;
}

const DEFAULT_SETTINGS: AppSettings = {
  audioFormat: 'mp3',
  publishMode: 'photo_then_audio',
  splitLongSets: false,
  autoPollEnabled: true,
  autoPollIntervalMinutes: 30,
  collectorMaxEnqueue: 100,
  enrichMode: '',
  enrichIntervalMinutes: 30,
  enrichMaxPerRun: 10,
  enrichRateLimitCooldownMinutes: 15,
  trackedEnabled: true,
  trackedIntervalMinutes: 20,
  trackedMinAgeHours: 6,
  trackedMaxPerRun: 3,
  autoPublishGenres: [],
  includeGenresHashtags: true,
  includeSourceLink: true,
  customFooter: '',
  executionBackend: 'vps',
};

// Keep session token strictly in memory (never in localStorage).
let sessionToken = '';
let authFailureListener: (() => void) | null = null;
let bootstrapCache: { fetchedAt: number; promise: Promise<BootstrapPayload> } | null = null;

export function setAuthToken(token: string): void {
  sessionToken = token.trim();
  bootstrapCache = null;
}

export function getAuthToken(): string {
  return sessionToken;
}

export function onAuthFailure(listener: (() => void) | null): void {
  authFailureListener = listener;
}

function invalidateBootstrapCache(): void {
  bootstrapCache = null;
}

async function apiFetch<T>(
  path: string,
  init?: RequestInit & { skipAuthRedirect?: boolean },
): Promise<T> {
  const headers: Record<string, string> = {
    ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
    ...(init?.headers ? (init.headers as Record<string, string>) : {}),
  };
  if (sessionToken) {
    headers.Authorization = `Bearer ${sessionToken}`;
  }

  let res: Response;
  try {
    res = await fetch(path, {
      ...init,
      headers,
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(`Нет связи с VPS сервером (${path}): ${msg}`);
  }

  const text = await res.text();
  let data: (T & { error?: string }) | null = null;
  try {
    data = text ? (JSON.parse(text) as T & { error?: string }) : ({} as T & { error?: string });
  } catch {
    throw new Error(`Сервер вернул некорректный ответ (HTTP ${res.status}).`);
  }

  if (res.status === 401 && !init?.skipAuthRedirect) {
    sessionToken = '';
    bootstrapCache = null;
    if (authFailureListener) authFailureListener();
  }

  if (!res.ok) {
    throw new Error(data?.error || `Ошибка сервера (HTTP ${res.status})`);
  }
  return data;
}

// ---------- Health & Auth ----------

export async function fetchVpsHealth(): Promise<VpsHealthReport> {
  return apiFetch<VpsHealthReport>('/api/health', { method: 'GET', skipAuthRedirect: true });
}

export async function fetchAuthStatus(): Promise<AuthStatus> {
  return apiFetch<AuthStatus>('/api/auth/status', { method: 'GET', skipAuthRedirect: true });
}

export async function setupAdminPassword(password: string): Promise<{ token: string; expiresAt: string; mode: string }> {
  const res = await apiFetch<{ token: string; expiresAt: string; mode: string }>('/api/auth/setup', {
    method: 'POST',
    body: JSON.stringify({ password }),
    skipAuthRedirect: true,
  });
  setAuthToken(res.token);
  return res;
}

export async function loginAdmin(password: string): Promise<{ token: string; expiresAt: string; mode: string }> {
  const res = await apiFetch<{ token: string; expiresAt: string; mode: string }>('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify({ password }),
    skipAuthRedirect: true,
  });
  setAuthToken(res.token);
  return res;
}

export async function logoutAdmin(): Promise<void> {
  await apiFetch('/api/auth/logout', { method: 'POST', skipAuthRedirect: true }).catch(() => {});
  setAuthToken('');
}

// ---------- Bootstrap ----------

export async function fetchBootstrap(force = false): Promise<BootstrapPayload> {
  if (!force && bootstrapCache && Date.now() - bootstrapCache.fetchedAt < 2000) {
    return bootstrapCache.promise;
  }
  const promise = apiFetch<BootstrapPayload>('/api/bootstrap', { method: 'GET' }).catch((err) => {
    bootstrapCache = null;
    throw err;
  });
  bootstrapCache = { fetchedAt: Date.now(), promise };
  return promise;
}

// ---------- Genres, Feed & Inspection ----------

export async function fetchGenres(): Promise<{ genres: GenreOption[] }> {
  try {
    return await apiFetch<{ genres: GenreOption[] }>('/api/genres', {
      method: 'GET',
      skipAuthRedirect: true,
    });
  } catch {
    return { genres: GENRE_OPTIONS };
  }
}

export async function fetchTracklists(params: {
  genre: string;
  onlyAudio: boolean;
  forceRefresh?: boolean;
}): Promise<{
  items: TracklistSummary[];
  updatedAt: string | null;
  source: string | null;
}> {
  const qs = new URLSearchParams();
  if (params.genre) qs.set('genre', params.genre);
  qs.set('onlyAudio', params.onlyAudio ? '1' : '0');
  if (params.forceRefresh) qs.set('refresh', '1');
  return apiFetch(`/api/tracklists?${qs.toString()}`, { method: 'GET' });
}

export async function inspectTracklist(
  rawUrl: string,
  _summary?: TracklistSummary,
): Promise<{ details: TracklistDetails }> {
  const safeUrl = assertSafeTracklistUrl(rawUrl).toString();
  return apiFetch<{ details: TracklistDetails }>('/api/inspect', {
    method: 'POST',
    body: JSON.stringify({ url: safeUrl }),
  });
}

export async function searchAudioCandidates(params: {
  title: string;
  performer?: string;
  date?: string;
  duration?: string;
  includeYtdlp?: boolean;
}): Promise<{ candidates: AudioSearchCandidate[] }> {
  return apiFetch<{ candidates: AudioSearchCandidate[] }>('/api/search-audio', {
    method: 'POST',
    body: JSON.stringify(params),
  });
}

export async function importTracklistHtml(
  html: string,
  url?: string,
): Promise<{ details: TracklistDetails }> {
  return { details: importTracklistDetailsFromHtml(html, url) };
}

// ---------- Jobs & Queue ----------

export async function fetchJobs(): Promise<{ jobs: PublishJob[]; queueStats?: QueueStats }> {
  return apiFetch<{ jobs: PublishJob[]; queueStats?: QueueStats }>('/api/jobs', { method: 'GET' });
}

export async function createJob(payload: {
  tracklistId?: string;
  tracklistUrl: string;
  title?: string;
  performer?: string;
  artworkUrl?: string;
  format: AudioFormat;
  publishMode: PublishMode;
  sendToTelegram: boolean;
  customAudioUrl?: string;
  customArtworkUrl?: string;
}): Promise<{ job: PublishJob; queueStats?: QueueStats }> {
  const res = await apiFetch<{ job: PublishJob; queueStats?: QueueStats }>('/api/jobs', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  invalidateBootstrapCache();
  return res;
}

export async function retryJob(jobId: string): Promise<{ job: PublishJob; queueStats?: QueueStats }> {
  const res = await apiFetch<{ job: PublishJob; queueStats?: QueueStats }>(
    `/api/jobs/${encodeURIComponent(jobId)}/retry`,
    { method: 'POST' },
  );
  invalidateBootstrapCache();
  return res;
}

export async function deleteJob(jobId: string): Promise<{ jobs: PublishJob[] }> {
  const res = await apiFetch<{ jobs: PublishJob[] }>(`/api/jobs/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  });
  invalidateBootstrapCache();
  return res;
}

export async function clearFinishedJobsApi(): Promise<{ jobs: PublishJob[] }> {
  const res = await apiFetch<{ jobs: PublishJob[] }>('/api/jobs', { method: 'DELETE' });
  invalidateBootstrapCache();
  return res;
}

export async function triggerAutoPollNow(): Promise<{
  lastPollAt: string;
  lastPollResult: { scanned: number; enqueued: number };
}> {
  const res = await apiFetch<{
    ok: boolean;
    lastPollAt: string;
    lastPollResult: { scanned: number; enqueued: number };
  }>('/api/poll/now', { method: 'POST' });
  invalidateBootstrapCache();
  return {
    lastPollAt: res.lastPollAt,
    lastPollResult: res.lastPollResult,
  };
}

// ---------- History & Telegram ----------

export async function fetchHistory(): Promise<{ history: PublishedRecord[] }> {
  return apiFetch<{ history: PublishedRecord[] }>('/api/history', { method: 'GET' });
}

export async function deleteHistoryRecord(
  tracklistId: string,
  deleteFromTelegram = false,
): Promise<{
  history: PublishedRecord[];
  jobs?: PublishJob[];
  deletedTelegramCount?: number;
  telegramWarning?: string;
}> {
  const res = await apiFetch<{
    ok: boolean;
    deletedTelegramCount?: number;
    telegramWarning?: string;
  }>('/api/telegram/delete-post', {
    method: 'POST',
    body: JSON.stringify({ tracklistId, deleteFromTelegram }),
  });
  invalidateBootstrapCache();
  const boot = await fetchBootstrap(true);
  return {
    history: boot.history || [],
    jobs: boot.jobs || [],
    deletedTelegramCount: res.deletedTelegramCount,
    telegramWarning: res.telegramWarning,
  };
}

export async function clearHistoryApi(): Promise<{ history: PublishedRecord[]; jobs?: PublishJob[] }> {
  await apiFetch('/api/history', { method: 'DELETE' });
  invalidateBootstrapCache();
  const boot = await fetchBootstrap(true);
  return {
    history: boot.history || [],
    jobs: boot.jobs || [],
  };
}

export async function fetchTelegramConfig(force = false): Promise<{ config: TelegramConfigStatus }> {
  return apiFetch<{ config: TelegramConfigStatus }>(
    `/api/telegram/status${force ? '?force=1' : ''}`,
    { method: 'GET' },
  );
}

export async function saveAndVerifyTelegramConfig(payload: {
  channelId: string;
}): Promise<{
  config: TelegramConfigStatus;
  verified: { botUsername: string; channelTitle: string };
}> {
  const res = await apiFetch<{
    config: TelegramConfigStatus;
    verified: { botUsername: string; channelTitle: string };
  }>('/api/telegram/verify', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  invalidateBootstrapCache();
  return res;
}

export async function setupTelegramWebhook(publicBaseUrl?: string): Promise<{
  ok: boolean;
  webhookUrl: string;
  config: TelegramConfigStatus;
}> {
  const res = await apiFetch<{
    ok: boolean;
    webhookUrl: string;
    config: TelegramConfigStatus;
  }>('/api/telegram/setup-webhook', {
    method: 'POST',
    body: JSON.stringify({ publicBaseUrl }),
  });
  invalidateBootstrapCache();
  return res;
}

// ---------- Settings & Cookies ----------

export async function fetchSettings(): Promise<{
  settings: AppSettings;
  autoPollStatus: {
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  };
}> {
  const data = await fetchBootstrap();
  return {
    settings: { ...DEFAULT_SETTINGS, ...(data.settings || {}) },
    autoPollStatus: {
      lastPollAt: data.autoPollState?.lastPollAt || null,
      lastPollResult: data.autoPollState?.lastPollResult || null,
    },
  };
}

export async function saveSettings(
  patch: Partial<AppSettings>,
): Promise<{ settings: AppSettings; pipelineRuntime?: PipelineRuntimeInfo | null }> {
  const current = (await fetchSettings()).settings;
  const updated: AppSettings = {
    ...current,
    ...patch,
    splitLongSets: false,
    executionBackend: 'vps',
    autoPollIntervalMinutes: Math.max(
      5,
      Math.min(360, Number(patch.autoPollIntervalMinutes ?? current.autoPollIntervalMinutes) || 30),
    ),
    collectorMaxEnqueue: Math.max(
      1,
      Math.min(100, Number(patch.collectorMaxEnqueue ?? current.collectorMaxEnqueue) || 100),
    ),
    enrichIntervalMinutes: Math.max(
      5,
      Math.min(180, Number(patch.enrichIntervalMinutes ?? current.enrichIntervalMinutes) || 30),
    ),
    enrichMaxPerRun: Math.max(
      1,
      Math.min(20, Number(patch.enrichMaxPerRun ?? current.enrichMaxPerRun) || 10),
    ),
    enrichRateLimitCooldownMinutes: Math.max(
      5,
      Math.min(
        120,
        Number(patch.enrichRateLimitCooldownMinutes ?? current.enrichRateLimitCooldownMinutes) || 15,
      ),
    ),
    trackedIntervalMinutes: Math.max(
      10,
      Math.min(720, Number(patch.trackedIntervalMinutes ?? current.trackedIntervalMinutes) || 20),
    ),
    trackedMinAgeHours: Math.max(
      1,
      Math.min(48, Number(patch.trackedMinAgeHours ?? current.trackedMinAgeHours) || 6),
    ),
    trackedMaxPerRun: Math.max(
      0,
      Math.min(10, Number(patch.trackedMaxPerRun ?? current.trackedMaxPerRun ?? 3)),
    ),
  };
  const res = await apiFetch<{
    ok: boolean;
    settings?: Partial<AppSettings>;
    pipelineRuntime?: PipelineRuntimeInfo | null;
  }>('/api/settings', {
    method: 'PUT',
    body: JSON.stringify({ key: 'app_settings', value: updated }),
  });
  invalidateBootstrapCache();
  return {
    settings: { ...DEFAULT_SETTINGS, ...(res.settings || updated) },
    pipelineRuntime: res.pipelineRuntime ?? null,
  };
}

export async function fetchYouTubeCookies(): Promise<{ cookies: YouTubeCookiesStatus }> {
  const data = await fetchBootstrap();
  const c = data.youtubeCookies;
  return {
    cookies: {
      configured: Boolean(c && (c.lineCount ?? 0) > 0),
      lineCount: c?.lineCount ?? 0,
      updatedAt: c?.updatedAt,
    },
  };
}

export async function saveYouTubeCookies(content: string): Promise<{ cookies: YouTubeCookiesStatus }> {
  const res = await apiFetch<{ cookies: YouTubeCookiesStatus }>('/api/settings', {
    method: 'PUT',
    body: JSON.stringify({ key: 'youtube_cookies', value: { content } }),
  });
  invalidateBootstrapCache();
  return res;
}

export async function deleteYouTubeCookies(): Promise<{ cookies: YouTubeCookiesStatus }> {
  const res = await apiFetch<{ cookies: YouTubeCookiesStatus }>('/api/settings', {
    method: 'PUT',
    body: JSON.stringify({ key: 'youtube_cookies', value: null }),
  });
  invalidateBootstrapCache();
  return res;
}

export async function fetchMixcloudCookies(): Promise<{ cookies: MixcloudCookiesStatus }> {
  const data = await fetchBootstrap();
  const c = data.mixcloudCookies;
  return {
    cookies: {
      configured: Boolean(c && (c.lineCount ?? 0) > 0),
      lineCount: c?.lineCount ?? 0,
      updatedAt: c?.updatedAt,
    },
  };
}

export async function saveMixcloudCookies(content: string): Promise<{ cookies: MixcloudCookiesStatus }> {
  const res = await apiFetch<{ cookies: MixcloudCookiesStatus }>('/api/settings', {
    method: 'PUT',
    body: JSON.stringify({ key: 'mixcloud_cookies', value: { content } }),
  });
  invalidateBootstrapCache();
  return res;
}

export async function deleteMixcloudCookies(): Promise<{ cookies: MixcloudCookiesStatus }> {
  const res = await apiFetch<{ cookies: MixcloudCookiesStatus }>('/api/settings', {
    method: 'PUT',
    body: JSON.stringify({ key: 'mixcloud_cookies', value: null }),
  });
  invalidateBootstrapCache();
  return res;
}

// ---------- Published Telegram Post Editing ----------

function parseTracksTextClient(tracksText: string): TrackItem[] {
  const lines = tracksText
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  return lines.map((line, idx) => {
    const cueMatch = line.match(/^[\[(]?(\d{1,3}:\d{2}(?::\d{2})?)[\])]?\s+(.+)$/);
    if (cueMatch) {
      const parts = cueMatch[1].split(':').map(Number);
      const cueSeconds =
        parts.length === 3
          ? parts[0] * 3600 + parts[1] * 60 + parts[2]
          : parts[0] * 60 + parts[1];
      return {
        position: String(idx + 1).padStart(2, '0'),
        cueSeconds: Number.isFinite(cueSeconds) ? cueSeconds : null,
        cueFormatted: cueMatch[1],
        title: cueMatch[2].trim(),
      };
    }
    const numMatch = line.match(/^(\d{1,3})[.)]\s+(.+)$/);
    if (numMatch) {
      return {
        position: numMatch[1],
        cueSeconds: null,
        cueFormatted: '',
        title: numMatch[2].trim(),
      };
    }
    return {
      position: String(idx + 1).padStart(2, '0'),
      cueSeconds: null,
      cueFormatted: '',
      title: line,
    };
  });
}

export async function updatePublishedTelegramPost(
  tracklistId: string,
  payload: {
    tracksText?: string;
    genres?: string;
    date?: string;
    customFooter?: string;
    includeGenresHashtags?: boolean;
    includeSourceLink?: boolean;
    updateHeader?: boolean;
    customArtworkUrl?: string;
    targetPlacement?: 'audio_caption' | 'messages';
    deleteOldComments?: boolean;
    overrideTargetInput?: string;
    overrideTargetKind?: 'tracklist_message' | 'audio_caption' | 'photo_caption';
  },
): Promise<{ record: PublishedRecord; history: PublishedRecord[]; deletedCommentCount?: number }> {
  const tracks =
    typeof payload.tracksText === 'string' && payload.tracksText.trim()
      ? parseTracksTextClient(payload.tracksText)
      : undefined;

  const res = await apiFetch<{
    record: PublishedRecord;
    deletedCommentCount?: number;
  }>('/api/telegram/update-post', {
    method: 'POST',
    body: JSON.stringify({
      tracklistId,
      tracks,
      genres: payload.genres,
      date: payload.date,
      customFooter: payload.customFooter,
      includeGenresHashtags: payload.includeGenresHashtags,
      includeSourceLink: payload.includeSourceLink,
      updateHeader: payload.updateHeader,
      customArtworkUrl: payload.customArtworkUrl,
      targetPlacement: payload.targetPlacement,
      deleteOldComments: payload.deleteOldComments,
    }),
  });

  invalidateBootstrapCache();
  const { history } = await fetchHistory();
  return {
    record: res.record,
    history,
    deletedCommentCount: res.deletedCommentCount,
  };
}

export async function extractTracklistToAudioCaption(tracklistId: string): Promise<{
  record: PublishedRecord;
  history: PublishedRecord[];
  deletedCommentCount?: number;
}> {
  const boot = await fetchBootstrap();
  const record = (boot.history || []).find((h) => h.tracklistId === tracklistId);
  if (!record) {
    throw new Error('Запись не найдена в базе SQLite.');
  }
  const appSettings = { ...DEFAULT_SETTINGS, ...(boot.settings || {}) };
  const res = await apiFetch<{
    record: PublishedRecord;
    deletedCommentCount?: number;
  }>('/api/telegram/update-post', {
    method: 'POST',
    body: JSON.stringify({
      tracklistId,
      tracks: record.tracks || [],
      genres: record.genres,
      date: record.date,
      customFooter: appSettings.customFooter,
      includeGenresHashtags: appSettings.includeGenresHashtags,
      includeSourceLink: appSettings.includeSourceLink,
      targetPlacement: 'audio_caption',
      deleteOldComments: true,
    }),
  });

  invalidateBootstrapCache();
  const { history } = await fetchHistory();
  return {
    record: res.record,
    history,
    deletedCommentCount: res.deletedCommentCount,
  };
}
