import type {
  AudioFormat,
  PublishJob,
  PublishMode,
  QueueStats,
  TracklistDetails,
} from '../../../../contracts/types.ts';
import { apiFetch, invalidateBootstrapCache } from '../../shared/api/client.ts';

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

export async function submitJobDetails(
  jobId: string,
  details: TracklistDetails,
): Promise<{
  job: PublishJob;
  queueStats?: QueueStats;
  trackCount: number;
  mediaSourceCount: number;
}> {
  const res = await apiFetch<{
    job: PublishJob;
    queueStats?: QueueStats;
    trackCount: number;
    mediaSourceCount: number;
  }>(`/api/jobs/${encodeURIComponent(jobId)}/details`, {
    method: 'POST',
    body: JSON.stringify({ details }),
  });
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
