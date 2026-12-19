import {
  GENRE_OPTIONS,
  type AudioPlatform,
  type MediaSource,
  type TrackItem,
  type TracklistDetails,
  type TracklistSummary,
} from '../../shared/types.ts';

const ALLOWED_TRACKLIST_HOSTS = new Set([
  'www.1001tracklists.com',
  '1001tracklists.com',
  '1001.tl',
]);

export function assertSafeTracklistUrl(rawUrl: string): URL {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error('Некорректный URL. Укажите ссылку вида https://www.1001tracklists.com/tracklist/...');
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new Error('Разрешены только HTTP/HTTPS ссылки.');
  }
  if (!ALLOWED_TRACKLIST_HOSTS.has(parsed.hostname.toLowerCase())) {
    throw new Error('Разрешены только ссылки с домена 1001tracklists.com или 1001.tl.');
  }
  return parsed;
}

export function extractTracklistIdFromUrl(url: string): string {
  const m = url.match(/\/tracklist\/([a-z0-9]+)/i) || url.match(/^https?:\/\/1001\.tl\/([a-z0-9]+)/i);
  if (m?.[1]) return m[1];
  return `tl-${Math.abs(hashString(url)).toString(36)}`;
}

function hashString(str: string): number {
  let h = 0;
  for (let i = 0; i < str.length; i += 1) {
    h = (Math.imul(31, h) + str.charCodeAt(i)) | 0;
  }
  return h;
}

export function splitPerformerAndTitle(fullTitle: string): { performer: string; setTitle: string } {
  const withoutDate = fullTitle.replace(/\s+\d{4}-\d{2}-\d{2}$/, '').trim();
  const sepIdx = withoutDate.indexOf(' - ');
  if (sepIdx > 0) {
    return {
      performer: withoutDate.slice(0, sepIdx).trim(),
      setTitle: withoutDate.slice(sepIdx + 3).trim(),
    };
  }
  return {
    performer: 'Various Artists',
    setTitle: withoutDate,
  };
}

export function formatCueSeconds(seconds: number | null): string {
  if (seconds === null || Number.isNaN(seconds) || seconds < 0) return '';
  const total = Math.floor(seconds);
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
}

export function parseCueTextToSeconds(raw: string | null | undefined): number | null {
  if (!raw) return null;
  const cleaned = raw.replace(/[\[\]()]/g, '').trim();
  if (!cleaned) return null;
  if (/^\d+$/.test(cleaned)) {
    const n = Number(cleaned);
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  const match = cleaned.match(/^(\d{1,3}):(\d{2})(?::(\d{2}))?$/);
  if (!match) return null;
  if (match[3] !== undefined) {
    const hrs = Number(match[1]);
    const mins = Number(match[2]);
    const secs = Number(match[3]);
    if (mins >= 60 || secs >= 60) return null;
    return hrs * 3600 + mins * 60 + secs;
  }
  const mins = Number(match[1]);
  const secs = Number(match[2]);
  if (secs >= 60) return null;
  return mins * 60 + secs;
}

export function sanitizeTracklistCues(tracks: TrackItem[]): TrackItem[] {
  const normalized = tracks.map((t) => {
    const parsed =
      t.cueSeconds !== null && Number.isFinite(t.cueSeconds)
        ? t.cueSeconds
        : parseCueTextToSeconds(t.cueFormatted);
    return { ...t, cueSeconds: parsed };
  });
  const hasAnyPositiveCue = normalized.some((t) => t.cueSeconds !== null && t.cueSeconds > 0);
  return normalized.map((t, index) => {
    const isPlaceholderZero = t.cueSeconds === 0 && (!hasAnyPositiveCue || index > 0);
    const cueSeconds = isPlaceholderZero ? null : t.cueSeconds;
    return {
      ...t,
      cueSeconds,
      cueFormatted: formatCueSeconds(cueSeconds),
    };
  });
}

export function matchesGenreFilter(item: TracklistSummary, genreSlug: string): boolean {
  if (!genreSlug) return true;
  const opt = GENRE_OPTIONS.find((g) => g.slug === genreSlug);
  const tokens = (opt?.label || genreSlug)
    .toLowerCase()
    .split(/[/,&]+|\s+/)
    .map((t) => t.trim())
    .filter((t) => t.length >= 3);
  if (tokens.length === 0) return true;
  const hay = `${item.genres} ${item.title}`.toLowerCase();
  if (genreSlug === 'melodic-house-techno') {
    return hay.includes('melodic house') || hay.includes('melodic techno');
  }
  if (genreSlug === 'house') {
    return (
      /\bhouse\b/i.test(hay) &&
      !hay.includes('tech house') &&
      !hay.includes('deep house') &&
      !hay.includes('afro house') &&
      !hay.includes('bass house') &&
      !hay.includes('progressive house')
    );
  }
  return tokens.every((tok) => hay.includes(tok));
}

function cleanText(text: string | null | undefined): string {
  return (text || '').replace(/\s+/g, ' ').trim();
}

function normalizeArtworkUrl(raw: string | null | undefined): string {
  if (!raw || raw.includes('/images/static/empty.png') || raw.includes('empty.png')) return '';
  if (raw.startsWith('//')) return `https:${raw}`;
  if (raw.startsWith('/')) return `https://www.1001tracklists.com${raw}`;
  return raw;
}

function extractMediaSourcesClient(doc: Document, rawHtml: string): MediaSource[] {
  const sources: MediaSource[] = [];
  const seenUrls = new Set<string>();

  const addSource = (platform: AudioPlatform, url: string, label: string, downloadable: boolean) => {
    const cleaned = url.trim();
    if (!cleaned || seenUrls.has(cleaned)) return;
    seenUrls.add(cleaned);
    sources.push({ platform, url: cleaned, label, downloadable });
  };

  const reservedMixcloud = new Set([
    'widget', 'discover', 'categories', 'upload', 'uploads', 'pro', 'search', 'tag', 'tags',
    'user', 'users', 'about', 'terms', 'privacy', 'developers', 'cdn-cgi', 'select', 'live',
    'settings', 'stream', 'dashboard', 'help', 'support', 'jobs', 'press', 'legal', 'api', 'oembed',
  ]);
  const normalizeMixcloudUrl = (raw: string): string | null => {
    const cleaned = raw.replace(/&amp;/gi, '&').replace(/\\\//g, '/').trim();
    if (!cleaned) return null;
    const withProto = cleaned.startsWith('//')
      ? `https:${cleaned}`
      : cleaned.startsWith('/')
        ? `https://www.mixcloud.com${cleaned}`
        : cleaned;
    if (!withProto.toLowerCase().includes('mixcloud.com')) return null;
    try {
      const parsed = new URL(withProto);
      const host = parsed.hostname.toLowerCase();
      if (host !== 'mixcloud.com' && !host.endsWith('.mixcloud.com')) return null;
      if (parsed.pathname.toLowerCase().includes('/widget/') || host === 'player-widget.mixcloud.com') {
        const feed = parsed.searchParams.get('feed');
        if (!feed) return null;
        const decoded = decodeURIComponent(feed).trim();
        return normalizeMixcloudUrl(
          decoded.startsWith('http') ? decoded : `https://www.mixcloud.com${decoded.startsWith('/') ? '' : '/'}${decoded}`,
        );
      }
      const parts = parsed.pathname.split('/').filter(Boolean);
      if (parts.length < 2) return null;
      if (reservedMixcloud.has(parts[0].toLowerCase())) return null;
      if (['uploads', 'favorites', 'followers', 'following', 'playlists', 'listen-later', 'reposts'].includes(parts[1].toLowerCase())) {
        return null;
      }
      return `https://www.mixcloud.com/${parts[0]}/${parts[1]}/`;
    } catch {
      return null;
    }
  };
  const addMixcloud = (raw: string) => {
    const norm = normalizeMixcloudUrl(raw);
    if (norm) addSource('mixcloud', norm, 'Mixcloud', true);
  };

  doc.querySelectorAll('iframe').forEach((el) => {
    const src = el.getAttribute('src') || el.getAttribute('data-src') || el.getAttribute('data-original') || '';
    if (!src) return;
    if (src.includes('w.soundcloud.com/player/')) {
      try {
        const parsed = new URL(src.startsWith('//') ? `https:${src}` : src);
        const scUrl = parsed.searchParams.get('url');
        if (scUrl) addSource('soundcloud', scUrl, 'SoundCloud', true);
      } catch {
        // ignore
      }
    } else if (src.includes('youtube.com/embed/') || src.includes('youtube-nocookie.com/embed/')) {
      const m = src.match(/embed\/([A-Za-z0-9_-]{11})/);
      if (m) addSource('youtube', `https://www.youtube.com/watch?v=${m[1]}`, 'YouTube', true);
    } else if (src.toLowerCase().includes('mixcloud.com')) {
      addMixcloud(src);
    } else if (src.includes('hearthis.at')) {
      addSource('hearthis', src.startsWith('//') ? `https:${src}` : src, 'HearThis.at', true);
    } else if (src.includes('podcasts.apple.com')) {
      addSource(
        'apple',
        src.replace(/^\/\//, 'https://').replace('embed.podcasts.apple.com', 'podcasts.apple.com'),
        'Apple Podcasts',
        true,
      );
    } else if (src.includes('bbc.co.uk/') || src.includes('bbc.com/')) {
      const m = src.match(/bbc\.(?:co\.uk|com)\/(?:programmes|sounds\/play|iplayer\/episode)\/([a-z0-9]{8})/i);
      if (m) addSource('bbc', `https://www.bbc.co.uk/programmes/${m[1].toLowerCase()}`, 'BBC Sounds', true);
    }
  });

  ['data-feed', 'data-href', 'data-url', 'data-src'].forEach((attr) => {
    doc.querySelectorAll(`[${attr}]`).forEach((el) => {
      const val = el.getAttribute(attr) || '';
      if (val.toLowerCase().includes('mixcloud')) addMixcloud(val);
    });
  });

  const unescapedRaw = rawHtml.replace(/&amp;/gi, '&').replace(/\\\//g, '/');

  for (const m of rawHtml.matchAll(/https?:\/\/api\.soundcloud\.com\/tracks\/\d+/gi)) {
    addSource('soundcloud', m[0], 'SoundCloud', true);
  }
  for (const m of rawHtml.matchAll(/https?:\/\/(?:www\.)?youtube(?:-nocookie)?\.com\/embed\/([A-Za-z0-9_-]{11})/gi)) {
    addSource('youtube', `https://www.youtube.com/watch?v=${m[1]}`, 'YouTube', true);
  }
  for (const m of rawHtml.matchAll(/id="ytWidget_([A-Za-z0-9_-]{11})"/gi)) {
    addSource('youtube', `https://www.youtube.com/watch?v=${m[1]}`, 'YouTube', true);
  }
  for (const m of unescapedRaw.matchAll(/(?:https?:)?\/\/(?:player-widget|www|app)?\.?mixcloud\.com\/widget\/iframe\/[^"'\s<>]+/gi)) {
    addMixcloud(m[0]);
  }
  for (const m of unescapedRaw.matchAll(/https?:\/\/(?:www\.)?mixcloud\.com\/[A-Za-z0-9_.\-%]+\/[A-Za-z0-9_.\-%]+\/?/gi)) {
    addMixcloud(m[0]);
  }
  for (const m of rawHtml.matchAll(/https?:\/\/(?:embed\.)?podcasts\.apple\.com\/[^"'\s<]+/gi)) {
    addSource('apple', m[0].replace('embed.podcasts.apple.com', 'podcasts.apple.com'), 'Apple Podcasts', true);
  }
  for (const m of rawHtml.matchAll(/https?:\/\/(?:www\.)?bbc\.(?:co\.uk|com)\/(?:programmes|sounds\/play|iplayer\/episode)\/([a-z0-9]{8})/gi)) {
    addSource('bbc', `https://www.bbc.co.uk/programmes/${m[1].toLowerCase()}`, 'BBC Sounds', true);
  }

  doc.querySelectorAll('#mediaTab1001 a[href]').forEach((el) => {
    const href = el.getAttribute('href') || '';
    if (!href.startsWith('http')) return;
    if (href.includes('soundcloud.com')) addSource('soundcloud', href, 'SoundCloud', true);
    else if (href.includes('youtube.com/watch') || href.includes('youtu.be/')) addSource('youtube', href, 'YouTube', true);
    else if (href.includes('hearthis.at/')) addSource('hearthis', href, 'HearThis.at', true);
    else if (href.includes('mixcloud.com/')) addMixcloud(href);
    else if (href.includes('podcasts.apple.com/')) addSource('apple', href, 'Apple Podcasts', true);
    else if (href.includes('bbc.co.uk/') || href.includes('bbc.com/')) {
      const m = href.match(/bbc\.(?:co\.uk|com)\/(?:programmes|sounds\/play|iplayer\/episode)\/([a-z0-9]{8})/i);
      addSource('bbc', m ? `https://www.bbc.co.uk/programmes/${m[1].toLowerCase()}` : href, 'BBC Sounds', true);
    } else if (/\.(mp3|m4a)(\?|$)/i.test(href)) addSource('direct', href, 'Direct Audio', true);
  });

  doc.querySelectorAll('a[href*="mixcloud.com/"]').forEach((el) => {
    const href = el.getAttribute('href') || '';
    if (href) addMixcloud(href);
  });

  const priority: Record<AudioPlatform, number> = {
    soundcloud: 1,
    apple: 2,
    hearthis: 3,
    direct: 4,
    bbc: 5,
    youtube: 6,
    mixcloud: 7,
    spotify: 8,
  };
  sources.sort((a, b) => priority[a.platform] - priority[b.platform]);
  return sources;
}

export function importTracklistDetailsFromHtml(html: string, providedUrl?: string): TracklistDetails {
  if (!html.trim() || html.length < 500) {
    throw new Error('Вставьте полный исходный HTML-код страницы треклиста (Ctrl+U → Ctrl+A → Ctrl+C).');
  }
  const parser = new DOMParser();
  const doc = parser.parseFromString(html, 'text/html');

  const extractedUrl =
    doc.querySelector('link[rel="canonical"]')?.getAttribute('href') ||
    doc.querySelector('meta[property="og:url"]')?.getAttribute('content') ||
    providedUrl ||
    '';

  if (!extractedUrl.trim()) {
    throw new Error('Не найден адрес треклиста в HTML. Убедитесь, что скопировали весь исходный код страницы.');
  }

  const resolvedUrl = assertSafeTracklistUrl(extractedUrl).toString();
  const title =
    cleanText(doc.querySelector('meta[property="og:title"]')?.getAttribute('content')) ||
    cleanText(doc.querySelector('h1#pageTitle')?.textContent) ||
    cleanText(doc.querySelector('title')?.textContent);

  if (
    !title ||
    html.includes('turnstile-container') ||
    html.includes('limited due to overuse') ||
    html.includes('Please wait, you will be forwarded')
  ) {
    throw new Error('Вставленный HTML не содержит страницу треклиста (или содержит страницу проверки).');
  }

  const id = extractTracklistIdFromUrl(resolvedUrl);
  const ogImage = normalizeArtworkUrl(doc.querySelector('meta[property="og:image"]')?.getAttribute('content'));
  const imgEl = doc.querySelector('#artworkLeft img') || doc.querySelector('#artworkTop img');
  const leftArtwork = normalizeArtworkUrl(imgEl?.getAttribute('data-src') || imgEl?.getAttribute('src'));
  const artworkUrl = ogImage || leftArtwork;

  let date = '';
  const dateMatch = title.match(/\b(\d{4}-\d{2}-\d{2})\b/);
  if (dateMatch) {
    date = dateMatch[1];
  } else {
    date = cleanText(doc.querySelector('[title="tracklist date"]')?.textContent);
  }

  const genres = cleanText(
    doc.querySelector('#tl_music_styles')?.textContent || doc.querySelector('[title="musicstyle(s)"]')?.textContent,
  );
  const duration = cleanText(doc.querySelector('[title="play time"]')?.textContent);

  const rawTracks: TrackItem[] = [];
  let rowNodes = Array.from(doc.querySelectorAll('div.tlpItem, tr.tlpItem'));
  if (rowNodes.length === 0) {
    rowNodes = Array.from(doc.querySelectorAll('div.tlpTog'));
  }

  rowNodes.forEach((row, idx) => {
    const rowId = row.getAttribute('id') || '';
    const posId = row.getAttribute('data-id') || '';
    const posText =
      cleanText(row.querySelector('[id$="_tracknumber_value"]')?.textContent) ||
      String(idx + 1).padStart(2, '0');

    const inputCandidates: Array<Element | null> = [
      row.querySelector('input[id$="_cue_seconds"], input[id*="cue_seconds"], input[name*="cue_seconds"]'),
      rowId ? doc.getElementById(`${rowId}_cue_seconds`) : null,
      posId ? doc.getElementById(`tlp${posId}_cue_seconds`) : null,
      doc.getElementById(`tlp${idx}_cue_seconds`),
    ];

    let cueFromInput: number | null = null;
    for (const inputEl of inputCandidates) {
      if (!inputEl) continue;
      const val = inputEl.getAttribute('value') ?? inputEl.getAttribute('data-value');
      if (val !== null && val.trim() !== '') {
        const n = Number(val.trim());
        if (!Number.isNaN(n) && n >= 0) {
          cueFromInput = n;
          break;
        }
      }
    }
    if (cueFromInput === null) {
      const rowDataCueSec = row.getAttribute('data-cue-seconds');
      if (rowDataCueSec && /^\d+$/.test(rowDataCueSec.trim())) {
        cueFromInput = Number(rowDataCueSec.trim());
      }
    }

    let cueFromText: number | null = parseCueTextToSeconds(row.getAttribute('data-cue'));
    if (cueFromText === null) {
      const cueNodes = row.querySelectorAll('.cueValueField, [id$="_cue"], [id$="_cue_value"], .cue, .bCue, [data-cue]');
      for (const cueNode of cueNodes) {
        const candidate = cueNode.getAttribute('data-cue') ?? cueNode.getAttribute('value') ?? cleanText(cueNode.textContent);
        const parsed = parseCueTextToSeconds(candidate);
        if (parsed !== null) {
          cueFromText = parsed;
          break;
        }
      }
    }

    let rawCueNum: number | null = null;
    if (cueFromText !== null && cueFromText > 0) rawCueNum = cueFromText;
    else if (cueFromInput !== null && cueFromInput > 0) rawCueNum = cueFromInput;
    else if (cueFromText !== null) rawCueNum = cueFromText;
    else if (cueFromInput !== null) rawCueNum = cueFromInput;

    let trackName = cleanText(row.querySelector('meta[itemprop="name"]')?.getAttribute('content'));
    if (!trackName) {
      trackName = cleanText(row.querySelector('.trackFormat, .trackValue')?.textContent);
    }
    if (!trackName) return;

    const rawPub = row.querySelector('meta[itemprop="publisher"]')?.getAttribute('content') || '';
    const label = rawPub
      ? cleanText(parser.parseFromString(rawPub, 'text/html').body.textContent) || undefined
      : undefined;

    rawTracks.push({
      position: posText,
      cueSeconds: rawCueNum,
      cueFormatted: formatCueSeconds(rawCueNum),
      title: trackName,
      label,
    });
  });

  const tracks = sanitizeTracklistCues(rawTracks);
  const mediaSources = extractMediaSourcesClient(doc, html);
  const { performer, setTitle } = splitPerformerAndTitle(title);

  return {
    id,
    url: resolvedUrl,
    title,
    performer,
    setTitle,
    date,
    duration,
    genres,
    artworkUrl,
    tracks,
    mediaSources,
  };
}
