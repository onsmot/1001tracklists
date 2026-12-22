import {
  AlertCircle,
  CheckCircle2,
  ExternalLink,
  FileCode2,
  Loader2,
  RefreshCw,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import type { PublishJob, QueueStats, TracklistDetails } from '../../shared/types.ts';
import { importTracklistHtml } from '../api.ts';
import { ArtworkImage } from './ArtworkImage.tsx';
import { PaginationBar } from './PaginationBar.tsx';

interface JobsViewProps {
  jobs: PublishJob[];
  queueStats?: QueueStats;
  onRefresh: () => void;
  onRetryJob: (job: PublishJob) => Promise<void>;
  onSubmitJobDetails: (job: PublishJob, details: TracklistDetails) => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onClearFinished: () => Promise<void>;
  onGoToReleases: () => void;
}

type JobStatusFilter = 'all' | 'active' | 'completed' | 'failed';
type JobTargetFilter = 'all' | 'telegram' | 'download';

const PAGE_SIZE_KEY = 'setcast-jobs-page-size';
const ALLOWED_PAGE_SIZES = [10, 25, 50, 100];

const STATUS_LABELS: Record<PublishJob['status'], string> = {
  discovered: 'Найден в ленте',
  queued: 'В очереди',
  scraping: 'Парсится страница',
  ready: 'Готов к загрузке',
  downloading: 'Скачивание аудио',
  transcoding: 'Конвертация и обложка',
  uploading: 'Отправка в Telegram',
  completed: 'Готово',
  failed: 'Ошибка',
};

function formatBytes(bytes?: number): string {
  if (!bytes) return '—';
  return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
}

function formatDuration(seconds?: number): string {
  if (!seconds) return '—';
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

export function JobsView({
  jobs,
  queueStats,
  onRefresh,
  onRetryJob,
  onSubmitJobDetails,
  onDeleteJob,
  onClearFinished,
  onGoToReleases,
}: JobsViewProps) {
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<JobStatusFilter>('all');
  const [targetFilter, setTargetFilter] = useState<JobTargetFilter>('all');
  const [htmlModalJob, setHtmlModalJob] = useState<PublishJob | null>(null);
  const [htmlInput, setHtmlInput] = useState('');
  const [htmlError, setHtmlError] = useState<string | null>(null);
  const [htmlSubmitting, setHtmlSubmitting] = useState(false);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState<number>(() => {
    try {
      const saved = Number(window.localStorage.getItem(PAGE_SIZE_KEY));
      if (ALLOWED_PAGE_SIZES.includes(saved)) return saved;
    } catch {
      // ignore
    }
    return 25;
  });

  const openHtmlModal = (job: PublishJob) => {
    setHtmlModalJob(job);
    setHtmlInput('');
    setHtmlError(null);
  };

  const closeHtmlModal = () => {
    if (htmlSubmitting) return;
    setHtmlModalJob(null);
    setHtmlInput('');
    setHtmlError(null);
  };

  const handleSubmitHtml = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!htmlModalJob) return;
    const raw = htmlInput.trim();
    if (!raw) {
      setHtmlError('Вставьте исходный HTML страницы треклиста.');
      return;
    }
    setHtmlSubmitting(true);
    setHtmlError(null);
    try {
      const res = await importTracklistHtml(raw, htmlModalJob.tracklistUrl);
      if (res.details.tracks.length === 0 && res.details.mediaSources.length === 0) {
        setHtmlError(
          'В HTML не найдены треки и медиассылки. Убедитесь, что страница полностью загрузилась в браузере, и скопируйте её исходный код (Ctrl+U).',
        );
        return;
      }
      await onSubmitJobDetails(htmlModalJob, res.details);
      setHtmlModalJob(null);
      setHtmlInput('');
      setHtmlError(null);
    } catch (err) {
      setHtmlError(err instanceof Error ? err.message : 'Не удалось загрузить HTML треклиста.');
    } finally {
      setHtmlSubmitting(false);
    }
  };

  const hasFinished = jobs.some((j) => j.status === 'completed' || j.status === 'failed');

  const counts = useMemo(() => {
    if (queueStats) {
      return {
        active: queueStats.pending + queueStats.active,
        completed: queueStats.completed,
        failed: queueStats.failed,
      };
    }
    let active = 0;
    let completed = 0;
    let failed = 0;
    for (const j of jobs) {
      if (j.status === 'completed') completed += 1;
      else if (j.status === 'failed') failed += 1;
      else active += 1;
    }
    return { active, completed, failed };
  }, [jobs, queueStats]);

  const filteredJobs = useMemo(() => {
    const q = query.trim().toLowerCase();
    return jobs.filter((job) => {
      if (statusFilter === 'active' && (job.status === 'completed' || job.status === 'failed')) {
        return false;
      }
      if (statusFilter === 'completed' && job.status !== 'completed') {
        return false;
      }
      if (statusFilter === 'failed' && job.status !== 'failed') {
        return false;
      }
      if (targetFilter === 'telegram' && !job.sendToTelegram) {
        return false;
      }
      if (targetFilter === 'download' && job.sendToTelegram) {
        return false;
      }
      if (q) {
        const hay = `${job.title} ${job.performer} ${job.sourcePlatform || ''} ${job.progressText} ${job.error || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [jobs, query, statusFilter, targetFilter]);

  const totalPages = Math.max(1, Math.ceil(filteredJobs.length / pageSize));
  const safePage = Math.min(page, totalPages);

  useEffect(() => {
    if (page !== safePage) {
      setPage(safePage);
    }
  }, [page, safePage]);

  const paginatedJobs = useMemo(() => {
    const start = (safePage - 1) * pageSize;
    return filteredJobs.slice(start, start + pageSize);
  }, [filteredJobs, safePage, pageSize]);

  const handlePageSizeChange = (nextSize: number) => {
    setPageSize(nextSize);
    setPage(1);
    try {
      window.localStorage.setItem(PAGE_SIZE_KEY, String(nextSize));
    } catch {
      // ignore
    }
  };

  const hasActiveFilters = Boolean(query.trim()) || statusFilter !== 'all' || targetFilter !== 'all';

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">Очередь публикаций (SQLite)</h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
            Сеты обрабатываются последовательно в прямом порядке 1001Tracklists. Сбой одного сета не отменяет остальную очередь.
          </p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {hasFinished && (
            <button
              type="button"
              onClick={() => void onClearFinished()}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium bg-white hover:bg-slate-50 dark:bg-[#121721] dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 transition-colors whitespace-nowrap"
            >
              Очистить завершённые
            </button>
          )}
          <button
            type="button"
            onClick={onRefresh}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-xs font-medium bg-white hover:bg-slate-50 dark:bg-[#121721] dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors whitespace-nowrap"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Обновить
          </button>
        </div>
      </div>

      {jobs.length > 0 && (
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <select
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as JobStatusFilter);
                setPage(1);
              }}
              aria-label="Фильтр по статусу задач"
              className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-800 dark:text-slate-200 focus:outline-none focus:border-sky-500"
            >
              <option value="all">Все статусы ({jobs.length})</option>
              <option value="active">В работе ({counts.active})</option>
              <option value="completed">Готово ({counts.completed})</option>
              <option value="failed">Ошибки ({counts.failed})</option>
            </select>

            <select
              value={targetFilter}
              onChange={(e) => {
                setTargetFilter(e.target.value as JobTargetFilter);
                setPage(1);
              }}
              aria-label="Фильтр по типу задачи"
              className="h-9 px-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-800 dark:text-slate-200 focus:outline-none focus:border-sky-500"
            >
              <option value="all">Все задачи</option>
              <option value="telegram">Публикация в Telegram</option>
              <option value="download">Только файл</option>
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
              placeholder="Поиск по названию, источнику, ошибке..."
              className="w-full h-9 pl-9 pr-3 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
            />
          </div>
        </div>
      )}

      {jobs.length === 0 ? (
        <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-10 text-center">
          <p className="text-sm text-slate-700 dark:text-slate-300 font-medium">Очередь пока пуста</p>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-1.5 max-w-md mx-auto">
            Выберите любой треклист в ленте релизов или вставьте ссылку на сет, чтобы поставить задачу в очередь на VPS.
          </p>
          <button
            type="button"
            onClick={onGoToReleases}
            className="mt-4 inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors"
          >
            Перейти к релизам
          </button>
        </div>
      ) : filteredJobs.length === 0 ? (
        <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-10 text-center">
          <p className="text-sm text-slate-700 dark:text-slate-300 font-medium">
            Задач по выбранному фильтру не найдено
          </p>
          {hasActiveFilters && (
            <button
              type="button"
              onClick={() => {
                setQuery('');
                setStatusFilter('all');
                setTargetFilter('all');
                setPage(1);
              }}
              className="mt-4 inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-white/5 hover:bg-slate-200 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors"
            >
              Сбросить фильтры
            </button>
          )}
        </div>
      ) : (
        <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-200 dark:border-white/10 text-[11px] font-medium text-slate-500 dark:text-slate-400">
                  <th className="py-3 px-4">Сет</th>
                  <th className="py-3 px-4">Статус и прогресс</th>
                  <th className="py-3 px-4">Параметры</th>
                  <th className="py-3 px-4 text-right">Действия</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-white/5 text-xs">
                {paginatedJobs.map((job) => {
                  const isActive = job.status !== 'completed' && job.status !== 'failed';
                  const retries = job.retryCount ?? 0;
                  const maxRetries = job.maxRetries ?? 2;

                  return (
                    <tr key={job.id} className="hover:bg-slate-50 dark:hover:bg-white/[0.02]">
                      <td className="py-3 px-4 align-top">
                        <div className="flex items-start gap-3 min-w-[230px]">
                          <ArtworkImage src={job.artworkUrl} alt={job.title} className="w-11 h-11 shrink-0" />
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5">
                              {job.queueOrder ? (
                                <span className="font-mono tabular-nums text-[11px] text-slate-400 dark:text-slate-500 shrink-0">
                                  #{job.queueOrder}
                                </span>
                              ) : null}
                              <span className="font-medium text-slate-900 dark:text-slate-100 truncate max-w-xs">
                                {job.title}
                              </span>
                            </div>
                            <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                              {job.sendToTelegram ? 'В Telegram' : 'Только файл'}
                              {job.sourcePlatform && (
                                <>
                                  <span aria-hidden="true"> · </span>
                                  <span className="capitalize">{job.sourcePlatform}</span>
                                </>
                              )}
                              {retries > 0 && (
                                <>
                                  <span aria-hidden="true"> · </span>
                                  <span className="font-mono tabular-nums text-amber-600 dark:text-amber-400">
                                    попытка {retries}/{maxRetries}
                                  </span>
                                </>
                              )}
                            </div>
                            {job.error && (
                              <div className="text-[11px] text-red-600 dark:text-red-400 mt-1 max-w-md leading-snug">
                                {job.error}
                              </div>
                            )}
                          </div>
                        </div>
                      </td>

                      <td className="py-3 px-4 align-top">
                        <div
                          className={`inline-flex items-center gap-1.5 font-medium whitespace-nowrap ${
                            job.status === 'completed'
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : job.status === 'failed'
                                ? 'text-red-600 dark:text-red-400'
                                : 'text-sky-600 dark:text-sky-400'
                          }`}
                        >
                          {isActive && <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />}
                          {job.status === 'completed' && <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />}
                          {job.status === 'failed' && <AlertCircle className="w-3.5 h-3.5 shrink-0" />}
                          <span>{STATUS_LABELS[job.status]}</span>
                        </div>
                        <div className="text-[11px] text-slate-500 dark:text-slate-400 font-mono tabular-nums mt-0.5 max-w-xs">
                          {job.progressText}
                        </div>
                      </td>

                      <td className="py-3 px-4 align-top font-mono tabular-nums text-slate-600 dark:text-slate-300 whitespace-nowrap">
                        <span>{job.format.toUpperCase()}</span>
                        {job.bitrateKbps ? ` · ${job.bitrateKbps}k` : ''}
                        {job.fileSizeBytes ? ` · ${formatBytes(job.fileSizeBytes)}` : ''}
                        {job.durationSeconds ? ` · ${formatDuration(job.durationSeconds)}` : ''}
                      </td>

                      <td className="py-3 px-4 align-top text-right whitespace-nowrap">
                        <div className="inline-flex flex-wrap items-center justify-end gap-1.5">
                          {job.telegramMessageUrl && (
                            <a
                              href={job.telegramMessageUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium bg-sky-50 hover:bg-sky-100 dark:bg-sky-500/15 dark:hover:bg-sky-500/25 border border-sky-200 dark:border-sky-500/30 text-sky-700 dark:text-sky-300 transition-colors whitespace-nowrap"
                            >
                              Пост в Telegram
                              <ExternalLink className="w-3.5 h-3.5" />
                            </a>
                          )}
                          {(job.status === 'discovered' || job.status === 'scraping' || job.status === 'failed') && (
                            <button
                              type="button"
                              onClick={() => openHtmlModal(job)}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium bg-amber-50 hover:bg-amber-100 dark:bg-amber-500/15 dark:hover:bg-amber-500/25 border border-amber-200 dark:border-amber-500/30 text-amber-800 dark:text-amber-300 transition-colors whitespace-nowrap"
                              title="Вставить HTML страницы из браузера и продолжить очередь"
                            >
                              <FileCode2 className="w-3.5 h-3.5" />
                              Вставить HTML
                            </button>
                          )}
                          {job.status === 'failed' && (
                            <button
                              type="button"
                              onClick={() => void onRetryJob(job)}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium bg-slate-100 hover:bg-slate-200/80 dark:bg-white/5 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors whitespace-nowrap"
                            >
                              <RefreshCw className="w-3.5 h-3.5" />
                              Повторить
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => void onDeleteJob(job.id)}
                            className="p-1.5 rounded-md text-slate-400 hover:text-red-600 dark:hover:text-red-400 hover:bg-red-50 dark:hover:bg-red-500/10 transition-colors"
                            title="Убрать из очереди"
                          >
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          <PaginationBar
            totalItems={filteredJobs.length}
            page={safePage}
            pageSize={pageSize}
            onPageChange={setPage}
            onPageSizeChange={handlePageSizeChange}
          />
        </div>
      )}

      {htmlModalJob && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 backdrop-blur-xs p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="job-html-modal-title"
          onClick={closeHtmlModal}
        >
          <div
            className="w-full max-w-xl bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl shadow-xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-3 px-5 py-4 border-b border-slate-200 dark:border-white/10">
              <div className="min-w-0">
                <h3
                  id="job-html-modal-title"
                  className="text-sm font-semibold text-slate-900 dark:text-slate-100"
                >
                  Вставить HTML для задачи {htmlModalJob.queueOrder ? `#${htmlModalJob.queueOrder}` : ''}
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                  {htmlModalJob.title}
                </p>
              </div>
              <button
                type="button"
                onClick={closeHtmlModal}
                disabled={htmlSubmitting}
                className="p-1 rounded-md text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors disabled:opacity-50"
                aria-label="Закрыть окно"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={(e) => void handleSubmitHtml(e)} className="p-5 space-y-4">
              <div className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed space-y-1.5">
                <p>
                  1. Откройте страницу треклиста в своём браузере и дождитесь полной загрузки.
                </p>
                <p>
                  2. Нажмите <span className="font-mono">Ctrl+U</span> (или DevTools → Elements → Copy outerHTML), скопируйте весь код (<span className="font-mono">Ctrl+A</span>, <span className="font-mono">Ctrl+C</span>) и вставьте ниже.
                </p>
                <a
                  href={htmlModalJob.tracklistUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1.5 font-medium text-sky-600 dark:text-sky-400 hover:underline mt-1"
                >
                  Открыть страницу на 1001Tracklists
                  <ExternalLink className="w-3.5 h-3.5" />
                </a>
              </div>

              <textarea
                value={htmlInput}
                onChange={(e) => setHtmlInput(e.target.value)}
                rows={7}
                placeholder="Вставьте сюда исходный HTML страницы с 1001tracklists.com..."
                className="w-full p-3 text-xs font-mono bg-slate-50 dark:bg-[#0b0f17] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
              />

              {htmlError && (
                <div className="text-xs text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/20 rounded-lg px-3 py-2">
                  {htmlError}
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={closeHtmlModal}
                  disabled={htmlSubmitting}
                  className="px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 hover:bg-slate-200 dark:bg-white/5 dark:hover:bg-white/10 text-slate-700 dark:text-slate-200 transition-colors disabled:opacity-50"
                >
                  Отмена
                </button>
                <button
                  type="submit"
                  disabled={htmlSubmitting || !htmlInput.trim()}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors disabled:opacity-50"
                >
                  {htmlSubmitting && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  {htmlSubmitting ? 'Сохранение...' : 'Загрузить и продолжить очередь'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
