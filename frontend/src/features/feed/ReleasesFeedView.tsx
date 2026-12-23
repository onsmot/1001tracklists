import { Check, Send } from 'lucide-react';
import type { GenreOption, PublishedRecord, TracklistSummary } from '../../../../contracts/types.ts';
import { PLATFORM_SHORT_LABEL } from '../../shared/utils/tracks.ts';
import { ArtworkImage } from '../../shared/components/ArtworkImage.tsx';

interface ReleasesFeedViewProps {
  genres: GenreOption[];
  selectedGenre: string;
  onSelectGenre: (slug: string) => void;
  onlyAudio: boolean;
  onSelectOnlyAudio: (value: boolean) => void;
  searchQuery: string;
  onSearchQueryChange: (value: string) => void;
  feedLoading: boolean;
  feedError: string | null;
  filteredReleases: TracklistSummary[];
  visibleCount: number;
  onShowMore: () => void;
  feedUpdatedAt: string | null;
  selectedId: string | null;
  history: PublishedRecord[];
  historyLoaded: boolean;
  pollDispatching: boolean;
  onRetryFeed: () => void;
  onDispatchPoll: () => void;
  onInspectItem: (item: TracklistSummary) => void;
  onQuickPublish: (item: TracklistSummary, e: React.MouseEvent) => void;
}

export function ReleasesFeedView({
  genres,
  selectedGenre,
  onSelectGenre,
  onlyAudio,
  onSelectOnlyAudio,
  searchQuery,
  onSearchQueryChange,
  feedLoading,
  feedError,
  filteredReleases,
  visibleCount,
  onShowMore,
  feedUpdatedAt,
  selectedId,
  history,
  historyLoaded,
  pollDispatching,
  onRetryFeed,
  onDispatchPoll,
  onInspectItem,
  onQuickPublish,
}: ReleasesFeedViewProps) {
  return (
    <div className="space-y-4">
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <select
            value={selectedGenre}
            onChange={(e) => onSelectGenre(e.target.value)}
            className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-800 dark:text-slate-200 focus:outline-none focus:border-sky-500"
          >
            {genres.map((g) => (
              <option key={g.slug || 'all'} value={g.slug}>
                {g.label}
              </option>
            ))}
          </select>

          <div className="flex items-center gap-1 p-1 bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg">
            <button
              type="button"
              onClick={() => onSelectOnlyAudio(true)}
              className={`px-3 py-1 text-xs font-medium rounded-md transition-colors whitespace-nowrap ${
                onlyAudio
                  ? 'bg-slate-100 dark:bg-white/10 text-slate-900 dark:text-white'
                  : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              С доступным аудио
            </button>
            <button
              type="button"
              onClick={() => onSelectOnlyAudio(false)}
              className={`px-3 py-1 text-xs font-medium rounded-md transition-colors whitespace-nowrap ${
                !onlyAudio
                  ? 'bg-slate-100 dark:bg-white/10 text-slate-900 dark:text-white'
                  : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
              }`}
            >
              Все релизы
            </button>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => onSearchQueryChange(e.target.value)}
            placeholder="Фильтр по названию или жанру..."
            className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500 w-full sm:w-64"
          />
        </div>
      </div>

      <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden">
        {feedLoading ? (
          <div className="divide-y divide-slate-100 dark:divide-white/5">
            {Array.from({ length: 8 }).map((_, i) => (
              <div key={i} className="p-4 flex items-center gap-3.5 animate-pulse">
                <div className="w-14 h-14 rounded-lg bg-slate-200 dark:bg-white/5 shrink-0" />
                <div className="flex-1 space-y-2">
                  <div className="h-4 bg-slate-200 dark:bg-white/5 rounded w-3/4" />
                  <div className="h-3 bg-slate-200 dark:bg-white/5 rounded w-1/2" />
                </div>
              </div>
            ))}
          </div>
        ) : feedError ? (
          <div className="p-8 text-center space-y-3">
            <p className="text-sm text-red-600 dark:text-red-400">{feedError}</p>
            <button
              type="button"
              onClick={onRetryFeed}
              className="px-4 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-white/5 hover:bg-slate-200 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200"
            >
              Повторить загрузку
            </button>
          </div>
        ) : filteredReleases.length === 0 ? (
          <div className="p-8 text-center space-y-3">
            <p className="text-sm text-slate-700 dark:text-slate-300 font-medium">
              По текущему фильтру релизов пока нет
            </p>
            <p className="text-xs text-slate-500 dark:text-slate-400 max-w-md mx-auto">
              Отключите фильтр «С доступным аудио», выберите «Все жанры» или запустите парсинг свежей ленты 1001Tracklists.
            </p>
            <button
              type="button"
              disabled={pollDispatching}
              onClick={onDispatchPoll}
              className="px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
            >
              {pollDispatching ? 'Запуск...' : 'Проверить свежие сеты'}
            </button>
          </div>
        ) : (
          <div className="divide-y divide-slate-100 dark:divide-white/5">
            {filteredReleases.slice(0, visibleCount).map((item) => {
              const isSelected = selectedId === item.id;
              const isPub = historyLoaded
                ? history.some((h) => h.tracklistId === item.id)
                : Boolean(item.published || history.some((h) => h.tracklistId === item.id));

              return (
                <div
                  key={item.id}
                  onClick={() => onInspectItem(item)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      onInspectItem(item);
                    }
                  }}
                  className={`p-4 flex items-center gap-3.5 cursor-pointer transition-colors ${
                    isSelected ? 'bg-sky-50 dark:bg-sky-500/10' : 'hover:bg-slate-50 dark:hover:bg-white/[0.025]'
                  }`}
                >
                  <ArtworkImage src={item.artworkUrl} alt={item.title} className="w-14 h-14" />

                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <h3 className="text-sm font-medium text-slate-900 dark:text-slate-100 truncate">
                        {item.title}
                      </h3>
                    </div>

                    <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-slate-500 dark:text-slate-400">
                      {item.date && <span className="font-mono tabular-nums">{item.date}</span>}
                      {item.duration && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span className="font-mono tabular-nums">{item.duration}</span>
                        </>
                      )}
                      {item.idedRatio && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span className="font-mono tabular-nums">{item.idedRatio} треков</span>
                        </>
                      )}
                      {item.genres && (
                        <>
                          <span aria-hidden="true">·</span>
                          <span className="truncate max-w-[200px]">{item.genres}</span>
                        </>
                      )}
                    </div>

                    <div className="mt-1 flex items-center gap-2 text-[11px]">
                      <span
                        className={
                          item.hasDownloadableSource
                            ? 'text-emerald-600 dark:text-emerald-400'
                            : item.audioStatus === 'unknown'
                              ? 'text-slate-500 dark:text-slate-400'
                              : 'text-slate-400 dark:text-slate-500'
                        }
                      >
                        {item.platforms.length > 0
                          ? item.platforms.map((p) => PLATFORM_SHORT_LABEL[p] || p).join(' · ')
                          : item.audioStatus === 'unknown'
                            ? 'Аудио: откройте сет'
                            : 'Автопоиск при публикации'}
                      </span>
                      {isPub && (
                        <>
                          <span aria-hidden="true" className="text-slate-300 dark:text-slate-600">·</span>
                          <span className="inline-flex items-center gap-1 text-sky-600 dark:text-sky-400">
                            <Check className="w-3 h-3" /> В канале
                          </span>
                        </>
                      )}
                    </div>
                  </div>

                  <button
                    type="button"
                    onClick={(e) => onQuickPublish(item, e)}
                    className="px-3 py-1.5 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white inline-flex items-center gap-1.5 transition-colors whitespace-nowrap shrink-0"
                    title="Поставить в очередь на публикацию в Telegram"
                  >
                    <Send className="w-3.5 h-3.5" />
                    <span className="hidden sm:inline">В очередь</span>
                  </button>
                </div>
              );
            })}
          </div>
        )}

        {!feedLoading && !feedError && filteredReleases.length > 0 && (
          <div className="px-4 py-3.5 border-t border-slate-200 dark:border-white/10 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500 dark:text-slate-400">
            <span className="font-mono tabular-nums">
              Показано {Math.min(visibleCount, filteredReleases.length)} из {filteredReleases.length}
              {feedUpdatedAt
                ? ` · Обновлено: ${new Date(feedUpdatedAt).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })}`
                : ''}
            </span>

            <div className="flex items-center gap-2">
              {visibleCount < filteredReleases.length && (
                <button
                  type="button"
                  onClick={onShowMore}
                  className="px-3 py-1.5 rounded-md bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 hover:bg-slate-100 dark:hover:bg-white/5 text-slate-700 dark:text-slate-200 transition-colors"
                >
                  Показать ещё ({Math.min(25, filteredReleases.length - visibleCount)})
                </button>
              )}
              <button
                type="button"
                disabled={pollDispatching}
                onClick={onDispatchPoll}
                className="px-3 py-1.5 rounded-md bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 hover:bg-slate-100 dark:hover:bg-white/5 disabled:opacity-50 text-slate-700 dark:text-slate-200 transition-colors"
              >
                {pollDispatching ? 'Запуск...' : 'Автопроверка в очередь'}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
