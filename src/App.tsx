import { Link2, Menu, RefreshCw, X } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  DEFAULT_SETTINGS,
  type AppSettings,
  type AudioFormat,
  type AuthStatus,
  type GenreOption,
  type MixcloudCookiesStatus,
  type PipelineRuntimeInfo,
  type PublishedRecord,
  type PublishJob,
  type PublishMode,
  type QueueStats,
  type TelegramConfigStatus,
  type TracklistDetails,
  type TracklistSummary,
  type YouTubeCookiesStatus,
} from '../shared/types.ts';
import {
  clearFinishedJobsApi,
  clearHistoryApi,
  createJob,
  deleteHistoryRecord,
  deleteJob,
  deleteMixcloudCookies,
  deleteYouTubeCookies,
  extractTracklistToAudioCaption,
  fetchAuthStatus,
  fetchBootstrap,
  fetchGenres,
  fetchHistory,
  fetchJobs,
  fetchTracklists,
  importTracklistHtml,
  inspectTracklist,
  logoutAdmin,
  onAuthFailure,
  retryJob,
  saveAndVerifyTelegramConfig,
  saveMixcloudCookies,
  saveSettings,
  saveYouTubeCookies,
  submitJobDetails,
  triggerAutoPollNow,
} from './api.ts';
import { AuthGate } from './components/AuthGate.tsx';
import { EditPublishedPostModal } from './components/EditPublishedPostModal.tsx';
import { HistoryView } from './components/HistoryView.tsx';
import { JobsView } from './components/JobsView.tsx';
import { ReleaseInspector } from './components/ReleaseInspector.tsx';
import { ReleasesFeedView } from './components/ReleasesFeedView.tsx';
import { SettingsView } from './components/SettingsView.tsx';
import { SidebarNav, TAB_TITLES, type NavTab, type ThemeMode } from './components/SidebarNav.tsx';
import { countTracklistTimecodes } from './utils/tracks.ts';
import { useLockBodyScroll } from './utils/useLockBodyScroll.ts';

const THEME_STORAGE_KEY = 'setcast-theme';

export default function App() {
  const [activeTab, setActiveTab] = useState<NavTab>('releases');
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [theme, setTheme] = useState<ThemeMode>(() => {
    if (typeof window !== 'undefined' && window.localStorage.getItem(THEME_STORAGE_KEY) === 'light') {
      return 'light';
    }
    return 'dark';
  });

  // Auth gate state (token stays in memory inside src/api.ts)
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [authenticated, setAuthenticated] = useState(false);

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore storage errors
    }
  }, [theme]);

  useEffect(() => {
    onAuthFailure(() => setAuthenticated(false));
    fetchAuthStatus()
      .then((status) => setAuthStatus(status))
      .catch(() => setAuthStatus({ configured: true, needsSetup: false, mode: 'env' }));
    return () => onAuthFailure(null);
  }, []);

  // Feed state
  const [genres, setGenres] = useState<GenreOption[]>([]);
  const [selectedGenre, setSelectedGenre] = useState('');
  const [onlyAudio, setOnlyAudio] = useState(true);
  const [searchQuery, setSearchQuery] = useState('');
  const [visibleCount, setVisibleCount] = useState(25);
  const [releases, setReleases] = useState<TracklistSummary[]>([]);
  const [feedUpdatedAt, setFeedUpdatedAt] = useState<string | null>(null);
  const [feedLoading, setFeedLoading] = useState(true);
  const [feedError, setFeedError] = useState<string | null>(null);
  const [pollDispatching, setPollDispatching] = useState(false);
  const feedRequestKeyRef = useRef(0);

  // Selected tracklist inspector state
  const [urlInput, setUrlInput] = useState('');
  const [requestedUrl, setRequestedUrl] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [inspectedDetails, setInspectedDetails] = useState<TracklistDetails | null>(null);
  const [inspectedPublished, setInspectedPublished] = useState(false);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(false);

  // Jobs, history, settings, telegram config
  const [jobs, setJobs] = useState<PublishJob[]>([]);
  const [queueStats, setQueueStats] = useState<QueueStats | undefined>(undefined);
  const [history, setHistory] = useState<PublishedRecord[]>([]);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  const [pipelineRuntime, setPipelineRuntime] = useState<PipelineRuntimeInfo | null>(null);
  const [autoPollStatus, setAutoPollStatus] = useState<{
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  }>({ lastPollAt: null, lastPollResult: null });
  const [telegramConfig, setTelegramConfig] = useState<TelegramConfigStatus>({
    configured: false,
    fromEnv: false,
    maskedToken: '',
    channelId: '',
  });
  const [youtubeCookiesStatus, setYoutubeCookiesStatus] = useState<YouTubeCookiesStatus>({
    configured: false,
    lineCount: 0,
  });
  const [mixcloudCookiesStatus, setMixcloudCookiesStatus] = useState<MixcloudCookiesStatus>({
    configured: false,
    lineCount: 0,
  });
  const [editingPost, setEditingPost] = useState<{
    record: PublishedRecord;
    details?: TracklistDetails | null;
    initialPlacement?: 'audio_caption' | 'messages';
  } | null>(null);
  const [toast, setToast] = useState<{ text: string; isError?: boolean } | null>(null);

  const showToast = useCallback((text: string, isError = false) => {
    setToast({ text, isError });
    setTimeout(() => {
      setToast((prev) => (prev?.text === text ? null : prev));
    }, 4000);
  }, []);

  const loadFeed = useCallback(async (genre: string, audioFilter: boolean, forceRefresh = false) => {
    const reqKey = ++feedRequestKeyRef.current;
    setFeedLoading(true);
    setFeedError(null);
    setVisibleCount(25);
    try {
      const data = await fetchTracklists({ genre, onlyAudio: audioFilter, forceRefresh });
      if (reqKey !== feedRequestKeyRef.current) return;
      setReleases(data.items);
      setFeedUpdatedAt(data.updatedAt);
    } catch (err) {
      if (reqKey !== feedRequestKeyRef.current) return;
      setFeedError(err instanceof Error ? err.message : 'Не удалось загрузить ленту релизов');
    } finally {
      if (reqKey === feedRequestKeyRef.current) {
        setFeedLoading(false);
      }
    }
  }, []);

  const refreshSidebarData = useCallback(async () => {
    try {
      const boot = await fetchBootstrap(true);
      setJobs(boot.jobs || []);
      setQueueStats(boot.queueStats);
      setHistory(boot.history || []);
      setHistoryLoaded(true);
      setSettings({ ...DEFAULT_SETTINGS, ...(boot.settings || {}) });
      if (boot.pipelineRuntime) setPipelineRuntime(boot.pipelineRuntime);
      setAutoPollStatus({
        lastPollAt: boot.autoPollState?.lastPollAt || null,
        lastPollResult: boot.autoPollState?.lastPollResult || null,
      });
      if (boot.telegramMeta) setTelegramConfig(boot.telegramMeta);
      setYoutubeCookiesStatus({
        configured: Boolean(boot.youtubeCookies && (boot.youtubeCookies.lineCount ?? 0) > 0),
        lineCount: boot.youtubeCookies?.lineCount ?? 0,
        updatedAt: boot.youtubeCookies?.updatedAt,
      });
      setMixcloudCookiesStatus({
        configured: Boolean(boot.mixcloudCookies && (boot.mixcloudCookies.lineCount ?? 0) > 0),
        lineCount: boot.mixcloudCookies?.lineCount ?? 0,
        updatedAt: boot.mixcloudCookies?.updatedAt,
      });
    } catch {
      // handled by auth failure listener if 401
    }
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    fetchGenres().then((res) => setGenres(res.genres)).catch(() => {});
    void refreshSidebarData();
  }, [authenticated, refreshSidebarData]);

  useEffect(() => {
    if (!authenticated) return;
    void loadFeed(selectedGenre, onlyAudio);
  }, [authenticated, selectedGenre, onlyAudio, loadFeed]);

  const hasActiveJobs = useMemo(
    () => jobs.some((j) => j.status !== 'completed' && j.status !== 'failed'),
    [jobs],
  );

  useEffect(() => {
    if (!authenticated || activeTab !== 'history') return;
    fetchHistory()
      .then((res) => {
        setHistory(res.history);
        setHistoryLoaded(true);
      })
      .catch(() => {});
  }, [authenticated, activeTab]);

  useEffect(() => {
    if (!authenticated || (!hasActiveJobs && activeTab !== 'jobs')) return;
    const timer = setInterval(() => {
      fetchJobs()
        .then((res) => {
          setJobs(res.jobs);
          setQueueStats(res.queueStats);
        })
        .catch(() => {});
      if (hasActiveJobs) {
        fetchHistory()
          .then((res) => {
            setHistory(res.history);
            setHistoryLoaded(true);
          })
          .catch(() => {});
      }
    }, 3500);
    return () => clearInterval(timer);
  }, [authenticated, hasActiveJobs, activeTab]);

  useLockBodyScroll(inspectorOpen || Boolean(editingPost) || mobileMenuOpen);

  useEffect(() => {
    if (!inspectorOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setInspectorOpen(false);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [inspectorOpen]);

  const handleLogout = async () => {
    await logoutAdmin();
    setAuthenticated(false);
    setJobs([]);
    setHistory([]);
    setReleases([]);
  };

  const handleInspectUrl = useCallback(
    async (url: string, idHint?: string, summary?: TracklistSummary) => {
      setRequestedUrl(url);
      setSelectedId(idHint || null);
      setInspectLoading(true);
      setInspectError(null);
      setInspectorOpen(true);
      setActiveTab('releases');
      try {
        const res = await inspectTracklist(url, summary);
        setInspectedDetails(res.details);
        setInspectedPublished(history.some((h) => h.tracklistId === res.details.id));
        setSelectedId(res.details.id);
        const platforms = Array.from(new Set(res.details.mediaSources.map((s) => s.platform)));
        const hasDownload = res.details.mediaSources.some((s) => s.downloadable);
        setReleases((prev) =>
          prev.map((r) =>
            r.id === res.details.id
              ? {
                  ...r,
                  artworkUrl: res.details.artworkUrl || r.artworkUrl,
                  platforms,
                  hasDownloadableSource: hasDownload,
                  audioStatus: hasDownload ? 'available' : 'none',
                }
              : r,
          ),
        );
      } catch (err) {
        setInspectError(err instanceof Error ? err.message : 'Ошибка загрузки треклиста');
      } finally {
        setInspectLoading(false);
      }
    },
    [history],
  );

  const handleImportHtml = useCallback(
    async (html: string, urlHint?: string) => {
      const res = await importTracklistHtml(html, urlHint);
      setInspectError(null);
      setInspectedDetails(res.details);
      setInspectedPublished(history.some((h) => h.tracklistId === res.details.id));
      setSelectedId(res.details.id);
      const cueCount = countTracklistTimecodes(res.details.tracks);
      showToast(
        cueCount > 0
          ? `Загружено из HTML: ${res.details.tracks.length} треков (${cueCount} с таймкодами)`
          : `Загружено из HTML: ${res.details.tracks.length} треков`,
      );
    },
    [history, showToast],
  );

  const handleDispatchPollFromFeed = useCallback(async () => {
    setPollDispatching(true);
    try {
      const res = await triggerAutoPollNow();
      setAutoPollStatus({ lastPollAt: res.lastPollAt, lastPollResult: res.lastPollResult });
      showToast('Проверка новых релизов запущена в фоне на VPS');
      setTimeout(() => {
        void loadFeed(selectedGenre, onlyAudio, false);
        void refreshSidebarData();
      }, 3000);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Не удалось запустить проверку', true);
    } finally {
      setPollDispatching(false);
    }
  }, [loadFeed, onlyAudio, refreshSidebarData, selectedGenre, showToast]);

  const handleStartJobFromInspector = async (params: {
    format: AudioFormat;
    publishMode: PublishMode;
    sendToTelegram: boolean;
    customAudioUrl?: string;
    customArtworkUrl?: string;
  }) => {
    if (!inspectedDetails) return;
    try {
      const res = await createJob({
        tracklistId: inspectedDetails.id,
        tracklistUrl: inspectedDetails.url,
        title: inspectedDetails.title,
        performer: inspectedDetails.performer,
        artworkUrl: params.customArtworkUrl || inspectedDetails.artworkUrl,
        format: params.format,
        publishMode: params.publishMode,
        sendToTelegram: params.sendToTelegram,
        customAudioUrl: params.customAudioUrl,
        customArtworkUrl: params.customArtworkUrl,
      });
      setJobs((prev) => [res.job, ...prev.filter((j) => j.id !== res.job.id)]);
      setQueueStats(res.queueStats);
      showToast(`Добавлено в очередь (#${res.job.queueOrder ?? ''})`);
      setInspectorOpen(false);
      setActiveTab('jobs');
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Ошибка постановки в очередь', true);
    }
  };

  const handleQuickPublish = async (item: TracklistSummary, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      const res = await createJob({
        tracklistId: item.id,
        tracklistUrl: item.url,
        title: item.title,
        artworkUrl: item.artworkUrl,
        format: settings.audioFormat,
        publishMode: settings.publishMode,
        sendToTelegram: true,
      });
      setJobs((prev) => [res.job, ...prev.filter((j) => j.id !== res.job.id)]);
      setQueueStats(res.queueStats);
      showToast(`«${item.title}» добавлен в очередь (#${res.job.queueOrder ?? ''})`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Ошибка постановки в очередь', true);
    }
  };

  const filteredReleases = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return releases;
    return releases.filter(
      (r) => r.title.toLowerCase().includes(q) || r.genres.toLowerCase().includes(q),
    );
  }, [releases, searchQuery]);

  const activeJobsCount = useMemo(
    () => jobs.filter((j) => j.status !== 'completed' && j.status !== 'failed').length,
    [jobs],
  );

  if (!authenticated) {
    return (
      <AuthGate
        authStatus={authStatus}
        onAuthenticated={(nextStatus) => {
          if (nextStatus) setAuthStatus(nextStatus);
          setAuthenticated(true);
        }}
      />
    );
  }

  return (
    <div className="min-h-screen bg-[#F8FAFC] dark:bg-[#0B0E14] text-slate-900 dark:text-slate-100 flex transition-colors duration-150">
      <SidebarNav
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        activeJobsCount={activeJobsCount}
        historyCount={history.length}
        telegramConfig={telegramConfig}
        settings={settings}
        theme={theme}
        onThemeChange={setTheme}
        mobileMenuOpen={mobileMenuOpen}
        onCloseMobileMenu={() => setMobileMenuOpen(false)}
      />

      <div className="flex-1 min-w-0 flex flex-col">
        <header className="h-16 px-4 sm:px-6 border-b border-slate-200 dark:border-white/10 bg-white dark:bg-[#0B0E14] flex items-center justify-between gap-4 sm:gap-8 shrink-0">
          <div className="flex items-center gap-3 min-w-0">
            <button
              type="button"
              onClick={() => setMobileMenuOpen(true)}
              className="lg:hidden p-2 -ml-2 text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white"
              aria-label="Открыть меню"
            >
              <Menu className="w-5 h-5" />
            </button>
            <div className="flex items-center gap-2 text-sm truncate">
              <span className="text-slate-400 dark:text-slate-500 hidden sm:inline">1001Tracklists</span>
              <span className="text-slate-300 dark:text-slate-600 hidden sm:inline">/</span>
              <h1 className="font-semibold text-slate-900 dark:text-slate-100 truncate">{TAB_TITLES[activeTab]}</h1>
            </div>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (urlInput.trim()) void handleInspectUrl(urlInput.trim());
            }}
            className="hidden md:flex items-center gap-2 flex-1 max-w-md"
          >
            <div className="relative flex-1">
              <Link2 className="w-4 h-4 text-slate-400 dark:text-slate-500 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="url"
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
                placeholder="Вставьте ссылку 1001tracklists.com/tracklist/..."
                className="w-full h-9 pl-9 pr-3 text-xs bg-slate-50 dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
              />
            </div>
            <button
              type="submit"
              className="h-9 px-3 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#121721] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 transition-colors whitespace-nowrap shrink-0"
            >
              Открыть
            </button>
          </form>

          <button
            type="button"
            onClick={() => {
              void loadFeed(selectedGenre, onlyAudio, true);
              void refreshSidebarData();
            }}
            className="h-9 px-4 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white inline-flex items-center gap-2 transition-colors whitespace-nowrap shrink-0"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${feedLoading ? 'animate-spin' : ''}`} />
            Обновить ленту
          </button>
        </header>

        <main className="flex-1 p-4 sm:p-6 max-w-[1440px] w-full mx-auto">
          {toast && (
            <div
              className={`mb-4 px-4 py-2.5 rounded-lg border text-xs flex items-center justify-between ${
                toast.isError
                  ? 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
                  : 'bg-sky-50 dark:bg-sky-500/10 border-sky-200 dark:border-sky-500/30 text-sky-800 dark:text-sky-200'
              }`}
            >
              <span>{toast.text}</span>
              <button
                type="button"
                onClick={() => setToast(null)}
                className="text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white ml-4"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {activeTab === 'releases' && (
            <>
              <ReleasesFeedView
                genres={genres}
                selectedGenre={selectedGenre}
                onSelectGenre={setSelectedGenre}
                onlyAudio={onlyAudio}
                onSelectOnlyAudio={setOnlyAudio}
                searchQuery={searchQuery}
                onSearchQueryChange={setSearchQuery}
                feedLoading={feedLoading}
                feedError={feedError}
                filteredReleases={filteredReleases}
                visibleCount={visibleCount}
                onShowMore={() => setVisibleCount((c) => c + 25)}
                feedUpdatedAt={feedUpdatedAt}
                selectedId={selectedId}
                history={history}
                historyLoaded={historyLoaded}
                pollDispatching={pollDispatching}
                onRetryFeed={() => void loadFeed(selectedGenre, onlyAudio, true)}
                onDispatchPoll={() => void handleDispatchPollFromFeed()}
                onInspectItem={(item) => void handleInspectUrl(item.url, item.id, item)}
                onQuickPublish={(item, e) => void handleQuickPublish(item, e)}
              />

              {inspectorOpen && (
                <div
                  className="fixed inset-0 z-40 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm overflow-hidden overscroll-none"
                  role="dialog"
                  aria-modal="true"
                  onClick={() => setInspectorOpen(false)}
                >
                  <div
                    className="w-full max-w-2xl max-h-[90vh] flex flex-col rounded-xl shadow-2xl overflow-hidden"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <ReleaseInspector
                      details={inspectedDetails}
                      loading={inspectLoading}
                      error={inspectError}
                      requestedUrl={requestedUrl || urlInput.trim() || undefined}
                      published={
                        historyLoaded
                          ? Boolean(inspectedDetails && history.some((h) => h.tracklistId === inspectedDetails.id))
                          : inspectedPublished
                      }
                      publishedRecord={
                        inspectedDetails
                          ? history.find((h) => h.tracklistId === inspectedDetails.id)
                          : undefined
                      }
                      settings={settings}
                      telegramConfigured={telegramConfig.configured}
                      onStartJob={handleStartJobFromInspector}
                      onImportHtml={handleImportHtml}
                      onOpenEditPublished={(record, details) => {
                        setInspectorOpen(false);
                        setEditingPost({ record, details });
                      }}
                      onOpenSettings={() => {
                        setInspectorOpen(false);
                        setActiveTab('settings');
                      }}
                      onClose={() => setInspectorOpen(false)}
                    />
                  </div>
                </div>
              )}
            </>
          )}

          {activeTab === 'jobs' && (
            <JobsView
              jobs={jobs}
              queueStats={queueStats}
              onRefresh={() => {
                void fetchJobs()
                  .then((res) => {
                    setJobs(res.jobs);
                    setQueueStats(res.queueStats);
                  })
                  .catch(() => {});
              }}
              onRetryJob={async (job) => {
                const res = await retryJob(job.id);
                setJobs((prev) => [res.job, ...prev.filter((j) => j.id !== res.job.id)]);
                setQueueStats(res.queueStats);
                showToast(`Задача #${res.job.queueOrder ?? ''} возвращена в очередь`);
              }}
              onSubmitJobDetails={async (job, details) => {
                const res = await submitJobDetails(job.id, details);
                setJobs((prev) => [res.job, ...prev.filter((j) => j.id !== res.job.id)]);
                setQueueStats(res.queueStats);
                showToast(
                  `Задача #${res.job.queueOrder ?? ''} готова к загрузке (${res.trackCount} треков, очередь продолжена)`,
                );
              }}
              onDeleteJob={async (jobId) => {
                const res = await deleteJob(jobId);
                setJobs(res.jobs);
              }}
              onClearFinished={async () => {
                const res = await clearFinishedJobsApi();
                setJobs(res.jobs);
              }}
              onGoToReleases={() => setActiveTab('releases')}
            />
          )}

          {activeTab === 'history' && (
            <HistoryView
              history={history}
              onEditPost={(record, initialPlacement) => setEditingPost({ record, initialPlacement })}
              onExtractToCaption={async (record) => {
                try {
                  const res = await extractTracklistToAudioCaption(record.tracklistId);
                  setHistory(res.history);
                  setHistoryLoaded(true);
                  const delInfo =
                    res.deletedCommentCount && res.deletedCommentCount > 0
                      ? ` (удалено старых комментариев: ${res.deletedCommentCount})`
                      : '';
                  showToast(`Треклист успешно перенесён в аннотацию к аудио!${delInfo}`);
                } catch (err) {
                  const msg = err instanceof Error ? err.message : 'Не удалось перенести треклист в аннотацию';
                  setEditingPost({ record, initialPlacement: 'audio_caption' });
                  showToast(msg, true);
                }
              }}
              onDelete={async (tracklistId, deleteFromTelegram = false) => {
                const res = await deleteHistoryRecord(tracklistId, deleteFromTelegram);
                setHistory(res.history);
                setHistoryLoaded(true);
                if (res.jobs) setJobs(res.jobs);
                setReleases((prev) =>
                  prev.map((r) => (r.id === tracklistId ? { ...r, published: false } : r)),
                );
                if (inspectedDetails?.id === tracklistId) setInspectedPublished(false);
                if (deleteFromTelegram) {
                  if (res.telegramWarning) {
                    showToast(res.telegramWarning);
                  } else if (res.deletedTelegramCount && res.deletedTelegramCount > 0) {
                    showToast(`Запись удалена (удалено сообщений в Telegram: ${res.deletedTelegramCount})`);
                  } else {
                    showToast('Запись удалена из истории');
                  }
                } else {
                  showToast('Запись удалена из истории');
                }
              }}
              onClearAll={async () => {
                const res = await clearHistoryApi();
                setHistory(res.history);
                setHistoryLoaded(true);
                if (res.jobs) setJobs(res.jobs);
                setReleases((prev) => prev.map((r) => ({ ...r, published: false })));
                setInspectedPublished(false);
                showToast('История публикаций очищена');
              }}
              onGoToReleases={() => setActiveTab('releases')}
            />
          )}

          {activeTab === 'settings' && (
            <SettingsView
              settings={settings}
              pipelineRuntime={pipelineRuntime}
              genres={genres}
              telegramConfig={telegramConfig}
              youtubeCookiesStatus={youtubeCookiesStatus}
              mixcloudCookiesStatus={mixcloudCookiesStatus}
              autoPollStatus={autoPollStatus}
              onSaveTelegram={async (payload) => {
                const res = await saveAndVerifyTelegramConfig(payload);
                setTelegramConfig(res.config);
                return res.verified;
              }}
              onWebhookUpdated={(cfg) => setTelegramConfig(cfg)}
              onSaveYouTubeCookies={async (content) => {
                const res = await saveYouTubeCookies(content);
                setYoutubeCookiesStatus(res.cookies);
                return res.cookies;
              }}
              onDeleteYouTubeCookies={async () => {
                const res = await deleteYouTubeCookies();
                setYoutubeCookiesStatus(res.cookies);
                return res.cookies;
              }}
              onSaveMixcloudCookies={async (content) => {
                const res = await saveMixcloudCookies(content);
                setMixcloudCookiesStatus(res.cookies);
                return res.cookies;
              }}
              onDeleteMixcloudCookies={async () => {
                const res = await deleteMixcloudCookies();
                setMixcloudCookiesStatus(res.cookies);
                return res.cookies;
              }}
              onSaveSettings={async (patch) => {
                const res = await saveSettings(patch);
                setSettings(res.settings);
                if (res.pipelineRuntime) setPipelineRuntime(res.pipelineRuntime);
              }}
              onTriggerPollNow={async () => {
                const res = await triggerAutoPollNow();
                setAutoPollStatus({ lastPollAt: res.lastPollAt, lastPollResult: res.lastPollResult });
              }}
              onLogout={handleLogout}
            />
          )}
        </main>
      </div>

      {editingPost && (
        <EditPublishedPostModal
          record={editingPost.record}
          initialDetails={editingPost.details}
          initialPlacement={editingPost.initialPlacement}
          settings={settings}
          onClose={() => setEditingPost(null)}
          onUpdated={(updatedHistory) => {
            setHistory(updatedHistory);
            showToast('Изменения сохранены — пост в Telegram обновлён');
          }}
        />
      )}
    </div>
  );
}
