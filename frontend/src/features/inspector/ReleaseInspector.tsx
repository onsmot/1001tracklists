import {
  Check,
  ExternalLink,
  ImagePlus,
  Music2,
  Pencil,
  RotateCcw,
  Send,
  Upload,
  X,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type {
  AppSettings,
  AudioFormat,
  PublishedRecord,
  PublishMode,
  TracklistDetails,
} from '../../../../contracts/types.ts';
import { parseAntiBotError } from '../../shared/utils/antiBot.ts';
import { readImageFileAsDataUrl } from '../../shared/utils/imageFile.ts';
import { ArtworkImage } from '../../shared/components/ArtworkImage.tsx';
import { HtmlImportForm } from './HtmlImportForm.tsx';
import { AudioSourceControls } from './AudioSourceControls.tsx';
import {
  formatTrackPrefixClient,
  sanitizeClientTracks,
  TelegramPreviewPane,
} from './TelegramPreviewPane.tsx';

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
  const [submitting, setSubmitting] = useState<'telegram' | 'download' | null>(null);
  const [previewTab, setPreviewTab] = useState<'tracklist' | 'telegram'>('tracklist');

  useEffect(() => {
    setCustomAudioUrl('');
    setShowCustomUrl(false);
    setCustomArtworkUrl('');
    setShowArtworkEditor(false);
    setArtworkError(null);
    setShowHtmlImport(false);
  }, [details?.id]);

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

  const handleHtmlImport = async (html: string, urlHint?: string) => {
    await onImportHtml(html, urlHint);
    setShowHtmlImport(false);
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
    const antiBot = parseAntiBotError(error);
    return (
      <div className="bg-white dark:bg-[#121721] border border-red-300 dark:border-red-500/30 rounded-xl p-6 space-y-4 max-h-[90vh] overflow-y-auto overscroll-contain">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h3 className="text-sm font-semibold text-red-600 dark:text-red-400">
              {antiBot ? `Ошибка загрузки треклиста · ${antiBot.title}` : 'Ошибка загрузки треклиста'}
            </h3>
            {antiBot ? (
              <div className="mt-1.5 space-y-1.5">
                <p className="text-sm text-slate-700 dark:text-slate-300">
                  {antiBot.hint}
                  {antiBot.cooldownMinutes ? ` (пауза ~${antiBot.cooldownMinutes} мин)` : ''}
                </p>
                {antiBot.detail && (
                  <p className="text-xs font-mono text-slate-500 dark:text-slate-400 break-words">
                    {antiBot.detail}
                  </p>
                )}
              </div>
            ) : (
              <p className="mt-1.5 text-sm text-slate-700 dark:text-slate-300">{error}</p>
            )}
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
            Импорт HTML из вашего браузера:
          </div>
          <p className="text-xs text-slate-600 dark:text-slate-400 leading-relaxed">
            Откройте страницу релиза в новой вкладке, нажмите <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+U</span> (исходный код) → <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+A</span> → <span className="font-mono text-slate-900 dark:text-slate-200">Ctrl+C</span> и вставьте код ниже:
          </p>
          <HtmlImportForm
            rows={4}
            onImport={(html) => handleHtmlImport(html, requestedUrl)}
            submitLabel="Загрузить треклист из HTML"
          />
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
            <HtmlImportForm
              rows={4}
              placeholder="<!DOCTYPE html>..."
              onImport={(html) => handleHtmlImport(html, requestedUrl)}
              submitLabel="Загрузить из HTML"
            />
          </div>
        )}
      </div>
    );
  }

  const displayTracks = sanitizeClientTracks(details.tracks);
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

  return (
    <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden flex flex-col max-h-[90vh]">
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

      <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain">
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
                  <HtmlImportForm
                    rows={4}
                    placeholder="Вставьте сюда исходный HTML страницы..."
                    onImport={(html) => handleHtmlImport(html, details.url)}
                    submitLabel="Загрузить треклист и ссылки из HTML"
                  />
                </div>
              )}
            </div>
          )}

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

          <AudioSourceControls
            key={details.id}
            details={details}
            hasAnySource={hasAnySource}
            customAudioUrl={customAudioUrl}
            showCustomUrl={showCustomUrl}
            onCustomAudioUrlChange={setCustomAudioUrl}
            onShowCustomUrl={() => setShowCustomUrl(true)}
          />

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
            <TelegramPreviewPane
              details={details}
              displayTracks={displayTracks}
              effectiveArtworkUrl={effectiveArtworkUrl}
              format={format}
              publishMode={publishMode}
              settings={settings}
            />
          )}
        </div>
      </div>
    </div>
  );
}
