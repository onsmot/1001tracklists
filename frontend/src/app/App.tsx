import { Link2, Menu, RefreshCw, X } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import type {
  AudioFormat,
  AuthStatus,
  PublishedRecord,
  PublishMode,
  TracklistDetails,
  TracklistSummary,
} from '../../../contracts/types.ts';
import { createJob, fetchAuthStatus, logoutAdmin, onAuthFailure } from '../shared/api/index.ts';
import { AuthGate } from './AuthGate.tsx';
import { EditPublishedPostModal } from '../features/history/EditPublishedPostModal.tsx';
import { HistoryView } from '../features/history/HistoryView.tsx';
import { JobsView } from '../features/queue/JobsView.tsx';
import { ReleaseInspector } from '../features/inspector/ReleaseInspector.tsx';
import { ReleasesFeedView } from '../features/feed/ReleasesFeedView.tsx';
import { SettingsView } from '../features/settings/SettingsView.tsx';
import { SidebarNav, TAB_TITLES, type NavTab, type ThemeMode } from './SidebarNav.tsx';
import { useFeed } from '../features/feed/useFeed.ts';
import { useInspector } from '../features/inspector/useInspector.ts';
import { useToast } from '../shared/hooks/useToast.ts';
import { useWorkspaceData } from './useWorkspaceData.ts';
import { useLockBodyScroll } from '../shared/utils/useLockBodyScroll.ts';

const THEME_STORAGE_KEY = 'setcast-theme';

export default function App() {
  const [activeTab, setActiveTab] = useState<NavTab>('releases');
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [pollDispatching, setPollDispatching] = useState(false);
  const [theme, setTheme] = useState<ThemeMode>(() => {
    if (typeof window !== 'undefined' && window.localStorage.getItem(THEME_STORAGE_KEY) === 'light') {
      return 'light';
    }
    return 'dark';
  });
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [authenticated, setAuthenticated] = useState(false);
  const [editingPost, setEditingPost] = useState<{
    record: PublishedRecord;
    details?: TracklistDetails | null;
    initialPlacement?: 'audio_caption' | 'messages';
  } | null>(null);

  const { toast, showToast, clearToast } = useToast();
  const feed = useFeed(authenticated);
  const workspace = useWorkspaceData(authenticated, activeTab);
  const activateReleasesTab = useCallback(() => setActiveTab('releases'), []);
  const inspector = useInspector({
    history: workspace.history,
    onDetailsLoaded: feed.patchReleaseFromDetails,
    onActivateReleasesTab: activateReleasesTab,
    showToast,
  });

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

  useLockBodyScroll(inspector.inspectorOpen || Boolean(editingPost) || mobileMenuOpen);

  const handleLogout = async () => {
    await logoutAdmin();
    setAuthenticated(false);
    workspace.resetWorkspaceData();
    feed.resetReleases();
  };

  const handleDispatchPollFromFeed = useCallback(async () => {
    setPollDispatching(true);
    try {
      await workspace.triggerPollAction();
      showToast('Проверка новых релизов запущена в фоне на VPS');
      setTimeout(() => {
        void feed.loadFeed(feed.selectedGenre, feed.onlyAudio, false);
        void workspace.refreshSidebarData();
      }, 3000);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Не удалось запустить проверку', true);
    } finally {
      setPollDispatching(false);
    }
  }, [feed, showToast, workspace]);

  const handleStartJobFromInspector = async (params: {
    format: AudioFormat;
    publishMode: PublishMode;
    sendToTelegram: boolean;
    customAudioUrl?: string;
    customArtworkUrl?: string;
  }) => {
    if (!inspector.inspectedDetails) return;
    try {
      const res = await createJob({
        tracklistId: inspector.inspectedDetails.id,
        tracklistUrl: inspector.inspectedDetails.url,
        title: inspector.inspectedDetails.title,
        performer: inspector.inspectedDetails.performer,
        artworkUrl: params.customArtworkUrl || inspector.inspectedDetails.artworkUrl,
        format: params.format,
        publishMode: params.publishMode,
        sendToTelegram: params.sendToTelegram,
        customAudioUrl: params.customAudioUrl,
        customArtworkUrl: params.customArtworkUrl,
      });
      workspace.upsertJob(res.job, res.queueStats);
      showToast(`Добавлено в очередь (#${res.job.queueOrder ?? ''})`);
      inspector.closeInspector();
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
        format: workspace.settings.audioFormat,
        publishMode: workspace.settings.publishMode,
        sendToTelegram: true,
      });
      workspace.upsertJob(res.job, res.queueStats);
      showToast(`«${item.title}» добавлен в очередь (#${res.job.queueOrder ?? ''})`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Ошибка постановки в очередь', true);
    }
  };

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
        activeJobsCount={workspace.activeJobsCount}
        historyCount={workspace.history.length}
        telegramConfig={workspace.telegramConfig}
        settings={workspace.settings}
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
              if (inspector.urlInput.trim()) void inspector.handleInspectUrl(inspector.urlInput.trim());
            }}
            className="hidden md:flex items-center gap-2 flex-1 max-w-md"
          >
            <div className="relative flex-1">
              <Link2 className="w-4 h-4 text-slate-400 dark:text-slate-500 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="url"
                value={inspector.urlInput}
                onChange={(e) => inspector.setUrlInput(e.target.value)}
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
              void feed.loadFeed(feed.selectedGenre, feed.onlyAudio, true);
              void workspace.refreshSidebarData();
            }}
            className="h-9 px-4 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white inline-flex items-center gap-2 transition-colors whitespace-nowrap shrink-0"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${feed.feedLoading ? 'animate-spin' : ''}`} />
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
                onClick={clearToast}
                className="text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white ml-4"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          )}

          {activeTab === 'releases' && (
            <>
              <ReleasesFeedView
                genres={feed.genres}
                selectedGenre={feed.selectedGenre}
                onSelectGenre={feed.setSelectedGenre}
                onlyAudio={feed.onlyAudio}
                onSelectOnlyAudio={feed.setOnlyAudio}
                searchQuery={feed.searchQuery}
                onSearchQueryChange={feed.setSearchQuery}
                feedLoading={feed.feedLoading}
                feedError={feed.feedError}
                filteredReleases={feed.filteredReleases}
                visibleCount={feed.visibleCount}
                onShowMore={feed.showMore}
                feedUpdatedAt={feed.feedUpdatedAt}
                selectedId={inspector.selectedId}
                history={workspace.history}
                historyLoaded={workspace.historyLoaded}
                pollDispatching={pollDispatching}
                onRetryFeed={() => void feed.loadFeed(feed.selectedGenre, feed.onlyAudio, true)}
                onDispatchPoll={() => void handleDispatchPollFromFeed()}
                onInspectItem={(item) => void inspector.handleInspectUrl(item.url, item.id, item)}
                onQuickPublish={(item, e) => void handleQuickPublish(item, e)}
              />

              {inspector.inspectorOpen && (
                <div
                  className="fixed inset-0 z-40 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm overflow-hidden overscroll-none"
                  role="dialog"
                  aria-modal="true"
                  onClick={inspector.closeInspector}
                >
                  <div
                    className="w-full max-w-2xl max-h-[90vh] flex flex-col rounded-xl shadow-2xl overflow-hidden"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <ReleaseInspector
                      details={inspector.inspectedDetails}
                      loading={inspector.inspectLoading}
                      error={inspector.inspectError}
                      requestedUrl={inspector.requestedUrl || inspector.urlInput.trim() || undefined}
                      published={
                        workspace.historyLoaded
                          ? Boolean(
                              inspector.inspectedDetails &&
                                workspace.history.some((h) => h.tracklistId === inspector.inspectedDetails?.id),
                            )
                          : inspector.inspectedPublished
                      }
                      publishedRecord={
                        inspector.inspectedDetails
                          ? workspace.history.find((h) => h.tracklistId === inspector.inspectedDetails?.id)
                          : undefined
                      }
                      settings={workspace.settings}
                      telegramConfigured={workspace.telegramConfig.configured}
                      onStartJob={handleStartJobFromInspector}
                      onImportHtml={inspector.handleImportHtml}
                      onOpenEditPublished={(record, details) => {
                        inspector.closeInspector();
                        setEditingPost({ record, details });
                      }}
                      onOpenSettings={() => {
                        inspector.closeInspector();
                        setActiveTab('settings');
                      }}
                      onClose={inspector.closeInspector}
                    />
                  </div>
                </div>
              )}
            </>
          )}

          {activeTab === 'jobs' && (
            <JobsView
              jobs={workspace.jobs}
              queueStats={workspace.queueStats}
              onRefresh={workspace.refreshJobs}
              onRetryJob={async (job) => {
                const res = await workspace.retryJobAction(job.id);
                showToast(`Задача #${res.job.queueOrder ?? ''} возвращена в очередь`);
              }}
              onSubmitJobDetails={async (job, details) => {
                const res = await workspace.submitJobDetailsAction(job.id, details);
                showToast(
                  `Задача #${res.job.queueOrder ?? ''} готова к загрузке (${res.trackCount} треков, очередь продолжена)`,
                );
              }}
              onDeleteJob={workspace.deleteJobAction}
              onClearFinished={workspace.clearFinishedJobsAction}
              onGoToReleases={() => setActiveTab('releases')}
            />
          )}

          {activeTab === 'history' && (
            <HistoryView
              history={workspace.history}
              onEditPost={(record, initialPlacement) => setEditingPost({ record, initialPlacement })}
              onExtractToCaption={async (record) => {
                try {
                  const res = await workspace.extractToCaptionAction(record.tracklistId);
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
              onMoveToComments={async (record) => {
                try {
                  await workspace.moveToCommentsAction(record.tracklistId);
                  showToast('Треклист перенесён в комментарии к посту!');
                } catch (err) {
                  const msg = err instanceof Error ? err.message : 'Не удалось перенести треклист в комментарии';
                  setEditingPost({ record, initialPlacement: 'messages' });
                  showToast(msg, true);
                }
              }}
              onDelete={async (tracklistId, deleteFromTelegram = false) => {
                const res = await workspace.deleteHistoryAction(tracklistId, deleteFromTelegram);
                feed.markReleasePublished(tracklistId, false);
                if (inspector.inspectedDetails?.id === tracklistId) inspector.setInspectedPublished(false);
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
                await workspace.clearHistoryAction();
                feed.markReleasePublished('all', false);
                inspector.setInspectedPublished(false);
                showToast('История публикаций очищена');
              }}
              onGoToReleases={() => setActiveTab('releases')}
            />
          )}

          {activeTab === 'settings' && (
            <SettingsView
              settings={workspace.settings}
              pipelineRuntime={workspace.pipelineRuntime}
              genres={feed.genres}
              telegramConfig={workspace.telegramConfig}
              youtubeCookiesStatus={workspace.youtubeCookiesStatus}
              mixcloudCookiesStatus={workspace.mixcloudCookiesStatus}
              autoPollStatus={workspace.autoPollStatus}
              onSaveTelegram={workspace.saveTelegramAction}
              onWebhookUpdated={workspace.setTelegramConfig}
              onSaveYouTubeCookies={workspace.saveYouTubeCookiesAction}
              onDeleteYouTubeCookies={workspace.deleteYouTubeCookiesAction}
              onSaveMixcloudCookies={workspace.saveMixcloudCookiesAction}
              onDeleteMixcloudCookies={workspace.deleteMixcloudCookiesAction}
              onSaveSettings={workspace.saveSettingsAction}
              onTriggerPollNow={async () => {
                await workspace.triggerPollAction();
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
          settings={workspace.settings}
          onClose={() => setEditingPost(null)}
          onUpdated={(updatedHistory) => {
            workspace.setHistory(updatedHistory);
            showToast('Изменения сохранены — пост в Telegram обновлён');
          }}
        />
      )}
    </div>
  );
}
