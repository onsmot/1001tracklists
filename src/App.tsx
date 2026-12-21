import {
  Check,
  History,
  Link2,
  ListMusic,
  Lock,
  Menu,
  Moon,
  Radio,
  RefreshCw,
  Send,
  Settings,
  Sun,
  X,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  AppSettings,
  AudioFormat,
  AuthStatus,
  GenreOption,
  MixcloudCookiesStatus,
  PipelineRuntimeInfo,
  PublishedRecord,
  PublishJob,
  PublishMode,
  QueueStats,
  TelegramConfigStatus,
  TracklistDetails,
  TracklistSummary,
  YouTubeCookiesStatus,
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
  loginAdmin,
  logoutAdmin,
  onAuthFailure,
  retryJob,
  saveAndVerifyTelegramConfig,
  saveMixcloudCookies,
  saveSettings,
  saveYouTubeCookies,
  setupAdminPassword,
  triggerAutoPollNow,
} from './api.ts';
import { ArtworkImage } from './components/ArtworkImage.tsx';
import { EditPublishedPostModal } from './components/EditPublishedPostModal.tsx';
import { HistoryView } from './components/HistoryView.tsx';
import { JobsView } from './components/JobsView.tsx';
import { ReleaseInspector } from './components/ReleaseInspector.tsx';
import { SettingsView } from './components/SettingsView.tsx';
import { useLockBodyScroll } from './utils/useLockBodyScroll.ts';

type NavTab = 'releases' | 'jobs' | 'history' | 'settings';
type ThemeMode = 'dark' | 'light';

const THEME_STORAGE_KEY = 'setcast-theme';

const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof Radio }> = [
  { id: 'releases', label: 'Новые релизы', icon: Radio },
  { id: 'jobs', label: 'Очередь и загрузка', icon: ListMusic },
  { id: 'history', label: 'История канала', icon: History },
  { id: 'settings', label: 'Настройки', icon: Settings },
];

const DEFAULT_SETTINGS: AppSettings = {
  audioFormat: 'mp3',
  publishMode: 'photo_then_audio',
  splitLongSets: false,
  autoPollEnabled: true,
  autoPollIntervalMinutes: 30,
  collectorMaxEnqueue: 100,
  enrichMode: '',
  enrichIntervalMinutes: 30,
  enrichMaxPerRun: 10,
  enrichRateLimitCooldownMinutes: 15,
  trackedEnabled: true,
  trackedIntervalMinutes: 20,
  trackedMinAgeHours: 6,
  trackedMaxPerRun: 3,
  autoPublishGenres: [],
  includeGenresHashtags: true,
  includeSourceLink: true,
  customFooter: '',
  executionBackend: 'vps',
};

const PLATFORM_SHORT_LABEL: Record<string, string> = {
  soundcloud: 'SoundCloud',
  apple: 'Apple Podcasts',
  youtube: 'YouTube',
  hearthis: 'HearThis',
  mixcloud: 'Mixcloud',
  bbc: 'BBC Sounds',
  spotify: 'Spotify',
  direct: 'Audio',
};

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
  const [authPassword, setAuthPassword] = useState('');
  const [authPasswordConfirm, setAuthPasswordConfirm] = useState('');
  const [authSubmitting, setAuthSubmitting] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore storage errors
    }
  }, [theme]);

  useEffect(() => {
    onAuthFailure(() => {
      setAuthenticated(false);
    });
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
      const data = await fetchTracklists({
        genre,
        onlyAudio: audioFilter,
        forceRefresh,
      });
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
      if (boot.pipelineRuntime) {
        setPipelineRuntime(boot.pipelineRuntime);
      }
      setAutoPollStatus({
        lastPollAt: boot.autoPollState?.lastPollAt || null,
        lastPollResult: boot.autoPollState?.lastPollResult || null,
      });
      if (boot.telegramMeta) {
        setTelegramConfig(boot.telegramMeta);
      }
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
    fetchGenres()
      .then((res) => setGenres(res.genres))
      .catch(() => {});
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
    if (!authenticated) return;
    if (activeTab === 'history') {
      fetchHistory()
        .then((res) => {
          setHistory(res.history);
          setHistoryLoaded(true);
        })
        .catch(() => {});
    }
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
      if (e.key === 'Escape') {
        setInspectorOpen(false);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [inspectorOpen]);

  const handleAuthSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError(null);
    if (!authPassword.trim()) return;
    if (authStatus?.needsSetup) {
      if (authPassword.length < 8) {
        setAuthError('Пароль должен содержать минимум 8 символов.');
        return;
      }
      if (authPassword !== authPasswordConfirm) {
        setAuthError('Пароли не совпадают.');
        return;
      }
    }
    setAuthSubmitting(true);
    try {
      if (authStatus?.needsSetup) {
        await setupAdminPassword(authPassword);
        setAuthStatus({ configured: true, needsSetup: false, mode: 'password' });
      } else {
        await loginAdmin(authPassword);
      }
      setAuthPassword('');
      setAuthPasswordConfirm('');
      setAuthenticated(true);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : 'Ошибка входа');
    } finally {
      setAuthSubmitting(false);
    }
  };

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

  const handleDirectUrlSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!urlInput.trim()) return;
    void handleInspectUrl(urlInput.trim());
  };

  const handleImportHtml = useCallback(
    async (html: string, urlHint?: string) => {
      const res = await importTracklistHtml(html, urlHint);
      setInspectError(null);
      setInspectedDetails(res.details);
      setInspectedPublished(history.some((h) => h.tracklistId === res.details.id));
      setSelectedId(res.details.id);
      const cueCount = res.details.tracks.filter((t) => Boolean(t.cueFormatted)).length;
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
      setAutoPollStatus({
        lastPollAt: res.lastPollAt,
        lastPollResult: res.lastPollResult,
      });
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
      (r) =>
        r.title.toLowerCase().includes(q) ||
        r.genres.toLowerCase().includes(q),
    );
  }, [releases, searchQuery]);

  const activeJobsCount = useMemo(
    () => jobs.filter((j) => j.status !== 'completed' && j.status !== 'failed').length,
    [jobs],
  );

  const tabTitle: Record<NavTab, string> = {
    releases: 'Новые релизы',
    jobs: 'Очередь и загрузка',
    history: 'История канала',
    settings: 'Настройки',
  };

  // Auth Gate Screen
  if (!authenticated) {
    const isSetup = authStatus?.needsSetup === true;
    return (
      <div className="min-h-screen bg-[#F8FAFC] dark:bg-[#0B0E14] text-slate-900 dark:text-slate-100 flex items-center justify-center p-4">
        <form
          onSubmit={(e) => void handleAuthSubmit(e)}
          className="w-full max-w-sm bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-5 shadow-lg"
        >
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-lg bg-sky-500/15 text-sky-600 dark:text-sky-400 flex items-center justify-center shrink-0">
              <Lock className="w-5 h-5" />
            </div>
            <div>
              <h1 className="text-lg font-bold tracking-tight font-display">SetCast</h1>
              <p className="text-xs text-slate-500 dark:text-slate-400">
                {isSetup ? 'Создайте пароль администратора (один раз)' : 'Вход в панель управления VPS'}
              </p>
            </div>
          </div>

          <div className="space-y-3">
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
                {isSetup ? 'Новый пароль (мин. 8 символов)' : 'Пароль администратора'}
              </label>
              <input
                type="password"
                autoFocus
                required
                value={authPassword}
                onChange={(e) => setAuthPassword(e.target.value)}
                placeholder={isSetup ? 'Введите надёжный пароль' : 'ADMIN_SECRET или пароль'}
                className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
              />
            </div>

            {isSetup && (
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
                  Подтвердите пароль
                </label>
                <input
                  type="password"
                  required
                  value={authPasswordConfirm}
                  onChange={(e) => setAuthPasswordConfirm(e.target.value)}
                  placeholder="Повторите пароль"
                  className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
                />
              </div>
            )}
          </div>

          {authError && (
            <div className="text-xs px-3 py-2 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300">
              {authError}
            </div>
          )}

          <button
            type="submit"
            disabled={authSubmitting || !authStatus}
            className="w-full h-10 rounded-lg text-sm font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
          >
            {authSubmitting
              ? 'Проверка...'
              : isSetup
                ? 'Сохранить и войти'
                : 'Войти'}
          </button>
        </form>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-[#F8FAFC] dark:bg-[#0B0E14] text-slate-900 dark:text-slate-100 flex transition-colors duration-150">
      {/* Desktop Sidebar */}
      <aside className="hidden lg:flex lg:flex-col w-64 shrink-0 border-r border-slate-200 dark:border-white/10 bg-white dark:bg-[#0F131C]">
        <div className="h-16 px-6 flex items-center border-b border-slate-200 dark:border-white/10">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              setActiveTab('releases');
            }}
            className="text-xl font-bold tracking-tight text-slate-900 dark:text-white whitespace-nowrap shrink-0 font-display"
          >
            SetCast
          </a>
        </div>

        <nav className="flex-1 p-3 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const isActive = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setActiveTab(item.id)}
                className={`w-full flex items-center justify-between px-3 py-2.5 rounded-lg text-sm font-medium transition-colors whitespace-nowrap ${
                  isActive
                    ? 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-white/5'
                }`}
              >
                <span className="flex items-center gap-2.5">
                  <Icon className="w-4 h-4 shrink-0" />
                  {item.label}
                </span>
                {item.id === 'jobs' && activeJobsCount > 0 && (
                  <span className="font-mono tabular-nums text-xs text-sky-600 dark:text-sky-400">
                    {activeJobsCount}
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="p-4 border-t border-slate-200 dark:border-white/10 space-y-3 text-xs">
          <div className="space-y-2">
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Telegram-бот</span>
              <span
                className={
                  telegramConfig.connectionError
                    ? 'text-red-600 dark:text-red-400'
                    : telegramConfig.configured
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-amber-600 dark:text-amber-400'
                }
                title={telegramConfig.connectionError || telegramConfig.channelTitle || ''}
              >
                {telegramConfig.connectionError
                  ? 'Ошибка канала'
                  : telegramConfig.botUsername
                    ? `@${telegramConfig.botUsername}`
                    : telegramConfig.configured
                      ? 'Настроен'
                      : 'Не задан'}
              </span>
            </div>
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Автомониторинг</span>
              <span className={settings.autoPollEnabled ? 'text-sky-600 dark:text-sky-400' : 'text-slate-400 dark:text-slate-500'}>
                {settings.autoPollEnabled ? `Раз в ${settings.autoPollIntervalMinutes} мин` : 'Выключен'}
              </span>
            </div>
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Опубликовано</span>
              <span className="font-mono tabular-nums text-slate-900 dark:text-slate-200">{history.length}</span>
            </div>
          </div>

          <div className="pt-3 border-t border-slate-200 dark:border-white/10">
            <div
              role="group"
              aria-label="Выбор темы интерфейса"
              className="grid grid-cols-2 gap-1 p-1 bg-slate-100 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg"
            >
              <button
                type="button"
                onClick={() => setTheme('light')}
                aria-pressed={theme === 'light'}
                className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
                  theme === 'light'
                    ? 'bg-white text-slate-900 shadow-xs'
                    : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <Sun className="w-3.5 h-3.5 shrink-0" />
                Светлая
              </button>
              <button
                type="button"
                onClick={() => setTheme('dark')}
                aria-pressed={theme === 'dark'}
                className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
                  theme === 'dark'
                    ? 'bg-[#1A2130] text-slate-100'
                    : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                }`}
              >
                <Moon className="w-3.5 h-3.5 shrink-0" />
                Тёмная
              </button>
            </div>
          </div>
        </div>
      </aside>

      {/* Mobile Drawer */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-50 lg:hidden flex">
          <div
            className="fixed inset-0 bg-black/40 dark:bg-black/70"
            onClick={() => setMobileMenuOpen(false)}
          />
          <aside className="relative w-64 max-w-[80vw] bg-white dark:bg-[#0F131C] border-r border-slate-200 dark:border-white/10 flex flex-col z-10">
            <div className="h-16 px-5 flex items-center justify-between border-b border-slate-200 dark:border-white/10">
              <span className="text-xl font-bold tracking-tight text-slate-900 dark:text-white font-display">
                SetCast
              </span>
              <button
                type="button"
                onClick={() => setMobileMenuOpen(false)}
                className="p-1.5 text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white"
              >
                <X className="w-5 h-5" />
              </button>
            </div>
            <nav className="flex-1 p-3 space-y-1">
              {NAV_ITEMS.map((item) => {
                const Icon = item.icon;
                const isActive = activeTab === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      setActiveTab(item.id);
                      setMobileMenuOpen(false);
                    }}
                    className={`w-full flex items-center gap-2.5 px-3 py-2.5 rounded-lg text-sm font-medium ${
                      isActive
                        ? 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100'
                    }`}
                  >
                    <Icon className="w-4 h-4" />
                    {item.label}
                  </button>
                );
              })}
            </nav>
            <div className="p-4 border-t border-slate-200 dark:border-white/10">
              <div
                role="group"
                aria-label="Выбор темы интерфейса"
                className="grid grid-cols-2 gap-1 p-1 bg-slate-100 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg"
              >
                <button
                  type="button"
                  onClick={() => setTheme('light')}
                  aria-pressed={theme === 'light'}
                  className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
                    theme === 'light'
                      ? 'bg-white text-slate-900 shadow-xs'
                      : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  <Sun className="w-3.5 h-3.5 shrink-0" />
                  Светлая
                </button>
                <button
                  type="button"
                  onClick={() => setTheme('dark')}
                  aria-pressed={theme === 'dark'}
                  className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
                    theme === 'dark'
                      ? 'bg-[#1A2130] text-slate-100'
                      : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                  }`}
                >
                  <Moon className="w-3.5 h-3.5 shrink-0" />
                  Тёмная
                </button>
              </div>
            </div>
          </aside>
        </div>
      )}

      {/* Main Column */}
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
              <h1 className="font-semibold text-slate-900 dark:text-slate-100 truncate">{tabTitle[activeTab]}</h1>
            </div>
          </div>

          <form
            onSubmit={handleDirectUrlSubmit}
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
            <div className="space-y-4">
              <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-2.5">
                  <select
                    value={selectedGenre}
                    onChange={(e) => setSelectedGenre(e.target.value)}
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
                      onClick={() => setOnlyAudio(true)}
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
                      onClick={() => setOnlyAudio(false)}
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
                    onChange={(e) => setSearchQuery(e.target.value)}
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
                      onClick={() => void loadFeed(selectedGenre, onlyAudio, true)}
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
                      onClick={() => void handleDispatchPollFromFeed()}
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
                          onClick={() => void handleInspectUrl(item.url, item.id, item)}
                          role="button"
                          tabIndex={0}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault();
                              void handleInspectUrl(item.url, item.id, item);
                            }
                          }}
                          className={`p-4 flex items-center gap-3.5 cursor-pointer transition-colors ${
                            isSelected ? 'bg-sky-50 dark:bg-sky-500/10' : 'hover:bg-slate-50 dark:hover:bg-white/[0.025]'
                          }`}
                        >
                          <ArtworkImage
                            src={item.artworkUrl}
                            alt={item.title}
                            className="w-14 h-14"
                          />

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
                            onClick={(e) => void handleQuickPublish(item, e)}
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
                          onClick={() => setVisibleCount((c) => c + 25)}
                          className="px-3 py-1.5 rounded-md bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 hover:bg-slate-100 dark:hover:bg-white/5 text-slate-700 dark:text-slate-200 transition-colors"
                        >
                          Показать ещё ({Math.min(25, filteredReleases.length - visibleCount)})
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={pollDispatching}
                        onClick={() => void handleDispatchPollFromFeed()}
                        className="px-3 py-1.5 rounded-md bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 hover:bg-slate-100 dark:hover:bg-white/5 disabled:opacity-50 text-slate-700 dark:text-slate-200 transition-colors"
                      >
                        {pollDispatching ? 'Запуск...' : 'Автопроверка в очередь'}
                      </button>
                    </div>
                  </div>
                )}
              </div>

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
            </div>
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
                if (res.jobs) {
                  setJobs(res.jobs);
                }
                setReleases((prev) =>
                  prev.map((r) => (r.id === tracklistId ? { ...r, published: false } : r)),
                );
                if (inspectedDetails?.id === tracklistId) {
                  setInspectedPublished(false);
                }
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
                if (res.jobs) {
                  setJobs(res.jobs);
                }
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
                if (res.pipelineRuntime) {
                  setPipelineRuntime(res.pipelineRuntime);
                }
              }}
              onTriggerPollNow={async () => {
                const res = await triggerAutoPollNow();
                setAutoPollStatus({
                  lastPollAt: res.lastPollAt,
                  lastPollResult: res.lastPollResult,
                });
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
