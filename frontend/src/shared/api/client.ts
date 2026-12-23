import type {
  AppSettings,
  FeedCachePayload,
  PipelineRuntimeInfo,
  PublishedRecord,
  PublishJob,
  QueueStats,
  TelegramConfigStatus,
} from '../../../../contracts/types.ts';

export interface BootstrapPayload {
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

// Keep session token strictly in memory (never in localStorage).
let sessionToken = '';
let authFailureListener: (() => void) | null = null;
let bootstrapCache: { fetchedAt: number; promise: Promise<BootstrapPayload> } | null = null;

export function setAuthToken(token: string): void {
  sessionToken = token.trim();
  bootstrapCache = null;
}

export function onAuthFailure(listener: (() => void) | null): void {
  authFailureListener = listener;
}

export function invalidateBootstrapCache(): void {
  bootstrapCache = null;
}

export async function apiFetch<T>(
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
