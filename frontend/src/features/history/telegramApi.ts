import {
  DEFAULT_SETTINGS,
  type PublishedRecord,
  type PublishJob,
  type TelegramConfigStatus,
  type TrackItem,
} from '../../../../contracts/types.ts';
import { apiFetch, fetchBootstrap, invalidateBootstrapCache } from '../../shared/api/client.ts';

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

async function moveTracklistPlacement(
  tracklistId: string,
  targetPlacement: 'audio_caption' | 'messages',
): Promise<{
  record: PublishedRecord;
  history: PublishedRecord[];
  deletedCommentCount?: number;
}> {
  const boot = await fetchBootstrap();
  let record = (boot.history || []).find((h) => h.tracklistId === tracklistId);
  if (!record) {
    const { history } = await fetchHistory();
    record = history.find((h) => h.tracklistId === tracklistId);
  }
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
      targetPlacement,
      deleteOldComments: targetPlacement === 'audio_caption',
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

/**
 * Переносит треклист опубликованного поста из ветки комментариев (`messages`)
 * обратно в подпись аудиофайла (`audio_caption`), удаляя старые комментарии.
 *
 * @param tracklistId Идентификатор сета в SQLite `history`.
 * @example
 * ```ts
 * const { record, deletedCommentCount } = await extractTracklistToAudioCaption('abc123');
 * ```
 */
export async function extractTracklistToAudioCaption(tracklistId: string): Promise<{
  record: PublishedRecord;
  history: PublishedRecord[];
  deletedCommentCount?: number;
}> {
  return moveTracklistPlacement(tracklistId, 'audio_caption');
}

/**
 * Переносит треклист опубликованного поста из подписи аудио (`audio_caption`)
 * в ветку комментариев (`messages`), используя сохранённую связку `telegram_forwards`.
 *
 * @param tracklistId Идентификатор сета в SQLite `history`.
 * @throws Error если запись не найдена в SQLite или сервер не смог определить ветку обсуждения.
 * @example
 * ```ts
 * const { record } = await moveTracklistToComments('abc123');
 * ```
 */
export async function moveTracklistToComments(tracklistId: string): Promise<{
  record: PublishedRecord;
  history: PublishedRecord[];
  deletedCommentCount?: number;
}> {
  return moveTracklistPlacement(tracklistId, 'messages');
}
