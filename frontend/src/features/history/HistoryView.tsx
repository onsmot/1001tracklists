import { ArrowUpRight, ExternalLink, MessageSquare, Pencil, Search, Trash2, X } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import type { PublishedRecord } from '../../../../contracts/types.ts';
import { usePageSize } from '../../shared/hooks/usePageSize.ts';
import { hasTracklistTimecodes } from '../../shared/utils/tracks.ts';
import { useLockBodyScroll } from '../../shared/utils/useLockBodyScroll.ts';
import { ArtworkImage } from '../../shared/components/ArtworkImage.tsx';
import { PaginationBar } from '../../shared/components/PaginationBar.tsx';

type HistoryStateFilter =
  | 'all'
  | 'with_audio'
  | 'awaiting_audio'
  | 'audio_caption'
  | 'messages'
  | 'no_timecodes';

type HistorySourceFilter =
  | 'all'
  | 'mp3'
  | 'm4a'
  | 'soundcloud'
  | 'youtube'
  | 'hearthis'
  | 'bbc'
  | 'apple';

const PAGE_SIZE_KEY = 'setcast-history-page-size';

interface HistoryViewProps {
  history: PublishedRecord[];
  onEditPost: (record: PublishedRecord, initialPlacement?: 'audio_caption' | 'messages') => void;
  onExtractToCaption?: (record: PublishedRecord) => Promise<void>;
  onMoveToComments?: (record: PublishedRecord) => Promise<void>;
  onDelete: (tracklistId: string, deleteFromTelegram?: boolean) => Promise<void>;
  onClearAll: () => Promise<void>;
  onGoToReleases: () => void;
}

function formatDateRu(iso: string): string {
  try {
    return new Date(iso).toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return iso;
  }
}

export function HistoryView({
  history,
  onEditPost,
  onExtractToCaption,
  onMoveToComments,
  onDelete,
  onClearAll,
  onGoToReleases,
}: HistoryViewProps) {
  const [query, setQuery] = useState('');
  const [stateFilter, setStateFilter] = useState<HistoryStateFilter>('all');
  const [sourceFilter, setSourceFilter] = useState<HistorySourceFilter>('all');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = usePageSize(PAGE_SIZE_KEY);

  const [deleteTarget, setDeleteTarget] = useState<PublishedRecord | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [confirmClearAll, setConfirmClearAll] = useState(false);
  const [clearingAll, setClearingAll] = useState(false);
  const [extractingId, setExtractingId] = useState<string | null>(null);
  const [movingToCommentsId, setMovingToCommentsId] = useState<string | null>(null);

  useLockBodyScroll(Boolean(deleteTarget));

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return history.filter((item) => {
      const hasAudio = item.fileSizeBytes > 0 || Boolean(item.telegramAudioMessageId);
      const hasTimecodes = hasTracklistTimecodes(item.tracks);
      const placement = item.telegramTracklistTarget?.placement;

      if (stateFilter === 'with_audio' && !hasAudio) return false;
      if (stateFilter === 'awaiting_audio' && hasAudio) return false;
      if (stateFilter === 'audio_caption' && placement !== 'audio_caption') return false;
      if (stateFilter === 'messages' && placement !== 'messages') return false;
      if (stateFilter === 'no_timecodes' && hasTimecodes) return false;

      if (sourceFilter === 'mp3' && item.format !== 'mp3') return false;
      if (sourceFilter === 'm4a' && item.format !== 'm4a') return false;
      if (
        (sourceFilter === 'soundcloud' ||
          sourceFilter === 'youtube' ||
          sourceFilter === 'hearthis' ||
          sourceFilter === 'bbc' ||
          sourceFilter === 'apple') &&
        item.sourcePlatform !== sourceFilter
      ) {
        return false;
      }

      if (q) {
        const hay = `${item.title} ${item.performer} ${item.genres} ${item.sourcePlatform}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [history, query, stateFilter, sourceFilter]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const safePage = Math.min(page, totalPages);

  useEffect(() => {
    if (page !== safePage) {
      setPage(safePage);
    }
  }, [page, safePage]);

  const paginatedHistory = useMemo(() => {
    const start = (safePage - 1) * pageSize;
    return filtered.slice(start, start + pageSize);
  }, [filtered, safePage, pageSize]);

  const handlePageSizeChange = (nextSize: number) => {
    setPageSize(nextSize);
    setPage(1);
  };

  const hasActiveFilters = Boolean(query.trim()) || stateFilter !== 'all' || sourceFilter !== 'all';

  const handleConfirmDelete = async (deleteFromTelegram: boolean) => {
    if (!deleteTarget) return;
    setDeleting(true);
    setDeleteError(null);
    try {
      await onDelete(deleteTarget.tracklistId, deleteFromTelegram);
      setDeleteTarget(null);
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : 'Не удалось удалить запись');
    } finally {
      setDeleting(false);
    }
  };

  const handleClearAll = async () => {
    setClearingAll(true);
    try {
      await onClearAll();
      setConfirmClearAll(false);
    } finally {
      setClearingAll(false);
    }
  };

  const handleExtractToCaption = async (record: PublishedRecord) => {
    if (!onExtractToCaption) return;
    setExtractingId(record.tracklistId);
    try {
      await onExtractToCaption(record);
    } finally {
      setExtractingId(null);
    }
  };

  const handleMoveToComments = async (record: PublishedRecord) => {
    if (!onMoveToComments) return;
    setMovingToCommentsId(record.tracklistId);
    try {
      await onMoveToComments(record);
    } finally {
      setMovingToCommentsId(null);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">История публикаций канала</h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
            Опубликованные сеты защищены от повторного автопостинга. Вы можете обновить пост, перенести треклист между аннотацией и комментариями или удалить запись.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {history.length > 0 && (
            confirmClearAll ? (
              <div className="inline-flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={clearingAll}
                  onClick={() => void handleClearAll()}
                  className="h-9 px-3 rounded-lg text-xs font-medium bg-red-600 hover:bg-red-500 disabled:opacity-40 text-white transition-colors whitespace-nowrap"
                >
                  {clearingAll ? 'Очистка...' : 'Подтвердить очистку'}
                </button>
                <button
                  type="button"
                  disabled={clearingAll}
                  onClick={() => setConfirmClearAll(false)}
                  className="h-9 px-2.5 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-white/5 transition-colors"
                >
                  Отмена
                </button>
              </div>
            ) : (
              <button
                type="button"
                onClick={() => setConfirmClearAll(true)}
                className="h-9 px-3 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-red-50 dark:hover:bg-red-500/10 border border-slate-200 dark:border-white/10 hover:border-red-200 dark:hover:border-red-500/30 text-slate-600 dark:text-slate-300 hover:text-red-600 dark:hover:text-red-400 inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
              >
                <Trash2 className="w-3.5 h-3.5" />
                Очистить историю
              </button>
            )
          )}
        </div>
      </div>

      {history.length > 0 && (
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <select
              value={stateFilter}
              onChange={(e) => {
                setStateFilter(e.target.value as HistoryStateFilter);
                setPage(1);
              }}
              aria-label="Фильтр по состоянию публикации"
              className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-800 dark:text-slate-200 focus:outline-none focus:border-sky-500"
            >
              <option value="all">Все публикации ({history.length})</option>
              <option value="with_audio">С аудио</option>
              <option value="awaiting_audio">Без аудио (только анонс)</option>
              <option value="audio_caption">Треклист в аннотации</option>
              <option value="messages">Треклист в комментариях</option>
              <option value="no_timecodes">Без таймкодов</option>
            </select>

            <select
              value={sourceFilter}
              onChange={(e) => {
                setSourceFilter(e.target.value as HistorySourceFilter);
                setPage(1);
              }}
              aria-label="Фильтр по формату или источнику"
              className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-800 dark:text-slate-200 focus:outline-none focus:border-sky-500"
            >
              <option value="all">Все форматы и источники</option>
              <option value="mp3">MP3</option>
              <option value="m4a">M4A</option>
              <option value="soundcloud">SoundCloud</option>
              <option value="youtube">YouTube</option>
              <option value="hearthis">HearThis</option>
              <option value="bbc">BBC Sounds</option>
              <option value="apple">Apple Podcasts</option>
            </select>
          </div>

          <div className="relative w-full lg:w-72">
            <Search className="w-4 h-4 text-slate-400 dark:text-slate-500 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              type="text"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setPage(1);
              }}
              placeholder="Поиск по истории..."
              className="w-full h-9 pl-9 pr-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
            />
          </div>
        </div>
      )}

      {filtered.length === 0 ? (
        <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-10 text-center">
          <p className="text-sm text-slate-700 dark:text-slate-300 font-medium">
            {history.length === 0 ? 'В канале ещё нет опубликованных сетов' : 'Ничего не найдено по текущему фильтру'}
          </p>
          {history.length === 0 ? (
            <button
              type="button"
              onClick={onGoToReleases}
              className="mt-4 inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors"
            >
              Выбрать первый сет
            </button>
          ) : (
            hasActiveFilters && (
              <button
                type="button"
                onClick={() => {
                  setQuery('');
                  setStateFilter('all');
                  setSourceFilter('all');
                  setPage(1);
                }}
                className="mt-4 inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-white/5 hover:bg-slate-200 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors"
              >
                Сбросить фильтры
              </button>
            )
          )}
        </div>
      ) : (
        <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden">
          <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200 dark:border-white/10 text-[11px] font-medium text-slate-500 dark:text-slate-400">
                <th className="py-3 px-4">Сет</th>
                <th className="py-3 px-4">Формат и размер</th>
                <th className="py-3 px-4">Треки</th>
                <th className="py-3 px-4">Опубликовано</th>
                <th className="py-3 px-4 text-right">Действия</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-white/5 text-xs">
              {paginatedHistory.map((item) => {
                const isCommentPlacement = item.telegramTracklistTarget?.placement === 'messages';
                const isCaptionPlacement = item.telegramTracklistTarget?.placement === 'audio_caption';
                const hasAudio = item.fileSizeBytes > 0 || Boolean(item.telegramAudioMessageId);

                return (
                  <tr key={item.tracklistId} className="hover:bg-slate-50 dark:hover:bg-white/[0.02]">
                    <td className="py-3 px-4">
                      <div className="flex items-center gap-3 min-w-[220px]">
                        <ArtworkImage src={item.artworkUrl} alt={item.title} className="w-10 h-10" />
                        <div className="min-w-0">
                          <div className="font-medium text-slate-900 dark:text-slate-100 truncate max-w-xs">
                            {item.title}
                          </div>
                          <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate max-w-xs">
                            {item.genres || item.sourcePlatform}
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="py-3 px-4 font-mono tabular-nums text-slate-700 dark:text-slate-300 whitespace-nowrap">
                      {hasAudio
                        ? `${item.format.toUpperCase()} · ${item.bitrateKbps}k · ${(item.fileSizeBytes / (1024 * 1024)).toFixed(1)} МБ`
                        : <span className="font-sans text-amber-600 dark:text-amber-400">Только анонс (без аудио)</span>}
                    </td>
                    <td className="py-3 px-4 font-mono tabular-nums text-slate-700 dark:text-slate-300 whitespace-nowrap">
                      <div className="flex items-center gap-1.5">
                        <span>{item.trackCount}</span>
                        {isCaptionPlacement && (
                          <span
                            className="font-sans text-[11px] text-emerald-600 dark:text-emerald-400"
                            title="Треклист находится в аннотации (подписи) к аудиосообщению"
                          >
                            · в аннотации
                          </span>
                        )}
                        {isCommentPlacement && (
                          <span
                            className="font-sans text-[11px] text-amber-600 dark:text-amber-400"
                            title="Треклист отправлен отдельным сообщением в ветку комментариев к посту"
                          >
                            · в комментариях
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="py-3 px-4 font-mono tabular-nums text-slate-500 dark:text-slate-400 whitespace-nowrap">
                      <div>{formatDateRu(item.publishedAt)}</div>
                      {item.updatedAt && (
                        <div className="text-[10px] text-sky-600 dark:text-sky-400">
                          обн. {formatDateRu(item.updatedAt)}
                        </div>
                      )}
                    </td>
                    <td className="py-3 px-4 text-right whitespace-nowrap">
                      <div className="inline-flex items-center gap-1.5">
                        {isCommentPlacement && onExtractToCaption && (
                          <button
                            type="button"
                            disabled={extractingId === item.tracklistId}
                            onClick={() => void handleExtractToCaption(item)}
                            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium text-emerald-700 dark:text-emerald-300 bg-emerald-50 dark:bg-emerald-500/10 hover:bg-emerald-100 dark:hover:bg-emerald-500/20 border border-emerald-200 dark:border-emerald-500/25 disabled:opacity-50 transition-colors"
                            title="Перенести треклист из комментариев в аннотацию к аудио: подтянет свежие таймкоды с 1001Tracklists и удалит старое сообщение из комментариев"
                          >
                            <ArrowUpRight className="w-3.5 h-3.5" />
                            <span>{extractingId === item.tracklistId ? 'Перенос...' : 'В аннотацию'}</span>
                          </button>
                        )}
                        {isCaptionPlacement && onMoveToComments && (
                          <button
                            type="button"
                            disabled={movingToCommentsId === item.tracklistId}
                            onClick={() => void handleMoveToComments(item)}
                            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-500/10 hover:bg-amber-100 dark:hover:bg-amber-500/20 border border-amber-200 dark:border-amber-500/25 disabled:opacity-50 transition-colors"
                            title="Перенести треклист из аннотации аудио в комментарии к посту и очистить подпись аудио"
                          >
                            <MessageSquare className="w-3.5 h-3.5" />
                            <span>{movingToCommentsId === item.tracklistId ? 'Перенос...' : 'В комментарии'}</span>
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => onEditPost(item)}
                          className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium text-sky-700 dark:text-sky-300 bg-sky-50 dark:bg-sky-500/10 hover:bg-sky-100 dark:hover:bg-sky-500/20 transition-colors"
                          title="Внести изменения или обновить таймкоды в уже опубликованном посте"
                        >
                          <Pencil className="w-3.5 h-3.5" />
                          <span>Обновить пост</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setDeleteError(null);
                            setDeleteTarget(item);
                          }}
                          className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium text-red-700 dark:text-red-300 bg-red-50 dark:bg-red-500/10 hover:bg-red-100 dark:hover:bg-red-500/20 transition-colors"
                          title="Удалить запись или пост"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                          <span>Удалить</span>
                        </button>
                        {item.telegramMessageUrl && (
                          <a
                            href={item.telegramMessageUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="p-1.5 rounded-md text-sky-600 dark:text-sky-400 hover:bg-sky-50 dark:hover:bg-sky-500/10 transition-colors"
                            title="Открыть в Telegram"
                          >
                            <ExternalLink className="w-4 h-4" />
                          </a>
                        )}
                        <a
                          href={item.tracklistUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 px-2 py-1 rounded-md hover:bg-slate-100 dark:hover:bg-white/5 transition-colors"
                        >
                          1001TL
                        </a>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          </div>

          <PaginationBar
            totalItems={filtered.length}
            page={safePage}
            pageSize={pageSize}
            onPageChange={setPage}
            onPageSizeChange={handlePageSizeChange}
          />
        </div>
      )}

      {deleteTarget && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 dark:bg-black/75 overflow-hidden overscroll-none"
          role="dialog"
          aria-modal="true"
          aria-labelledby="delete-history-title"
        >
          <div className="w-full max-w-md max-h-[90vh] overflow-y-auto overscroll-contain bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl shadow-xl">
            <div className="px-5 py-4 border-b border-slate-200 dark:border-white/10 flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 id="delete-history-title" className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                  Удалить публикацию
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 truncate mt-0.5">
                  {deleteTarget.title}
                </p>
              </div>
              <button
                type="button"
                onClick={() => {
                  setDeleteError(null);
                  setDeleteTarget(null);
                }}
                disabled={deleting}
                className="p-1 rounded-lg text-slate-400 hover:text-slate-900 dark:hover:text-white"
                aria-label="Закрыть"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-5 space-y-3 text-xs text-slate-600 dark:text-slate-300">
              <p>
                Выберите, удалить ли только запись из истории (пост останется в Telegram) или удалить также сообщения в Telegram-канале:
              </p>
              {deleteError && (
                <div className="p-2.5 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300">
                  {deleteError}
                </div>
              )}
              <div className="flex flex-col gap-2 pt-1">
                <button
                  type="button"
                  disabled={deleting}
                  onClick={() => void handleConfirmDelete(false)}
                  className="w-full py-2.5 px-4 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 transition-colors"
                >
                  Удалить только из истории
                </button>
                <button
                  type="button"
                  disabled={deleting}
                  onClick={() => void handleConfirmDelete(true)}
                  className="w-full py-2.5 px-4 rounded-lg text-xs font-medium bg-red-600 hover:bg-red-500 disabled:opacity-40 text-white transition-colors"
                >
                  {deleting ? 'Удаление...' : 'Удалить из истории и из Telegram'}
                </button>
                <button
                  type="button"
                  disabled={deleting}
                  onClick={() => setDeleteTarget(null)}
                  className="w-full py-2 px-4 rounded-lg text-xs font-medium text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200 transition-colors"
                >
                  Отмена
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
