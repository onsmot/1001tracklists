import {
  GENRE_OPTIONS,
  type AudioSearchCandidate,
  type GenreOption,
  type TracklistDetails,
  type TracklistSummary,
} from '../../../../contracts/types.ts';
import {
  assertSafeTracklistUrl,
  importTracklistDetailsFromHtml,
} from '../../shared/utils/tracklistHtmlParser.ts';
import { apiFetch } from '../../shared/api/client.ts';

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
