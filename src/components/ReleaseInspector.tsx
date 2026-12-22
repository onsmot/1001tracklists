import {
  Check,
  Clock,
  ExternalLink,
  ImagePlus,
  Music2,
  Pencil,
  RotateCcw,
  Search,
  Send,
  Upload,
  X,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type {
  AppSettings,
  AudioFormat,
  AudioSearchCandidate,
  PublishedRecord,
  PublishMode,
  TrackItem,
  TracklistDetails,
} from '../../shared/types.ts';
import { searchAudioCandidates } from '../api.ts';
import { readImageFileAsDataUrl } from '../utils/imageFile.ts';
import { hasTracklistTimecodes } from '../utils/tracks.ts';
import { ArtworkImage, resolveArtworkSrc } from './ArtworkImage.tsx';

function sanitizeClientTracks(tracks: TrackItem[]): TrackItem[] {
  const hasAnyPositiveCue = tracks.some(
    (t) => (t.cueSeconds !== null && t.cueSeconds > 0) || Boolean(t.cueFormatted && t.cueFormatted !== '00:00' && t.cueFormatted !== '0:00'),
  );
  return tracks.map((t, index) => {
    const isZero = t.cueSeconds === 0 || t.cueFormatted === '00:00' || t.cueFormatted === '0:00';
    const isPlaceholderZero = isZero && (!hasAnyPositiveCue || index > 0);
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
  const cleaned = tr.position.trim().replace(/\.$/, '');
  if (!cleaned) return `${String(index + 1).padStart(2, '0')}.`;
  if (/^\d+$/.test(cleaned)) return `${cleaned}.`;
  return cleaned;
}

interface ReleaseInspectorProps {
  details: TracklistDetails | null;
  loading: boolean;
  error: string | null;
  requestedUrl?: string;
  published: boolean;
  publishedRecord?: PublishedRecord;
  settings: AppSettings;
  telegramConfigured: boolean;
  onStartJob: (params: {
    format: AudioFormat;
    publishMode: PublishMode;
    sendToTelegram: boolean;
    customAudioUrl?: string;
    customArtworkUrl?: string;
  }) => Promise<void>;
  onImportHtml: (html: string, urlHint?: string) => Promise<void>;
  onOpenEditPublished?: (record: PublishedRecord, details: TracklistDetails) => void;
  onOpenSettings: () => void;
  onClose?: () => void;
}

const PUBLISH_MODE_LABELS: Record<PublishMode, string> = {
  photo_then_audio: 'Обложка → Аудио → Комментарий',
  audio_with_tracklist: 'Аудио + Треклист',
  audio_only: 'Только аудиофайл',
};

export function ReleaseInspector({
  details,
  loading,
  error,
  requestedUrl,
  published,
  publishedRecord,
  settings,
  telegramConfigured,
  onStartJob,
  onImportHtml,
  onOpenEditPublished,
  onOpenSettings,
  onClose,
}: ReleaseInspectorProps) {
  const [format, setFormat] = useState<AudioFormat>(settings.audioFormat);
  const [publishMode, setPublishMode] = useState<PublishMode>(settings.publishMode);
  const [customAudioUrl, setCustomAudioUrl] = useState('');
  const [showCustomUrl, setShowCustomUrl] = useState(false);
  const [customArtworkUrl, setCustomArtworkUrl] = useState('');
  const [showArtworkEditor, setShowArtworkEditor] = useState(false);
  const [artworkError, setArtworkError] = useState<string | null>(null);
  const coverFileRef = useRef<HTMLInputElement | null>(null);
  const [showHtmlImport, setShowHtmlImport] = useState(false);
  const [htmlInput, setHtmlInput] = useState('');
  const [htmlImporting, setHtmlImporting] = useState(false);
  const [htmlError, setHtmlError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<'telegram' | 'download' | null>(null);
  const [previewTab, setPreviewTab] = useState<'tracklist' | 'telegram'>('tracklist');
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searchResults, setSearchResults] = useState<AudioSearchCandidate[]>([]);

  useEffect(() => {
    setCustomAudioUrl('');
    setShowCustomUrl(false);
    setCustomArtworkUrl('');
    setShowArtworkEditor(false);
    setArtworkError(null);
    setShowHtmlImport(false);
    setHtmlInput('');
    setHtmlError(null);
    setSearchResults([]);
    setSearchError(null);
  }, [details?.id]);

  const handleSearchExternalAudio = async () => {
    if (!details) return;
    setSearchLoading(true);
    setSearchError(null);
    try {
      const res = await searchAudioCandidates({
        title: details.setTitle || details.title,
        performer: details.performer,
        date: details.date,
        duration: details.duration,
      });
      setSearchResults(res.candidates);
      if (res.candidates.length === 0) {
        setSearchError('Совпадения на внешних площадках не найдены.');
      }
    } catch (err) {
      setSearchError(err instanceof Error ? err.message : 'Ошибка поиска аудио');
    } finally {
      setSearchLoading(false);
    }
  };

  const handleCoverFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setArtworkError(null);
    try {
      const dataUrl = await readImageFileAsDataUrl(file);
      setCustomArtworkUrl(dataUrl);
      setShowArtworkEditor(true);
    } catch (err) {
      setArtworkError(err instanceof Error ? err.message : 'Не удалось загрузить изображение');
    }
  };

  const submitHtmlImport = async (urlHint?: string) => {
    if (!htmlInput.trim()) return;
    setHtmlImporting(true);
    setHtmlError(null);
    try {
      await onImportHtml(htmlInput, urlHint);
      setHtmlInput('');
      setShowHtmlImport(false);
    } catch (err) {
      setHtmlError(err instanceof Error ? err.message : 'Ошибка разбора HTML');
    } finally {
      setHtmlImporting(false);
    }
  };

  if (loading) {
    return (
      <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-5 relative max-h-[90vh] overflow-y-auto overscroll-contain">
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            className="absolute top-4 right-4 p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors"
            title="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        )}
        <div className="flex items-start gap-4 animate-pulse pr-8">
          <div className="w-20 h-20 rounded-lg bg-slate-200 dark:bg-white/5 shrink-0" />
          <div className="flex-1 space-y-2.5">
            <div className="h-5 bg-slate-200 dark:bg-white/5 rounded w-3/4" />
            <div className="h-3.5 bg-slate-200 dark:bg-white/5 rounded w-1/2" />
            <div className="h-3.5 bg-slate-200 dark:bg-white/5 rounded w-1/3" />
          </div>
        </div>
        <div className="space-y-2 pt-4 border-t border-slate-200 dark:border-white/10 animate-pulse">
          {Array.from({ length: 7 }).map((_, i) => (
            <div key={i} className="h-4 bg-slate-200 dark:bg-white/5 rounded w-full" />
          ))}
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="bg-white dark:bg-[#121721] border border-red-300 dark:border-red-500/30 rounded-xl p-6 space-y-4 max-h-[90vh] overflow-y-auto overscroll-contain">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-sm font-semibold text-red-600 dark:text-red-400">Ошибка загрузки треклиста</h3>
            <p className="mt-1.5 text-sm text-slate-700 dark:text-slate-300">{error}</p>
          </div>
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors shrink-0"
              title="Закрыть"
            >
              <X className="w-4 h-4" />
            </button>
          )}
        </div>

        <div className="pt-3 border-t border-slate-200 dark:border-white/10 space-y-2.5">
          <div className="text-xs text-slate-700 dark:text-slate-300 font-medium">
            Быстрый обход через ваш браузер:
          </div>
          <p className="text-xs text-slate-600 dark:text-slate-400 leading-relaxed">
            Откройте страницу релиза в новой вкладке, нажмите <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+U</span> (исходный код) → <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+A</span> → <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+C</span> и вставьте код ниже:
          </p>
          <textarea
            rows={4}
            value={htmlInput}
            onChange={(e) => setHtmlInput(e.target.value)}
            placeholder="Вставьте сюда исходный HTML страницы с 1001tracklists.com..."
            className="w-full p-2.5 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 font-mono focus:outline-none focus:border-sky-500"
          />
          {htmlError && <p className="text-xs text-red-600 dark:text-red-400">{htmlError}</p>}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={!htmlInput.trim() || htmlImporting}
              onClick={() => void submitHtmlImport(requestedUrl)}
              className="px-3.5 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors"
            >
              {htmlImporting ? 'Разбор HTML...' : 'Загрузить треклист из HTML'}
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (!details) {
    return (
      <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-8 text-center space-y-4 relative max-h-[90vh] overflow-y-auto overscroll-contain">
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            className="absolute top-4 right-4 p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors"
            title="Закрыть"
          >
            <X className="w-4 h-4" />
          </button>
        )}
        <div>
          <Music2 className="w-8 h-8 text-slate-400 dark:text-slate-500 mx-auto mb-3" />
          <h3 className="text-base font-semibold text-slate-900 dark:text-slate-200">Выберите сет из ленты</h3>
          <p className="mt-1.5 text-sm text-slate-500 dark:text-slate-400 max-w-sm mx-auto">
            Нажмите на любой релиз слева или вставьте ссылку 1001tracklists.com, чтобы увидеть таймкоды, источники аудио и предпросмотр поста в Telegram.
          </p>
        </div>
        {!showHtmlImport ? (
          <button
            type="button"
            onClick={() => setShowHtmlImport(true)}
            className="text-xs text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors"
          >
            Или импортировать страницу по HTML-коду из браузера
          </button>
        ) : (
          <div className="text-left pt-3 border-t border-slate-200 dark:border-white/10 space-y-2.5">
            <p className="text-xs text-slate-600 dark:text-slate-400">
              На странице релиза в браузере нажмите <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+U → Ctrl+A → Ctrl+C</span> и вставьте сюда:
            </p>
            <textarea
              rows={4}
              value={htmlInput}
              onChange={(e) => setHtmlInput(e.target.value)}
              placeholder="<!DOCTYPE html>..."
              className="w-full p-2.5 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 font-mono focus:outline-none focus:border-sky-500"
            />
            {htmlError && <p className="text-xs text-red-600 dark:text-red-400">{htmlError}</p>}
            <button
              type="button"
              disabled={!htmlInput.trim() || htmlImporting}
              onClick={() => void submitHtmlImport(requestedUrl)}
              className="px-3.5 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors"
            >
              {htmlImporting ? 'Разбор HTML...' : 'Загрузить из HTML'}
            </button>
          </div>
        )}
      </div>
    );
  }

  const displayTracks = sanitizeClientTracks(details.tracks);
  const hasTimecodes = hasTracklistTimecodes(displayTracks);
  const downloadableSources = details.mediaSources.filter((s) => s.downloadable);
  const hasAnySource = details.mediaSources.length > 0;
  const trimmedCustomUrl = customAudioUrl.trim();
  const trimmedCustomArtwork = customArtworkUrl.trim();
  const effectiveArtworkUrl = trimmedCustomArtwork || details.artworkUrl;
  const isCustomArtworkDataUrl = trimmedCustomArtwork.startsWith('data:image/');
  const canStart = Boolean(details.url) || hasAnySource || trimmedCustomUrl.length > 0;

  const handleAction = async (sendToTelegram: boolean) => {
    setSubmitting(sendToTelegram ? 'telegram' : 'download');
    try {
      await onStartJob({
        format,
        publishMode,
        sendToTelegram,
        customAudioUrl: trimmedCustomUrl || undefined,
        customArtworkUrl: trimmedCustomArtwork || undefined,
      });
    } finally {
      setSubmitting(null);
    }
  };

  const genreTags = settings.includeGenresHashtags && details.genres
    ? details.genres
        .split(/[,/]/)
        .map((g) => g.trim().replace(/[^a-zA-Z0-9а-яА-ЯёЁ]/g, ''))
        .filter(Boolean)
        .slice(0, 4)
        .map((g) => `#${g}`)
        .join(' ')
    : '';

  return (
    <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden flex flex-col max-h-[90vh]">
      {/* Fixed modal title bar */}
      <div className="shrink-0 px-5 py-3.5 border-b border-slate-200 dark:border-white/10 flex items-center justify-between gap-3">
        <h2 className="text-sm sm:text-base font-semibold text-slate-900 dark:text-slate-100 leading-snug truncate">
          {details.title}
        </h2>
        <div className="flex items-center gap-1 shrink-0">
          <a
            href={details.url}
            target="_blank"
            rel="noopener noreferrer"
            className="text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-white/5"
            title="Открыть на 1001tracklists.com"
          >
            <ExternalLink className="w-4 h-4" />
          </a>
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              className="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-white/5"
              title="Закрыть"
            >
              <X className="w-4 h-4" />
            </button>
          )}
        </div>
      </div>

      {/* Single unified scrollable modal body */}
      <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain">
        {/* Header block */}
        <div className="p-5 border-b border-slate-200 dark:border-white/10">
          <div className="flex items-start gap-4">
            <div className="shrink-0 flex flex-col items-center gap-1.5">
              <ArtworkImage src={effectiveArtworkUrl} alt={details.title} className="w-20 h-20" />
              <button
                type="button"
                onClick={() => setShowArtworkEditor((v) => !v)}
                className="inline-flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors whitespace-nowrap"
              >
                <ImagePlus className="w-3 h-3" />
                {trimmedCustomArtwork ? 'Обложка изменена' : 'Сменить обложку'}
              </button>
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
                {details.date && <span className="font-mono tabular-nums">{details.date}</span>}
                {details.date && details.duration && <span aria-hidden="true">·</span>}
                {details.duration && <span className="font-mono tabular-nums">{details.duration}</span>}
                {details.genres && (
                  <>
                    <span aria-hidden="true">·</span>
                    <span>{details.genres}</span>
                  </>
                )}
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                <span className="text-slate-500 dark:text-slate-400">
                  Треков: <span className="font-mono tabular-nums text-slate-900 dark:text-slate-200">{details.tracks.length}</span>
                </span>
                <span aria-hidden="true" className="text-slate-300 dark:text-slate-600">·</span>
                <span className={downloadableSources.length > 0 ? 'text-emerald-600 dark:text-emerald-400' : 'text-slate-500 dark:text-slate-400'}>
                  {downloadableSources.length > 0
                    ? `Аудио: ${downloadableSources.map((s) => s.label).join(', ')}`
                    : hasAnySource
                      ? `Только ${details.mediaSources.map((s) => s.label).join(', ')}`
                      : details.tracks.length === 0
                        ? 'Источники и треклист определятся на VPS'
                        : 'Прямых аудиоссылок на странице нет (доступен автопоиск)'}
                </span>
                {published && (
                  <>
                    <span aria-hidden="true" className="text-slate-300 dark:text-slate-600">·</span>
                    <span className="inline-flex items-center gap-1 text-sky-600 dark:text-sky-400">
                      <Check className="w-3.5 h-3.5" /> Опубликован ранее
                    </span>
                  </>
                )}
              </div>
            </div>
          </div>

        {/* Format and publish mode controls */}
        <div className="mt-4 pt-4 border-t border-slate-200 dark:border-white/10 grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label className="block text-xs text-slate-500 dark:text-slate-400 mb-1.5">Формат аудио</label>
            <div className="flex items-center gap-1 p-1 bg-slate-100 dark:bg-[#0B0E14] rounded-lg border border-slate-200 dark:border-white/10">
              {(['mp3', 'm4a'] as AudioFormat[]).map((fmt) => (
                <button
                  key={fmt}
                  type="button"
                  onClick={() => setFormat(fmt)}
                  className={`flex-1 py-1.5 px-2.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap ${
                    format === fmt
                      ? 'bg-sky-500 text-white'
                      : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  {fmt.toUpperCase()}
                </button>
              ))}
            </div>
          </div>

          <div>
            <label className="block text-xs text-slate-500 dark:text-slate-400 mb-1.5">Вид поста в Telegram</label>
            <select
              value={publishMode}
              onChange={(e) => setPublishMode(e.target.value as PublishMode)}
              className="w-full h-[36px] px-2.5 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-200 focus:outline-none focus:border-sky-500"
            >
              {(Object.keys(PUBLISH_MODE_LABELS) as PublishMode[]).map((mode) => (
                <option key={mode} value={mode}>
                  {PUBLISH_MODE_LABELS[mode]}
                </option>
              ))}
            </select>
          </div>
        </div>

        {details.partialReason && (
          <div className="mt-3 p-3.5 rounded-lg bg-sky-50/70 dark:bg-sky-500/10 border border-sky-200 dark:border-sky-500/25 text-xs text-slate-700 dark:text-slate-200 space-y-2.5 leading-relaxed">
            <div>{details.partialReason}</div>
            <div className="flex flex-wrap items-center gap-3">
              <a
                href={details.url}
                target="_blank"
                rel="noopener noreferrer"
                className="text-sky-600 dark:text-sky-400 hover:underline font-medium"
              >
                Открыть страницу на 1001Tracklists →
              </a>
              <button
                type="button"
                onClick={() => setShowHtmlImport((v) => !v)}
                className="text-sky-700 dark:text-sky-300 underline decoration-sky-500/50 hover:text-sky-900 dark:hover:text-white"
              >
                {showHtmlImport ? 'Скрыть импорт HTML' : 'Предпросмотр через HTML из браузера'}
              </button>
            </div>
            {showHtmlImport && (
              <div className="pt-2 border-t border-sky-200 dark:border-sky-500/20 space-y-2">
                <p className="text-[11px] text-slate-600 dark:text-slate-300">
                  Откройте ссылку выше, нажмите <span className="font-mono">Ctrl+U → Ctrl+A → Ctrl+C</span> (исходный код страницы) и вставьте сюда — подтянутся все треки, таймкоды и ссылки на аудио:
                </p>
                <textarea
                  rows={4}
                  value={htmlInput}
                  onChange={(e) => setHtmlInput(e.target.value)}
                  placeholder="Вставьте сюда исходный HTML страницы..."
                  className="w-full p-2.5 text-xs bg-white dark:bg-[#0B0E14] border border-sky-200 dark:border-white/15 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 font-mono focus:outline-none focus:border-sky-500"
                />
                {htmlError && <p className="text-xs text-red-600 dark:text-red-400">{htmlError}</p>}
                <button
                  type="button"
                  disabled={!htmlInput.trim() || htmlImporting}
                  onClick={() => void submitHtmlImport(details.url)}
                  className="px-3.5 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors"
                >
                  {htmlImporting ? 'Разбор HTML...' : 'Загрузить треклист и ссылки из HTML'}
                </button>
              </div>
            )}
          </div>
        )}

        {/* Custom Artwork editor */}
        {showArtworkEditor && (
          <div className="mt-3 p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <label className="text-xs font-medium text-slate-700 dark:text-slate-200">
                Своя обложка (для поста и MP3/M4A тега)
              </label>
              {trimmedCustomArtwork && (
                <button
                  type="button"
                  onClick={() => {
                    setCustomArtworkUrl('');
                    setArtworkError(null);
                  }}
                  className="inline-flex items-center gap-1 text-[11px] text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 transition-colors"
                >
                  <RotateCcw className="w-3 h-3" />
                  Вернуть исходную
                </button>
              )}
            </div>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                type="url"
                value={isCustomArtworkDataUrl ? '' : customArtworkUrl}
                onChange={(e) => {
                  setArtworkError(null);
                  setCustomArtworkUrl(e.target.value);
                }}
                placeholder={
                  isCustomArtworkDataUrl
                    ? 'Загружен файл с компьютера (введите URL чтобы заменить)'
                    : 'https://.../cover.jpg'
                }
                className="flex-1 h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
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
                className="h-9 px-3 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 inline-flex items-center justify-center gap-1.5 transition-colors whitespace-nowrap shrink-0"
              >
                <Upload className="w-3.5 h-3.5" />
                Загрузить файл
              </button>
            </div>
            {artworkError && <p className="text-xs text-red-600 dark:text-red-400">{artworkError}</p>}
          </div>
        )}

        {/* Custom Audio URL fallback / override + Expanded external search */}
        {(!hasAnySource || showCustomUrl) ? (
          <div className="mt-3 space-y-2">
            <label className="block text-xs text-slate-500 dark:text-slate-400">
              {hasAnySource
                ? 'Своя ссылка на аудио (заменит источник с сайта)'
                : 'На 1001Tracklists нет ссылки — запустите поиск по площадкам или вставьте URL вручную'}
            </label>
            <input
              type="url"
              value={customAudioUrl}
              onChange={(e) => setCustomAudioUrl(e.target.value)}
              placeholder="https://soundcloud.com/... или https://hearthis.at/..."
              className="w-full h-9 px-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
            />
          </div>
        ) : (
          <div className="mt-2.5 flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={() => setShowCustomUrl(true)}
              className="text-[11px] text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors"
            >
              Указать свою ссылку на аудио вручную
            </button>
          </div>
        )}

        <div className="mt-2.5 space-y-2">
          <button
            type="button"
            disabled={searchLoading}
            onClick={() => void handleSearchExternalAudio()}
            className="inline-flex items-center gap-1.5 text-[11px] font-medium text-sky-600 dark:text-sky-400 hover:underline disabled:opacity-50"
          >
            <Search className="w-3.5 h-3.5" />
            {searchLoading
              ? 'Поиск на HearThis, SoundCloud, Mixcloud, Apple, YouTube...'
              : 'Найти аудио на других сервисах'}
          </button>
          {searchError && (
            <p className="text-[11px] text-amber-600 dark:text-amber-400">{searchError}</p>
          )}
          {searchResults.length > 0 && (
            <div className="border border-slate-200 dark:border-white/10 rounded-lg divide-y divide-slate-100 dark:divide-white/5 bg-slate-50/70 dark:bg-[#0B0E14]">
              {searchResults.slice(0, 6).map((cand) => (
                <button
                  key={cand.url}
                  type="button"
                  onClick={() => {
                    setCustomAudioUrl(cand.url);
                    setShowCustomUrl(true);
                  }}
                  className={`w-full px-3 py-2 text-left flex items-center justify-between gap-2 text-[11px] hover:bg-sky-50 dark:hover:bg-sky-500/10 transition-colors ${
                    customAudioUrl === cand.url ? 'bg-sky-50 dark:bg-sky-500/15' : ''
                  }`}
                >
                  <div className="min-w-0">
                    <div className="font-medium text-slate-800 dark:text-slate-200 truncate">
                      {cand.title || cand.url}
                    </div>
                    <div className="text-slate-500 dark:text-slate-400 truncate">
                      {cand.label}{cand.uploader ? ` · ${cand.uploader}` : ''}
                    </div>
                  </div>
                  <span className="font-mono tabular-nums text-sky-600 dark:text-sky-400 shrink-0">
                    {Math.round(cand.score)} pts
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>

        {/* Primary actions */}
        <div className="mt-4 flex flex-col sm:flex-row gap-2.5">
          <button
            type="button"
            disabled={!canStart || submitting !== null}
            onClick={() => handleAction(true)}
            className="flex-1 inline-flex items-center justify-center gap-2 py-2.5 px-4 rounded-lg text-sm font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 disabled:cursor-not-allowed text-white transition-colors whitespace-nowrap"
          >
            <Send className="w-4 h-4 shrink-0" />
            {submitting === 'telegram' ? 'Постановка в очередь...' : 'Опубликовать в Telegram'}
          </button>

          {!telegramConfigured && (
            <button
              type="button"
              onClick={onOpenSettings}
              className="inline-flex items-center justify-center gap-2 py-2.5 px-4 rounded-lg text-sm font-medium bg-amber-50 dark:bg-amber-500/15 hover:bg-amber-100 dark:hover:bg-amber-500/25 border border-amber-300 dark:border-amber-500/30 text-amber-800 dark:text-amber-300 transition-colors whitespace-nowrap"
            >
              Настройки Telegram
            </button>
          )}
        </div>

        {publishedRecord && onOpenEditPublished && telegramConfigured && (
          <button
            type="button"
            onClick={() => onOpenEditPublished(publishedRecord, details)}
            className="mt-2.5 w-full inline-flex items-center justify-center gap-2 py-2 px-4 rounded-lg text-xs font-medium bg-sky-50 dark:bg-sky-500/10 hover:bg-sky-100 dark:hover:bg-sky-500/20 border border-sky-200 dark:border-sky-500/25 text-sky-700 dark:text-sky-300 transition-colors"
          >
            <Pencil className="w-3.5 h-3.5 shrink-0" />
            Обновить уже опубликованный пост в Telegram (таймкоды / текст)
          </button>
        )}
      </div>

      {/* Sub-navigation: Tracklist vs Telegram preview */}
      <div className="px-5 pt-3 border-b border-slate-200 dark:border-white/10 flex items-center gap-6 text-xs font-medium">
        <button
          type="button"
          onClick={() => setPreviewTab('tracklist')}
          className={`pb-2.5 border-b-2 transition-colors whitespace-nowrap ${
            previewTab === 'tracklist'
              ? 'border-sky-500 text-slate-900 dark:text-slate-100'
              : 'border-transparent text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          Треклист и таймкоды ({displayTracks.length})
        </button>
        <button
          type="button"
          onClick={() => setPreviewTab('telegram')}
          className={`pb-2.5 border-b-2 transition-colors whitespace-nowrap ${
            previewTab === 'telegram'
              ? 'border-sky-500 text-slate-900 dark:text-slate-100'
              : 'border-transparent text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
          }`}
        >
          Предпросмотр поста в Telegram
        </button>
      </div>

      {/* Tab Body (part of the single modal scroll container) */}
      <div>
        {previewTab === 'tracklist' ? (
          displayTracks.length === 0 ? (
            <div className="p-6 text-sm text-slate-500 dark:text-slate-400 text-center">
              В этом релизе пока нет опубликованных треков.
            </div>
          ) : (
            <div className="divide-y divide-slate-100 dark:divide-white/5">
              {displayTracks.map((tr, idx) => (
                <div
                  key={`${tr.position}-${idx}`}
                  className="px-5 py-2.5 flex items-baseline gap-3 text-xs hover:bg-slate-50 dark:hover:bg-white/[0.02]"
                >
                  <span className="font-mono tabular-nums text-sky-600 dark:text-sky-400 w-14 shrink-0 flex items-center gap-1">
                    {tr.cueFormatted ? (
                      tr.cueFormatted
                    ) : (
                      <span className="text-slate-400 dark:text-slate-500">
                        {formatTrackPrefixClient(tr, idx)}
                      </span>
                    )}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="text-slate-800 dark:text-slate-200 leading-snug">{tr.title}</div>
                    {tr.label && (
                      <div className="text-[11px] text-slate-500 mt-0.5">{tr.label}</div>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )
        ) : (
          <div className="p-5 bg-slate-100 dark:bg-[#0B0E14] space-y-3">
            {/* 1. Cover Photo Message (in photo_then_audio mode) */}
            {publishMode === 'photo_then_audio' && (
              <div className="max-w-md mx-auto bg-white dark:bg-[#17212B] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden text-[13px] text-slate-900 dark:text-slate-100 shadow-xs dark:shadow-none">
                {effectiveArtworkUrl && (
                  <img
                    src={resolveArtworkSrc(effectiveArtworkUrl)}
                    alt={details.title}
                    referrerPolicy="no-referrer"
                    onError={(e) => {
                      const img = e.currentTarget;
                      if (img.dataset.fallbackTried !== '1' && img.src !== effectiveArtworkUrl) {
                        img.dataset.fallbackTried = '1';
                        img.src = effectiveArtworkUrl;
                      } else {
                        img.style.display = 'none';
                      }
                    }}
                    className="w-full h-44 object-cover"
                  />
                )}
                {(genreTags || details.date || settings.includeSourceLink || settings.customFooter.trim()) && (
                  <div className="p-3.5 space-y-1">
                    {genreTags && <div className="text-xs text-sky-600 dark:text-sky-400">{genreTags}</div>}
                    {(details.date || settings.includeSourceLink || settings.customFooter.trim()) && (
                      <div className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                        {details.date && <span>{details.date}</span>}
                        {details.date && (settings.includeSourceLink || settings.customFooter.trim()) && ' · '}
                        {settings.includeSourceLink && (
                          <span className="text-sky-600 dark:text-sky-400">1001Tracklists</span>
                        )}
                        {settings.includeSourceLink && settings.customFooter.trim() && ' · '}
                        {settings.customFooter.trim() && <span>{settings.customFooter.trim()}</span>}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* 2. Audio Message + Comments Tracklist */}
            <div className="max-w-md mx-auto bg-white dark:bg-[#17212B] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden text-[13px] text-slate-900 dark:text-slate-100 shadow-xs dark:shadow-none">
              <div className="p-3.5 space-y-2.5">
                <div className="flex items-center gap-3 p-2.5 rounded-lg bg-slate-100 dark:bg-[#232E3C]">
                  <ArtworkImage src={effectiveArtworkUrl} alt={details.title} className="w-10 h-10" />
                  <div className="min-w-0 flex-1">
                    <div className="font-medium text-xs truncate">{details.setTitle}</div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                      {details.performer} · {format.toUpperCase()}
                    </div>
                  </div>
                  <Clock className="w-4 h-4 text-sky-600 dark:text-sky-400 shrink-0" />
                </div>

                {publishMode !== 'photo_then_audio' &&
                  (genreTags || details.date || settings.includeSourceLink || settings.customFooter.trim()) && (
                    <div className="space-y-1">
                      {genreTags && <div className="text-xs text-sky-600 dark:text-sky-400">{genreTags}</div>}
                      {(details.date || settings.includeSourceLink || settings.customFooter.trim()) && (
                        <div className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                          {details.date && <span>{details.date}</span>}
                          {details.date && (settings.includeSourceLink || settings.customFooter.trim()) && ' · '}
                          {settings.includeSourceLink && (
                            <span className="text-sky-600 dark:text-sky-400">1001Tracklists</span>
                          )}
                          {settings.includeSourceLink && settings.customFooter.trim() && ' · '}
                          {settings.customFooter.trim() && <span>{settings.customFooter.trim()}</span>}
                        </div>
                      )}
                    </div>
                  )}

                {publishMode === 'photo_then_audio' && displayTracks.length > 0 && (
                  <div className="pt-2 border-t border-slate-200 dark:border-white/10 space-y-1.5">
                    <div className="flex items-center justify-between text-[11px]">
                      <span className="text-sky-600 dark:text-sky-400 font-medium">
                        {hasTimecodes
                          ? 'Комментарий к аудио · кликабельные таймкоды:'
                          : 'В комментариях к аудио (без таймкодов треклист отправляется в комментарии):'}
                      </span>
                      {!hasTimecodes && (
                        <span className="text-[10px] text-amber-600 dark:text-amber-400 font-sans">
                          без таймкодов
                        </span>
                      )}
                    </div>
                    <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-[#1E2A38] border border-slate-200/80 dark:border-transparent space-y-1 text-xs leading-relaxed">
                      <div className="font-semibold text-slate-800 dark:text-slate-200">Треклист:</div>
                      {displayTracks.slice(0, 12).map((t, i) => (
                        <div key={i} className="text-slate-700 dark:text-slate-300">
                          {t.cueFormatted ? (
                            <span className="font-mono text-sky-600 dark:text-sky-400 underline decoration-sky-500/40 dark:decoration-sky-400/40 mr-1.5">
                              {t.cueFormatted}
                            </span>
                          ) : (
                            <span className="font-mono text-slate-500 dark:text-slate-400 mr-1.5">
                              {formatTrackPrefixClient(t, i)}
                            </span>
                          )}
                          {t.title}
                        </div>
                      ))}
                      {displayTracks.length > 12 && (
                        <div className="text-slate-500 dark:text-slate-400 italic">
                          ...и ещё {displayTracks.length - 12} треков
                        </div>
                      )}
                    </div>
                  </div>
                )}

                {publishMode === 'audio_with_tracklist' && displayTracks.length > 0 && (
                  <div className="pt-1 space-y-1 text-xs leading-relaxed">
                    <div className="font-semibold text-slate-800 dark:text-slate-200">Треклист:</div>
                    {displayTracks.slice(0, 12).map((t, i) => (
                      <div key={i} className="text-slate-700 dark:text-slate-300">
                        {t.cueFormatted ? (
                          <span className="font-mono text-sky-600 dark:text-sky-400 underline decoration-sky-500/40 dark:decoration-sky-400/40 mr-1.5">
                            {t.cueFormatted}
                          </span>
                        ) : (
                          <span className="font-mono text-slate-500 dark:text-slate-400 mr-1.5">
                            {formatTrackPrefixClient(t, i)}
                          </span>
                        )}
                        {t.title}
                      </div>
                    ))}
                    {displayTracks.length > 12 && (
                      <div className="text-slate-500 dark:text-slate-400 italic">
                        ...и ещё {displayTracks.length - 12} треков
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
      </div>
      </div>
    </div>
  );
}
