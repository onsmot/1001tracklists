import { AlertTriangle, Check, RotateCcw, Send, Sparkles, Upload, X } from 'lucide-react';
import { useRef, useState } from 'react';
import type {
  AppSettings,
  PublishedRecord,
  TrackItem,
  TracklistDetails,
} from '../../shared/types.ts';
import {
  importTracklistHtml,
  updatePublishedTelegramPost,
} from '../api.ts';
import { readImageFileAsDataUrl } from '../utils/imageFile.ts';
import { ArtworkImage } from './ArtworkImage.tsx';

interface EditPublishedPostModalProps {
  record: PublishedRecord;
  initialDetails?: TracklistDetails | null;
  initialPlacement?: 'audio_caption' | 'messages';
  settings: AppSettings;
  onClose: () => void;
  onUpdated: (history: PublishedRecord[], updated: PublishedRecord) => void;
}

function sanitizeClientTracks(tracks: TrackItem[]): TrackItem[] {
  const hasAnyPositiveCue = tracks.some((t) => t.cueSeconds !== null && t.cueSeconds > 0);
  return tracks.map((t, index) => {
    const isPlaceholderZero = t.cueSeconds === 0 && (!hasAnyPositiveCue || index > 0);
    if (!isPlaceholderZero && t.cueFormatted) {
      return t;
    }
    return {
      ...t,
      cueSeconds: isPlaceholderZero ? null : t.cueSeconds,
      cueFormatted: isPlaceholderZero ? '' : t.cueFormatted,
    };
  });
}

function formatTrackPrefixClient(tr: TrackItem, index: number): string {
  if (tr.cueFormatted) return tr.cueFormatted;
  const cleaned = tr.position.trim().replace(/\.$/, '');
  if (!cleaned) return `${String(index + 1).padStart(2, '0')}.`;
  if (/^\d+$/.test(cleaned)) return `${cleaned}.`;
  return cleaned;
}

function tracksToEditableText(tracks: TrackItem[]): string {
  const sanitized = sanitizeClientTracks(tracks);
  return sanitized
    .map((tr, idx) => `${formatTrackPrefixClient(tr, idx)} ${tr.title}`)
    .join('\n');
}

function parseClientTracksText(tracksText: string): Array<{ prefix: string; title: string }> {
  const lines = tracksText
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  return lines.map((line, idx) => {
    const cueMatch = line.match(/^[\[(]?(\d{1,3}:\d{2}(?::\d{2})?)[\])]?\s+(.+)$/);
    if (cueMatch) {
      return { prefix: cueMatch[1], title: cueMatch[2].trim() };
    }
    const numMatch = line.match(/^(\d{1,3}[.)])\s+(.+)$/);
    if (numMatch) {
      return { prefix: numMatch[1], title: numMatch[2].trim() };
    }
    return { prefix: `${String(idx + 1).padStart(2, '0')}.`, title: line };
  });
}

function compactTracksTextClient(text: string, maxHtmlLen = 1010): {
  compactedText: string;
  savedChars: number;
  omittedCount: number;
} {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  if (lines.length === 0) return { compactedText: text, savedChars: 0, omittedCount: 0 };

  const cleanedLines = lines.map((line) => {
    const cueMatch = line.match(/^([\[(]?\d{1,3}:\d{2}(?::\d{2})?[\])]?)\s+(.+)$/);
    const numMatch = line.match(/^(\d{1,3}[.)])\s+(.+)$/);
    const prefix = cueMatch ? cueMatch[1] : numMatch ? numMatch[1] : '';
    let title = cueMatch ? cueMatch[2].trim() : numMatch ? numMatch[2].trim() : line;

    title = title
      .replace(/\s*\((?:Original|Extended|Club|Vocal|Dub|Radio|Album|Remastered|12")\s+Mix\)/gi, '')
      .replace(/\s*-\s*(?:Original|Extended|Club|Vocal|Dub|Radio|Album)\s+Mix$/gi, '')
      .replace(/\s*\[(?:1001Tracklists|Exclusive|World Premiere|Free Download)\]/gi, '')
      .replace(/\s*\((?:feat\.|ft\.)\s*([^)]+)\)/gi, ' ft. $1')
      .replace(/\s{2,}/g, ' ')
      .trim();

    return prefix ? `${prefix} ${title}` : title;
  });

  const getHtmlLen = (trackLines: string[]) => {
    const hasHeader = trackLines.some((l) => l.includes('Треклист:'));
    return hasHeader
      ? trackLines.join('\n').length
      : ['<b>Треклист:</b>', ...trackLines].join('\n').length;
  };

  if (getHtmlLen(cleanedLines) <= maxHtmlLen) {
    const finalText = cleanedLines.join('\n');
    return {
      compactedText: finalText,
      savedChars: Math.max(0, text.length - finalText.length),
      omittedCount: 0,
    };
  }

  let bestK = cleanedLines.length;
  for (let k = cleanedLines.length - 1; k >= 1; k--) {
    const omitted = cleanedLines.length - k;
    const suffix = `...и ещё ${omitted} ${omitted === 1 ? 'трек' : omitted < 5 ? 'трека' : 'треков'}`;
    const candidateLines = [...cleanedLines.slice(0, k), suffix];
    if (getHtmlLen(candidateLines) <= maxHtmlLen) {
      bestK = k;
      break;
    }
  }

  const omitted = cleanedLines.length - bestK;
  const suffix = `...и ещё ${omitted} ${omitted === 1 ? 'трек' : omitted < 5 ? 'трека' : 'треков'}`;
  const finalLines = [...cleanedLines.slice(0, bestK), suffix];
  const finalText = finalLines.join('\n');

  return {
    compactedText: finalText,
    savedChars: Math.max(0, text.length - finalText.length),
    omittedCount: omitted,
  };
}

export function EditPublishedPostModal({
  record,
  initialDetails,
  initialPlacement,
  settings,
  onClose,
  onUpdated,
}: EditPublishedPostModalProps) {
  const seedTracks = initialDetails?.tracks || record.tracks || [];
  const [tracksText, setTracksText] = useState(() => tracksToEditableText(seedTracks));
  const [genres, setGenres] = useState(() => initialDetails?.genres || record.genres || '');
  const [date, setDate] = useState(() => initialDetails?.date || record.date || '');
  const [customFooter, setCustomFooter] = useState(() => settings.customFooter || '');
  const [updateHeader, setUpdateHeader] = useState(true);
  const [customArtworkUrl, setCustomArtworkUrl] = useState('');
  const coverFileRef = useRef<HTMLInputElement | null>(null);

  const defaultPlacement: 'audio_caption' | 'messages' =
    initialPlacement ||
    (record.telegramTracklistTarget?.placement === 'audio_caption' ? 'audio_caption' : 'messages');
  const [targetPlacement, setTargetPlacement] = useState<'audio_caption' | 'messages'>(defaultPlacement);
  const [deleteOldComments, setDeleteOldComments] = useState(true);

  const needsLegacyTarget =
    !record.telegramTracklistTarget &&
    record.publishMode !== 'audio_with_tracklist' &&
    record.publishMode !== 'audio_only';
  const [showTargetOverride, setShowTargetOverride] = useState(needsLegacyTarget);
  const [overrideTargetInput, setOverrideTargetInput] = useState('');
  const [overrideTargetKind, setOverrideTargetKind] = useState<
    'tracklist_message' | 'audio_caption' | 'photo_caption'
  >('tracklist_message');

  const [fetchNote, setFetchNote] = useState<string | null>(null);
  const [showHtmlImport, setShowHtmlImport] = useState(seedTracks.length === 0);
  const [htmlInput, setHtmlInput] = useState('');
  const [htmlLoading, setHtmlLoading] = useState(false);

  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleImportHtml = async () => {
    if (!htmlInput.trim()) return;
    setHtmlLoading(true);
    setError(null);
    setFetchNote(null);
    try {
      const res = await importTracklistHtml(htmlInput, record.tracklistUrl);
      setTracksText(tracksToEditableText(res.details.tracks));
      if (res.details.genres) setGenres(res.details.genres);
      if (res.details.date) setDate(res.details.date);
      const cueCount = sanitizeClientTracks(res.details.tracks).filter((t) => Boolean(t.cueFormatted)).length;
      if (cueCount > 0) {
        setTargetPlacement('audio_caption');
        setFetchNote(
          `Импортированы таймкоды (${cueCount} шт.)! Переключено в «В аннотации к аудио» (таймкоды станут кликабельными в плеере).`,
        );
      } else {
        setFetchNote(
          `Импортировано из HTML: ${res.details.tracks.length} треков (без таймкодов)`,
        );
      }
      setHtmlInput('');
      setShowHtmlImport(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка разбора HTML');
    } finally {
      setHtmlLoading(false);
    }
  };

  const handleCoverFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setError(null);
    try {
      const dataUrl = await readImageFileAsDataUrl(file);
      setCustomArtworkUrl(dataUrl);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось загрузить изображение');
    }
  };

  const [compactFeedback, setCompactFeedback] = useState<string | null>(null);

  const handleAutoCompact = () => {
    const res = compactTracksTextClient(tracksText, 1010);
    setTracksText(res.compactedText);
    const note =
      res.savedChars > 0
        ? `Сокращено на ${res.savedChars} симв.${res.omittedCount > 0 ? ` (умещены первые треки с таймкодами, +${res.omittedCount} в сноске)` : ''}`
        : 'Длина уже оптимизирована под 1024 симв.';
    setCompactFeedback(note);
    setError(null);
    setTimeout(() => setCompactFeedback(null), 6000);
  };

  const parsedPreviewTracks = parseClientTracksText(tracksText);
  const tracklistHtmlLength =
    parsedPreviewTracks.length > 0
      ? ['<b>Треклист:</b>', ...parsedPreviewTracks.map((tr) => `${tr.prefix} ${tr.title}`)].join('\n').length
      : 0;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      let textToSend = tracksText;
      if (targetPlacement === 'audio_caption' && tracklistHtmlLength > 1024) {
        const compacted = compactTracksTextClient(tracksText, 1010);
        textToSend = compacted.compactedText;
        setTracksText(compacted.compactedText);
      }
      const trimmedCover = customArtworkUrl.trim();
      const res = await updatePublishedTelegramPost(record.tracklistId, {
        tracksText: textToSend,
        genres,
        date,
        customFooter,
        includeGenresHashtags: settings.includeGenresHashtags,
        includeSourceLink: settings.includeSourceLink,
        updateHeader,
        customArtworkUrl: trimmedCover && trimmedCover !== record.artworkUrl ? trimmedCover : undefined,
        targetPlacement,
        deleteOldComments,
        overrideTargetInput: overrideTargetInput.trim() || undefined,
        overrideTargetKind: overrideTargetInput.trim() ? overrideTargetKind : undefined,
      });
      onUpdated(res.history, res.record);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось обновить пост в Telegram');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 dark:bg-black/75 overflow-hidden overscroll-none"
      role="dialog"
      aria-modal="true"
      aria-labelledby="edit-post-title"
    >
      <div className="w-full max-w-2xl max-h-[90vh] flex flex-col bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl shadow-xl overflow-hidden">
        <div className="px-5 py-4 border-b border-slate-200 dark:border-white/10 flex items-start justify-between gap-3 shrink-0">
          <div className="min-w-0">
            <h3 id="edit-post-title" className="text-sm font-semibold text-slate-900 dark:text-slate-100">
              Обновить опубликованный пост в Telegram
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 truncate mt-0.5">
              {record.title}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-900 dark:hover:text-white hover:bg-slate-100 dark:hover:bg-white/5 transition-colors shrink-0"
            aria-label="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="flex-1 min-h-0 overflow-y-auto overscroll-contain p-5 space-y-4">
          {/* Import fresh HTML from 1001Tracklists */}
          <div className="p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-slate-600 dark:text-slate-300">
                Появились новые таймкоды или правки на сайте?
              </span>
              <div className="flex flex-wrap items-center gap-2">
                <a
                  href={record.tracklistUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="px-2.5 py-1.5 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-sky-600 dark:text-sky-400 transition-colors"
                >
                  Открыть 1001Tracklists
                </a>
                <button
                  type="button"
                  onClick={() => setShowHtmlImport((v) => !v)}
                  className="px-2.5 py-1.5 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors"
                >
                  {showHtmlImport ? 'Скрыть HTML' : 'Вставить HTML'}
                </button>
              </div>
            </div>

            {fetchNote && (
              <div className="text-xs text-emerald-600 dark:text-emerald-400 flex items-center gap-1.5">
                <Check className="w-3.5 h-3.5 shrink-0" />
                <span>{fetchNote}</span>
              </div>
            )}

            {showHtmlImport && (
              <div className="pt-2 border-t border-slate-200 dark:border-white/10 space-y-2">
                <p className="text-[11px] text-slate-500 dark:text-slate-400">
                  Откройте{' '}
                  <a
                    href={record.tracklistUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-sky-600 dark:text-sky-400 hover:underline"
                  >
                    страницу релиза
                  </a>
                  , нажмите <span className="font-mono">Ctrl+U → Ctrl+A → Ctrl+C</span> и вставьте код ниже:
                </p>
                <textarea
                  rows={3}
                  value={htmlInput}
                  onChange={(e) => setHtmlInput(e.target.value)}
                  placeholder="Вставьте исходный HTML страницы..."
                  className="w-full p-2 text-xs font-mono bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                />
                <button
                  type="button"
                  disabled={!htmlInput.trim() || htmlLoading}
                  onClick={() => void handleImportHtml()}
                  className="px-3 py-1.5 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors"
                >
                  {htmlLoading ? 'Разбор HTML...' : 'Загрузить треклист из HTML'}
                </button>
              </div>
            )}
          </div>

          {/* Editable Tracklist */}
          <div>
            <div className="flex items-center justify-between mb-1.5">
              <label htmlFor="edit-tracks-textarea" className="text-xs font-medium text-slate-700 dark:text-slate-200">
                Треклист (по одному треку на строку)
              </label>
              <span className="text-[11px] text-slate-400 dark:text-slate-500">
                Таймкоды вида 04:15 станут кликабельными
              </span>
            </div>
            <textarea
              id="edit-tracks-textarea"
              rows={9}
              value={tracksText}
              onChange={(e) => setTracksText(e.target.value)}
              placeholder={'00:00 Artist - Intro\n04:30 Artist - Track Name\nили 01. Artist - Track (без таймкодов)'}
              className="w-full p-3 text-xs font-mono leading-relaxed bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
            />
          </div>

          {/* Header fields */}
          <div className="space-y-3 pt-1">
            <label className="inline-flex items-center gap-2 text-xs text-slate-700 dark:text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                checked={updateHeader}
                onChange={(e) => setUpdateHeader(e.target.checked)}
                className="rounded border-slate-300 dark:border-white/20 text-sky-500 focus:ring-sky-500"
              />
              Обновить также подпись в шапке (#жанры, дата, ссылка, футер)
            </label>

            {updateHeader && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                <div>
                  <label className="block text-[11px] text-slate-500 dark:text-slate-400 mb-1">Жанры</label>
                  <input
                    type="text"
                    value={genres}
                    onChange={(e) => setGenres(e.target.value)}
                    placeholder="Progressive House, Trance"
                    className="w-full h-8 px-2.5 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                  />
                </div>
                <div>
                  <label className="block text-[11px] text-slate-500 dark:text-slate-400 mb-1">Дата</label>
                  <input
                    type="text"
                    value={date}
                    onChange={(e) => setDate(e.target.value)}
                    placeholder="2026-12-08"
                    className="w-full h-8 px-2.5 text-xs font-mono bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                  />
                </div>
                <div>
                  <label className="block text-[11px] text-slate-500 dark:text-slate-400 mb-1">Футер</label>
                  <input
                    type="text"
                    value={customFooter}
                    onChange={(e) => setCustomFooter(e.target.value)}
                    placeholder="Необязательно"
                    className="w-full h-8 px-2.5 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                  />
                </div>
              </div>
            )}

            {/* Placement selector (Comments vs Audio annotation) */}
            <div className="p-3.5 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <label className="text-xs font-medium text-slate-800 dark:text-slate-200">
                  Размещение треклиста в Telegram:
                </label>
                {targetPlacement === 'audio_caption' && (
                  <span
                    className={`text-[11px] font-mono tabular-nums ${
                      tracklistHtmlLength > 1024
                        ? 'text-red-600 dark:text-red-400 font-semibold'
                        : 'text-slate-500 dark:text-slate-400'
                    }`}
                  >
                    Подпись: {tracklistHtmlLength} / 1024 симв.
                  </span>
                )}
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => setTargetPlacement('audio_caption')}
                  className={`p-2.5 rounded-lg text-left text-xs border transition-colors ${
                    targetPlacement === 'audio_caption'
                      ? 'bg-sky-50 dark:bg-sky-500/15 border-sky-500 text-sky-900 dark:text-sky-200 font-medium'
                      : 'bg-white dark:bg-[#121721] border-slate-200 dark:border-white/10 text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  <div className="font-semibold flex items-center justify-between">
                    <span>В аннотации к аудио</span>
                    {targetPlacement === 'audio_caption' && <Check className="w-3.5 h-3.5 text-sky-500" />}
                  </div>
                  <div className="text-[11px] mt-0.5 text-slate-500 dark:text-slate-400">
                    Таймкоды кликабельны прямо в плеере Telegram
                  </div>
                </button>

                <button
                  type="button"
                  onClick={() => setTargetPlacement('messages')}
                  className={`p-2.5 rounded-lg text-left text-xs border transition-colors ${
                    targetPlacement === 'messages'
                      ? 'bg-sky-50 dark:bg-sky-500/15 border-sky-500 text-sky-900 dark:text-sky-200 font-medium'
                      : 'bg-white dark:bg-[#121721] border-slate-200 dark:border-white/10 text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  <div className="font-semibold flex items-center justify-between">
                    <span>В комментариях к посту</span>
                    {targetPlacement === 'messages' && <Check className="w-3.5 h-3.5 text-sky-500" />}
                  </div>
                  <div className="text-[11px] mt-0.5 text-slate-500 dark:text-slate-400">
                    Для длинных сетов или треклистов без таймкодов
                  </div>
                </button>
              </div>

              {targetPlacement === 'audio_caption' &&
                record.telegramTracklistTarget?.placement === 'messages' && (
                  <label className="flex items-center gap-2 pt-1 text-xs text-slate-700 dark:text-slate-300 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={deleteOldComments}
                      onChange={(e) => setDeleteOldComments(e.target.checked)}
                      className="rounded border-slate-300 dark:border-white/20 text-sky-500 focus:ring-sky-500"
                    />
                    <span>Удалить предыдущее сообщение с треклистом из комментариев при переносе в аннотацию</span>
                  </label>
                )}

              {targetPlacement === 'audio_caption' && tracklistHtmlLength > 1024 && (
                <div className="p-2.5 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-xs text-red-700 dark:text-red-300 space-y-2 leading-relaxed">
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>
                      Длина треклиста ({tracklistHtmlLength} симв.) превышает лимит подписи в Telegram (1024 символа). Сократите лишний текст или переключите размещение в комментарии.
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={handleAutoCompact}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-medium bg-red-600 hover:bg-red-500 text-white transition-colors"
                    >
                      <Sparkles className="w-3.5 h-3.5" />
                      Сократить автоматически под 1024 симв.
                    </button>
                    <button
                      type="button"
                      onClick={() => setTargetPlacement('messages')}
                      className="px-2.5 py-1 rounded-md text-xs font-medium bg-white dark:bg-[#121721] border border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300 hover:bg-red-50 dark:hover:bg-red-500/20 transition-colors"
                    >
                      Переключить в комментарии
                    </button>
                  </div>
                </div>
              )}

              {compactFeedback && (
                <div className="p-2.5 rounded-lg bg-emerald-50 dark:bg-emerald-500/10 border border-emerald-200 dark:border-emerald-500/25 text-xs text-emerald-700 dark:text-emerald-300 flex items-center gap-1.5">
                  <Check className="w-3.5 h-3.5 shrink-0" />
                  <span>{compactFeedback}</span>
                </div>
              )}
            </div>

            {/* Cover replacement */}
            <div className="p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 space-y-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-slate-700 dark:text-slate-200">
                  Обложка фотопоста в Telegram
                </span>
                {customArtworkUrl.trim() && (
                  <button
                    type="button"
                    onClick={() => setCustomArtworkUrl('')}
                    className="inline-flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 transition-colors"
                  >
                    <RotateCcw className="w-3 h-3" />
                    Оставить текущую
                  </button>
                )}
              </div>
              <div className="flex flex-col sm:flex-row sm:items-center gap-2.5">
                <ArtworkImage
                  src={customArtworkUrl.trim() || record.artworkUrl}
                  alt={record.title}
                  className="w-11 h-11"
                />
                <input
                  type="url"
                  value={customArtworkUrl.startsWith('data:image/') ? '' : customArtworkUrl}
                  onChange={(e) => setCustomArtworkUrl(e.target.value)}
                  placeholder={
                    customArtworkUrl.startsWith('data:image/')
                      ? 'Выбран файл изображения с компьютера'
                      : 'Новая ссылка на картинку (https://...) или оставьте пустым'
                  }
                  className="flex-1 h-8 px-2.5 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
                />
                <input
                  ref={coverFileRef}
                  type="file"
                  accept="image/*"
                  onChange={(e) => void handleCoverFileChange(e)}
                  className="hidden"
                />
                <button
                  type="button"
                  onClick={() => coverFileRef.current?.click()}
                  className="h-8 px-2.5 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 inline-flex items-center justify-center gap-1.5 transition-colors whitespace-nowrap shrink-0"
                >
                  <Upload className="w-3.5 h-3.5" />
                  Файл
                </button>
              </div>
            </div>
          </div>

          {/* Legacy target override */}
          {(showTargetOverride || needsLegacyTarget) ? (
            <div className="p-3 rounded-lg bg-amber-50 dark:bg-amber-500/10 border border-amber-200 dark:border-amber-500/25 space-y-2">
              <div className="text-xs font-medium text-amber-900 dark:text-amber-200">
                {needsLegacyTarget
                  ? 'Для старого поста (до этого обновления) укажите ссылку на сообщение с треклистом'
                  : 'Указать сообщение в Telegram вручную'}
              </div>
              <p className="text-[11px] text-amber-800 dark:text-amber-200/80 leading-relaxed">
                В Telegram нажмите правой кнопкой по комментарию с треклистом (или по аудио/посту) → «Копировать ссылку на сообщение» и вставьте её сюда. Сервис запомнит ID для будущих правок.
              </p>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <input
                  type="text"
                  value={overrideTargetInput}
                  onChange={(e) => setOverrideTargetInput(e.target.value)}
                  placeholder="https://t.me/channel/12?comment=34 или ID"
                  className="sm:col-span-2 h-8 px-2.5 text-xs bg-white dark:bg-[#0B0E14] border border-amber-300 dark:border-white/15 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                />
                <select
                  value={overrideTargetKind}
                  onChange={(e) =>
                    setOverrideTargetKind(
                      e.target.value as 'tracklist_message' | 'audio_caption' | 'photo_caption',
                    )
                  }
                  className="h-8 px-2 text-xs bg-white dark:bg-[#0B0E14] border border-amber-300 dark:border-white/15 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                >
                  <option value="tracklist_message">Комментарий с треклистом</option>
                  <option value="audio_caption">Подпись к аудио</option>
                  <option value="photo_caption">Подпись к обложке</option>
                </select>
              </div>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setShowTargetOverride(true)}
              className="text-[11px] text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors"
            >
              Указать ссылку на сообщение в Telegram вручную
            </button>
          )}

          {error && (
            <div className="p-3 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-xs text-red-700 dark:text-red-300">
              {error}
            </div>
          )}

          <div className="pt-2 border-t border-slate-200 dark:border-white/10 flex items-center justify-end gap-2.5">
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 transition-colors"
            >
              Отмена
            </button>
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors"
            >
              <Send className="w-3.5 h-3.5" />
              {saving ? 'Обновление поста...' : 'Сохранить изменения в Telegram'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
