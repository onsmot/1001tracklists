import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Database,
  FileKey2,
  LogOut,
  Play,
  RefreshCw,
  Save,
  Send,
  Trash2,
  Upload,
  Webhook,
} from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchVpsHealth, setupTelegramWebhook } from '../api.ts';
import type {
  AppSettings,
  AudioFormat,
  EnrichMode,
  GenreOption,
  MixcloudCookiesStatus,
  PipelineRuntimeInfo,
  PublishMode,
  TelegramConfigStatus,
  VpsHealthReport,
  YouTubeCookiesStatus,
} from '../../shared/types.ts';

interface SettingsViewProps {
  settings: AppSettings;
  pipelineRuntime?: PipelineRuntimeInfo | null;
  genres: GenreOption[];
  telegramConfig: TelegramConfigStatus;
  youtubeCookiesStatus: YouTubeCookiesStatus;
  mixcloudCookiesStatus: MixcloudCookiesStatus;
  autoPollStatus: {
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  };
  onSaveTelegram: (payload: { channelId: string }) => Promise<{
    botUsername: string;
    channelTitle: string;
  }>;
  onWebhookUpdated: (cfg: TelegramConfigStatus) => void;
  onSaveYouTubeCookies: (content: string) => Promise<YouTubeCookiesStatus>;
  onDeleteYouTubeCookies: () => Promise<YouTubeCookiesStatus>;
  onSaveMixcloudCookies: (content: string) => Promise<MixcloudCookiesStatus>;
  onDeleteMixcloudCookies: () => Promise<MixcloudCookiesStatus>;
  onSaveSettings: (patch: Partial<AppSettings>) => Promise<void>;
  onTriggerPollNow: () => Promise<void>;
  onLogout: () => Promise<void>;
}

export function SettingsView({
  settings,
  pipelineRuntime,
  genres,
  telegramConfig,
  youtubeCookiesStatus,
  mixcloudCookiesStatus,
  autoPollStatus,
  onSaveTelegram,
  onWebhookUpdated,
  onSaveYouTubeCookies,
  onDeleteYouTubeCookies,
  onSaveMixcloudCookies,
  onDeleteMixcloudCookies,
  onSaveSettings,
  onTriggerPollNow,
  onLogout,
}: SettingsViewProps) {
  const [channelId, setChannelId] = useState(telegramConfig.channelId || '');
  const [tgSaving, setTgSaving] = useState(false);
  const [tgMessage, setTgMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const [webhookUrlInput, setWebhookUrlInput] = useState('');
  const [webhookSaving, setWebhookSaving] = useState(false);
  const [webhookMessage, setWebhookMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const [cookiesInput, setCookiesInput] = useState('');
  const [cookiesSaving, setCookiesSaving] = useState(false);
  const [cookiesMessage, setCookiesMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const cookiesFileInputRef = useRef<HTMLInputElement | null>(null);

  const [mcCookiesInput, setMcCookiesInput] = useState('');
  const [mcCookiesSaving, setMcCookiesSaving] = useState(false);
  const [mcCookiesMessage, setMcCookiesMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const mcCookiesFileInputRef = useRef<HTMLInputElement | null>(null);

  const [draft, setDraft] = useState<AppSettings>(settings);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [settingsSavedMsg, setSettingsSavedMsg] = useState<string | null>(null);
  const [pollRunning, setPollRunning] = useState(false);
  const [pollFeedback, setPollFeedback] = useState<string | null>(null);

  const [health, setHealth] = useState<VpsHealthReport | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [healthChecking, setHealthChecking] = useState(false);

  const runHealthCheck = useCallback(async () => {
    setHealthChecking(true);
    setHealthError(null);
    try {
      const data = await fetchVpsHealth();
      setHealth(data);
    } catch (err) {
      setHealth(null);
      setHealthError(err instanceof Error ? err.message : 'Сервер недоступен');
    } finally {
      setHealthChecking(false);
    }
  }, []);

  useEffect(() => {
    void runHealthCheck();
  }, [runHealthCheck]);

  useEffect(() => {
    setDraft(settings);
  }, [settings]);

  useEffect(() => {
    if (telegramConfig.channelId) {
      setChannelId((prev) => prev || telegramConfig.channelId);
    }
  }, [telegramConfig.channelId]);

  const handleVerifyTelegram = async (e: React.FormEvent) => {
    e.preventDefault();
    setTgSaving(true);
    setTgMessage(null);
    try {
      const verified = await onSaveTelegram({ channelId: channelId.trim() });
      setTgMessage({
        type: 'ok',
        text: `Подключено: бот @${verified.botUsername} → канал «${verified.channelTitle}»`,
      });
    } catch (err) {
      setTgMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Ошибка проверки Telegram бота',
      });
    } finally {
      setTgSaving(false);
    }
  };

  const handleSetupWebhook = async (e: React.FormEvent) => {
    e.preventDefault();
    setWebhookSaving(true);
    setWebhookMessage(null);
    try {
      const res = await setupTelegramWebhook(webhookUrlInput.trim() || undefined);
      onWebhookUpdated(res.config);
      setWebhookMessage({
        type: 'ok',
        text: `Webhook зарегистрирован: ${res.webhookUrl}`,
      });
    } catch (err) {
      setWebhookMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось зарегистрировать webhook',
      });
    } finally {
      setWebhookSaving(false);
    }
  };

  const handleSaveSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    setSettingsSaving(true);
    setSettingsSavedMsg(null);
    try {
      await onSaveSettings(draft);
      setSettingsSavedMsg('Сохранено в SQLite');
      setTimeout(() => setSettingsSavedMsg(null), 3000);
    } catch (err) {
      setSettingsSavedMsg(err instanceof Error ? err.message : 'Ошибка сохранения');
    } finally {
      setSettingsSaving(false);
    }
  };

  const toggleGenre = (slug: string) => {
    if (!slug) return;
    setDraft((prev) => {
      const exists = prev.autoPublishGenres.includes(slug);
      return {
        ...prev,
        autoPublishGenres: exists
          ? prev.autoPublishGenres.filter((g) => g !== slug)
          : [...prev.autoPublishGenres, slug],
      };
    });
  };

  const handleRunPoll = async () => {
    setPollRunning(true);
    setPollFeedback(null);
    try {
      await onTriggerPollNow();
      setPollFeedback('Проверка свежих релизов запущена в фоне на VPS.');
    } catch (err) {
      setPollFeedback(err instanceof Error ? err.message : 'Ошибка запуска');
    } finally {
      setPollRunning(false);
    }
  };

  const handleCookiesFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setCookiesSaving(true);
    setCookiesMessage(null);
    try {
      const text = await file.text();
      const saved = await onSaveYouTubeCookies(text);
      setCookiesInput('');
      setCookiesMessage({
        type: 'ok',
        text: `Файл ${file.name} сохранён на VPS (${saved.lineCount} строк cookies).`,
      });
    } catch (err) {
      setCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось загрузить cookies.txt',
      });
    } finally {
      setCookiesSaving(false);
    }
  };

  const handleSaveCookies = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!cookiesInput.trim()) return;
    setCookiesSaving(true);
    setCookiesMessage(null);
    try {
      const saved = await onSaveYouTubeCookies(cookiesInput);
      setCookiesInput('');
      setCookiesMessage({
        type: 'ok',
        text: `YouTube cookies сохранены на VPS (${saved.lineCount} строк).`,
      });
    } catch (err) {
      setCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось сохранить cookies.txt',
      });
    } finally {
      setCookiesSaving(false);
    }
  };

  const handleDeleteCookies = async () => {
    setCookiesSaving(true);
    setCookiesMessage(null);
    try {
      await onDeleteYouTubeCookies();
      setCookiesInput('');
      setCookiesMessage({ type: 'ok', text: 'YouTube cookies удалены.' });
    } catch (err) {
      setCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось удалить cookies',
      });
    } finally {
      setCookiesSaving(false);
    }
  };

  const handleMixcloudCookiesFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setMcCookiesSaving(true);
    setMcCookiesMessage(null);
    try {
      const text = await file.text();
      const saved = await onSaveMixcloudCookies(text);
      setMcCookiesInput('');
      setMcCookiesMessage({
        type: 'ok',
        text: `Файл ${file.name} для Mixcloud сохранён на VPS (${saved.lineCount} строк cookies).`,
      });
    } catch (err) {
      setMcCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось загрузить mixcloud cookies.txt',
      });
    } finally {
      setMcCookiesSaving(false);
    }
  };

  const handleSaveMixcloudCookies = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!mcCookiesInput.trim()) return;
    setMcCookiesSaving(true);
    setMcCookiesMessage(null);
    try {
      const saved = await onSaveMixcloudCookies(mcCookiesInput);
      setMcCookiesInput('');
      setMcCookiesMessage({
        type: 'ok',
        text: `Mixcloud cookies сохранены на VPS (${saved.lineCount} строк).`,
      });
    } catch (err) {
      setMcCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось сохранить mixcloud cookies.txt',
      });
    } finally {
      setMcCookiesSaving(false);
    }
  };

  const handleDeleteMixcloudCookies = async () => {
    setMcCookiesSaving(true);
    setMcCookiesMessage(null);
    try {
      await onDeleteMixcloudCookies();
      setMcCookiesInput('');
      setMcCookiesMessage({ type: 'ok', text: 'Mixcloud cookies удалены.' });
    } catch (err) {
      setMcCookiesMessage({
        type: 'err',
        text: err instanceof Error ? err.message : 'Не удалось удалить Mixcloud cookies',
      });
    } finally {
      setMcCookiesSaving(false);
    }
  };

  return (
    <div className="max-w-4xl space-y-6">
      {/* Section 1: Self-Hosted VPS Status */}
      <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-5 space-y-4">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
              <Activity className="w-4 h-4 text-sky-600 dark:text-sky-400" />
              Состояние VPS-сервера SetCast
            </h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              Фронтенд, API, Telegram webhook, постоянная база SQLite (WAL) и фоновая очередь работают локально на одном сервере.
            </p>
          </div>
          <div className="flex items-center gap-2 self-start sm:self-auto">
            <button
              type="button"
              onClick={() => void runHealthCheck()}
              disabled={healthChecking}
              className="inline-flex items-center gap-1.5 h-9 px-3 rounded-lg border border-slate-200 dark:border-white/10 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-white/5 disabled:opacity-60 transition"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${healthChecking ? 'animate-spin' : ''}`} />
              Проверить
            </button>
            <button
              type="button"
              onClick={() => void onLogout()}
              className="inline-flex items-center gap-1.5 h-9 px-3 rounded-lg border border-slate-200 dark:border-white/10 text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-red-50 dark:hover:bg-red-500/10 hover:text-red-600 dark:hover:text-red-400 transition"
            >
              <LogOut className="w-3.5 h-3.5" />
              Выйти
            </button>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div
            className={`rounded-lg border p-3.5 space-y-1.5 ${
              health?.ok
                ? 'border-emerald-200 dark:border-emerald-500/25 bg-emerald-50/50 dark:bg-emerald-500/5'
                : healthError
                  ? 'border-rose-200 dark:border-rose-500/25 bg-rose-50/50 dark:bg-rose-500/5'
                  : 'border-slate-200 dark:border-white/10 bg-slate-50/70 dark:bg-[#0B0E14]/60'
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-900 dark:text-slate-100">
                <Database className="w-3.5 h-3.5 text-slate-500 dark:text-slate-400" />
                SQLite WAL и воркер
              </span>
              {health?.ok ? (
                <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  OK
                </span>
              ) : healthError ? (
                <span className="inline-flex items-center gap-1 text-[11px] font-medium text-rose-600 dark:text-rose-400">
                  <AlertTriangle className="w-3.5 h-3.5" />
                  Ошибка
                </span>
              ) : null}
            </div>
            <p className="text-[11px] leading-relaxed text-slate-600 dark:text-slate-400 font-mono tabular-nums">
              {health
                ? `В очереди: ${health.queuePending} · В работе: ${health.queueActive} · Ошибок: ${health.queueFailed}`
                : healthError || 'Проверка...'}
            </p>
          </div>

          <div
            className={`rounded-lg border p-3.5 space-y-1.5 ${
              telegramConfig.configured && !telegramConfig.connectionError
                ? 'border-emerald-200 dark:border-emerald-500/25 bg-emerald-50/50 dark:bg-emerald-500/5'
                : telegramConfig.connectionError
                  ? 'border-rose-200 dark:border-rose-500/25 bg-rose-50/50 dark:bg-rose-500/5'
                  : 'border-amber-200 dark:border-amber-500/25 bg-amber-50/50 dark:bg-amber-500/5'
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-900 dark:text-slate-100">
                <Send className="w-3.5 h-3.5 text-slate-500 dark:text-slate-400" />
                Telegram-бот и webhook
              </span>
              <span className="text-[11px] font-medium text-emerald-600 dark:text-emerald-400">
                {telegramConfig.configured && !telegramConfig.connectionError ? 'OK' : 'Проверьте'}
              </span>
            </div>
            <p className="text-[11px] leading-relaxed text-slate-600 dark:text-slate-400 break-words">
              {telegramConfig.connectionError
                ? telegramConfig.connectionError
                : telegramConfig.botUsername
                  ? `@${telegramConfig.botUsername} → ${telegramConfig.channelTitle || telegramConfig.channelId}${telegramConfig.webhookUrl ? ' · Webhook активен' : ' · Webhook не задан'}`
                  : 'Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHANNEL_ID в .env'}
            </p>
          </div>
        </div>
      </div>

      {/* Section 2: Telegram Channel & Webhook */}
      <div className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-5">
        <div className="pb-4 border-b border-slate-200 dark:border-white/10">
          <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100">Telegram-канал и webhook</h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
            Токен хранится в <span className="font-mono">.env</span> на сервере (<span className="font-mono">TELEGRAM_BOT_TOKEN</span>). Webhook принимает автоматические пересылки в чат комментариев и команды управления.
          </p>
        </div>

        <form onSubmit={handleVerifyTelegram} className="space-y-3">
          <div>
            <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
              ID или @username канала
            </label>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                type="text"
                value={channelId}
                onChange={(e) => setChannelId(e.target.value)}
                placeholder="@my_dj_channel или -1001234567890"
                className="flex-1 h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono focus:outline-none focus:border-sky-500"
              />
              <button
                type="submit"
                disabled={tgSaving || !channelId.trim()}
                className="inline-flex items-center justify-center gap-2 h-10 px-4 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors whitespace-nowrap"
              >
                <Save className="w-3.5 h-3.5" />
                {tgSaving ? 'Проверка...' : 'Проверить канал'}
              </button>
            </div>
          </div>
          {tgMessage && (
            <div
              className={`text-xs px-3.5 py-2.5 rounded-lg border ${
                tgMessage.type === 'ok'
                  ? 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-800 dark:text-emerald-300'
                  : 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
              }`}
            >
              {tgMessage.text}
            </div>
          )}
        </form>

        <form onSubmit={handleSetupWebhook} className="pt-4 border-t border-slate-200 dark:border-white/10 space-y-3">
          <div>
            <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5 flex items-center gap-1.5">
              <Webhook className="w-3.5 h-3.5 text-sky-600 dark:text-sky-400" />
              Публичный HTTPS URL для Telegram Webhook
            </label>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                type="url"
                value={webhookUrlInput}
                onChange={(e) => setWebhookUrlInput(e.target.value)}
                placeholder="https://ictrl.duckdns.org (или оставьте пустым для PUBLIC_BASE_URL)"
                className="flex-1 h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono focus:outline-none focus:border-sky-500"
              />
              <button
                type="submit"
                disabled={webhookSaving}
                className="inline-flex items-center justify-center gap-2 h-10 px-4 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 transition-colors whitespace-nowrap"
              >
                <Webhook className="w-3.5 h-3.5" />
                {webhookSaving ? 'Настройка...' : 'Установить webhook'}
              </button>
            </div>
            {telegramConfig.webhookUrl && (
              <p className="text-[11px] text-slate-500 mt-1 font-mono break-all">
                Текущий webhook: {telegramConfig.webhookUrl}
                {telegramConfig.webhookLastError ? ` · ошибка: ${telegramConfig.webhookLastError}` : ''}
              </p>
            )}
          </div>
          {webhookMessage && (
            <div
              className={`text-xs px-3.5 py-2.5 rounded-lg border ${
                webhookMessage.type === 'ok'
                  ? 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-800 dark:text-emerald-300'
                  : 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
              }`}
            >
              {webhookMessage.text}
            </div>
          )}
        </form>
      </div>

      {/* Section 3: Audio Format, Formatting & Auto-Poll */}
      <form
        onSubmit={handleSaveSettings}
        className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-5"
      >
        <div className="pb-4 border-b border-slate-200 dark:border-white/10">
          <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100">Аудио, оформление и автопостинг</h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
            Настройки сохраняются в SQLite и сразу применяются фоновым воркером на VPS.
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
              Формат аудио по умолчанию
            </label>
            <select
              value={draft.audioFormat}
              onChange={(e) => setDraft({ ...draft, audioFormat: e.target.value as AudioFormat })}
              className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
            >
              <option value="mp3">MP3 (универсальный с вшитой обложкой ID3)</option>
              <option value="m4a">M4A / AAC (компактнее для длинных сетов)</option>
            </select>
          </div>

          <div>
            <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
              Режим публикации в Telegram
            </label>
            <select
              value={draft.publishMode}
              onChange={(e) => setDraft({ ...draft, publishMode: e.target.value as PublishMode })}
              className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
            >
              <option value="photo_then_audio">Обложка → Аудио → Треклист с таймкодами в комментариях</option>
              <option value="audio_with_tracklist">Аудиофайл с подписью и треклистом</option>
              <option value="audio_only">Только аудиофайл с краткой подписью</option>
            </select>
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
          <label className="flex items-start gap-2.5 p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 cursor-pointer">
            <input
              type="checkbox"
              checked={draft.includeGenresHashtags}
              onChange={(e) => setDraft({ ...draft, includeGenresHashtags: e.target.checked })}
              className="mt-0.5 rounded border-slate-300 dark:border-white/20 bg-transparent text-sky-500"
            />
            <span className="text-xs text-slate-700 dark:text-slate-300">
              Добавлять хештеги жанров в описание поста
            </span>
          </label>

          <label className="flex items-start gap-2.5 p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 cursor-pointer">
            <input
              type="checkbox"
              checked={draft.includeSourceLink}
              onChange={(e) => setDraft({ ...draft, includeSourceLink: e.target.checked })}
              className="mt-0.5 rounded border-slate-300 dark:border-white/20 bg-transparent text-sky-500"
            />
            <span className="text-xs text-slate-700 dark:text-slate-300">
              Указывать ссылку на источник 1001Tracklists
            </span>
          </label>
        </div>

        <div>
          <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
            Подпись в конце поста (опционально)
          </label>
          <input
            type="text"
            value={draft.customFooter}
            onChange={(e) => setDraft({ ...draft, customFooter: e.target.value })}
            placeholder="Например: Подписывайтесь на @my_channel"
            className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
          />
        </div>

        <div className="pt-4 border-t border-slate-200 dark:border-white/10 space-y-4">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
                Конвейер и расписание (единый источник истины)
              </h3>
              <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                Приоритет: эти настройки (SQLite) → значения из <span className="font-mono">.env</span> → запасной крон GitHub Actions (автоматически читает конфиг с VPS).
              </p>
            </div>
            {pipelineRuntime && (
              <span className="text-[11px] font-mono text-slate-600 dark:text-slate-400 whitespace-nowrap">
                Активно: {pipelineRuntime.effectiveEnrichMode} ({pipelineRuntime.activeSource === 'ui' ? 'из UI' : 'из .env'})
              </span>
            )}
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
                Режим парсинга 1001Tracklists
              </label>
              <select
                value={draft.enrichMode || ''}
                onChange={(e) => setDraft({ ...draft, enrichMode: e.target.value as EnrichMode | '' })}
                className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
              >
                <option value="">
                  {`По умолчанию из .env (${pipelineRuntime?.envEnrichMode || 'hybrid'})`}
                </option>
                <option value="hybrid">hybrid — GHA + VPS (через прокси)</option>
                <option value="external">external — только GitHub Actions</option>
                <option value="local">local — только VPS (через прокси)</option>
              </select>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
                Прокси для VPS (переопределяет .env, можно Tailscale)
              </label>
              <input
                type="text"
                value={draft.scraperProxyUrl || ''}
                onChange={(e) => setDraft({ ...draft, scraperProxyUrl: e.target.value })}
                placeholder={
                  pipelineRuntime?.envProxyConfigured
                    ? `Пусто = использовать .env (${pipelineRuntime.effectiveProxyMasked || 'настроен'})`
                    : 'http://100.102.210.104:8080'
                }
                className="w-full h-10 px-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 font-mono focus:outline-none focus:border-sky-500"
              />
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {/* Worker 1: Collector */}
            <div className="rounded-lg border border-slate-200 dark:border-white/10 bg-slate-50/70 dark:bg-[#0B0E14]/60 p-3.5 space-y-3">
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={draft.autoPollEnabled}
                  onChange={(e) => setDraft({ ...draft, autoPollEnabled: e.target.checked })}
                  className="rounded border-slate-300 dark:border-white/20 bg-transparent text-sky-500"
                />
                <span className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                  Воркер 1 — Сбор Last Added
                </span>
              </label>
              <div className="space-y-2 text-xs text-slate-700 dark:text-slate-300">
                <label className="flex items-center justify-between gap-2">
                  <span>Интервал (мин)</span>
                  <input
                    type="number"
                    min={5}
                    max={360}
                    value={draft.autoPollIntervalMinutes}
                    onChange={(e) =>
                      setDraft({ ...draft, autoPollIntervalMinutes: Number(e.target.value) || 30 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Макс. за запуск</span>
                  <input
                    type="number"
                    min={1}
                    max={100}
                    value={draft.collectorMaxEnqueue}
                    onChange={(e) =>
                      setDraft({ ...draft, collectorMaxEnqueue: Number(e.target.value) || 100 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
              </div>
            </div>

            {/* Worker 2: Enricher */}
            <div className="rounded-lg border border-slate-200 dark:border-white/10 bg-slate-50/70 dark:bg-[#0B0E14]/60 p-3.5 space-y-3">
              <div className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                Воркер 2 — Обогащение
              </div>
              <div className="space-y-2 text-xs text-slate-700 dark:text-slate-300">
                <label className="flex items-center justify-between gap-2">
                  <span>Период запуска (мин)</span>
                  <input
                    type="number"
                    min={5}
                    max={180}
                    value={draft.enrichIntervalMinutes}
                    onChange={(e) =>
                      setDraft({ ...draft, enrichIntervalMinutes: Number(e.target.value) || 30 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Макс. за запуск</span>
                  <input
                    type="number"
                    min={1}
                    max={20}
                    value={draft.enrichMaxPerRun}
                    onChange={(e) =>
                      setDraft({ ...draft, enrichMaxPerRun: Number(e.target.value) || 10 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Окно впереди (шт)</span>
                  <input
                    type="number"
                    min={1}
                    max={50}
                    value={draft.enrichMaxAhead}
                    onChange={(e) =>
                      setDraft({ ...draft, enrichMaxAhead: Number(e.target.value) || 10 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Пауза при лимите (мин)</span>
                  <input
                    type="number"
                    min={5}
                    max={120}
                    value={draft.enrichRateLimitCooldownMinutes}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        enrichRateLimitCooldownMinutes: Number(e.target.value) || 15,
                      })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
              </div>
            </div>

            {/* Tracked releases follow-up */}
            <div className="rounded-lg border border-slate-200 dark:border-white/10 bg-slate-50/70 dark:bg-[#0B0E14]/60 p-3.5 space-y-3">
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={draft.trackedEnabled}
                  onChange={(e) => setDraft({ ...draft, trackedEnabled: e.target.checked })}
                  className="rounded border-slate-300 dark:border-white/20 bg-transparent text-sky-500"
                />
                <span className="text-xs font-semibold text-slate-900 dark:text-slate-100">
                  Доотслеживание старых
                </span>
              </label>
              <div className="space-y-2 text-xs text-slate-700 dark:text-slate-300">
                <label className="flex items-center justify-between gap-2">
                  <span>Интервал VPS (мин)</span>
                  <input
                    type="number"
                    min={10}
                    max={720}
                    value={draft.trackedIntervalMinutes}
                    onChange={(e) =>
                      setDraft({ ...draft, trackedIntervalMinutes: Number(e.target.value) || 20 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Возраст релиза (ч)</span>
                  <input
                    type="number"
                    min={1}
                    max={48}
                    value={draft.trackedMinAgeHours}
                    onChange={(e) =>
                      setDraft({ ...draft, trackedMinAgeHours: Number(e.target.value) || 6 })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
                <label className="flex items-center justify-between gap-2">
                  <span>Макс. за запуск</span>
                  <input
                    type="number"
                    min={0}
                    max={10}
                    value={draft.trackedMaxPerRun}
                    onChange={(e) =>
                      setDraft({ ...draft, trackedMaxPerRun: Math.max(0, Number(e.target.value) || 0) })
                    }
                    className="w-20 h-8 px-2 text-xs bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 font-mono tabular-nums focus:outline-none focus:border-sky-500"
                  />
                </label>
              </div>
            </div>
          </div>

          <p className="text-[11px] text-slate-500 dark:text-slate-400">
            Изменения применяются сразу без перезапуска Docker. Резервный крон GitHub: коллектор <span className="font-mono">13 * * * *</span>, энричер <span className="font-mono">23,53 * * * *</span> (если задан <span className="font-mono">GITHUB_TOKEN</span>, VPS сам вызывает GHA точнее).
          </p>

          <div>
            <div className="text-xs font-medium text-slate-700 dark:text-slate-300 mb-2">
              Жанры для автопубликации (если ничего не выбрано — все сеты с главной страницы):
            </div>
            <div className="flex flex-wrap gap-1.5">
              {genres
                .filter((g) => g.slug !== '')
                .map((g) => {
                  const selected = draft.autoPublishGenres.includes(g.slug);
                  return (
                    <button
                      key={g.slug}
                      type="button"
                      onClick={() => toggleGenre(g.slug)}
                      className={`px-2.5 py-1 rounded-md text-xs transition-colors border ${
                        selected
                          ? 'bg-sky-50 dark:bg-sky-500/20 border-sky-300 dark:border-sky-500/40 text-sky-700 dark:text-sky-300'
                          : 'bg-slate-50 dark:bg-[#0B0E14] border-slate-200 dark:border-white/10 text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
                      }`}
                    >
                      {g.label}
                    </button>
                  );
                })}
            </div>
          </div>

          {(autoPollStatus.lastPollAt || pollFeedback) && (
            <div className="text-xs text-slate-500 dark:text-slate-400 font-mono tabular-nums">
              {pollFeedback ||
                `Последняя проверка: ${new Date(autoPollStatus.lastPollAt!).toLocaleString('ru-RU')} (проверено ${autoPollStatus.lastPollResult?.scanned ?? 0}, добавлено ${autoPollStatus.lastPollResult?.enqueued ?? 0})`}
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 pt-2">
          <button
            type="button"
            disabled={pollRunning}
            onClick={() => void handleRunPoll()}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 disabled:opacity-40 text-slate-800 dark:text-slate-200 transition-colors whitespace-nowrap"
          >
            <Play className="w-3.5 h-3.5" />
            {pollRunning ? 'Запуск проверки...' : 'Проверить новые сеты сейчас'}
          </button>

          <div className="flex items-center gap-3">
            {settingsSavedMsg && (
              <span className="text-xs text-emerald-600 dark:text-emerald-400">{settingsSavedMsg}</span>
            )}
            <button
              type="submit"
              disabled={settingsSaving}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors whitespace-nowrap"
            >
              <Save className="w-3.5 h-3.5" />
              {settingsSaving ? 'Сохранение...' : 'Сохранить параметры'}
            </button>
          </div>
        </div>
      </form>

      {/* Section 4: Optional YouTube cookies.txt */}
      <form
        onSubmit={(e) => void handleSaveCookies(e)}
        className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-4"
      >
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-4 border-b border-slate-200 dark:border-white/10">
          <div>
            <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
              <FileKey2 className="w-4 h-4 text-sky-600 dark:text-sky-400" />
              YouTube cookies.txt (опционально)
            </h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              По умолчанию yt-dlp скачивает YouTube без cookies (через bgutil PO Token). Cookies нужны только как резерв для видео с возрастным ограничением или жёстким антиботом.
            </p>
          </div>
          {youtubeCookiesStatus.configured && (
            <span className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-600 dark:text-emerald-400 whitespace-nowrap">
              <CheckCircle2 className="w-4 h-4" />
              Активны ({youtubeCookiesStatus.lineCount} строк)
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <input
            ref={cookiesFileInputRef}
            type="file"
            accept=".txt,text/plain"
            onChange={(e) => void handleCookiesFileChange(e)}
            className="hidden"
          />
          <button
            type="button"
            disabled={cookiesSaving}
            onClick={() => cookiesFileInputRef.current?.click()}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 disabled:opacity-50 text-slate-800 dark:text-slate-200 transition-colors"
          >
            <Upload className="w-3.5 h-3.5" />
            Выбрать файл cookies.txt
          </button>
          {youtubeCookiesStatus.updatedAt && (
            <span className="text-[11px] text-slate-500 dark:text-slate-400">
              Обновлены: {new Date(youtubeCookiesStatus.updatedAt).toLocaleString('ru-RU')}
            </span>
          )}
        </div>

        <textarea
          rows={3}
          value={cookiesInput}
          onChange={(e) => setCookiesInput(e.target.value)}
          placeholder="# Netscape HTTP Cookie File..."
          className="w-full p-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500 font-mono"
        />

        {cookiesMessage && (
          <div
            className={`text-xs px-3.5 py-2.5 rounded-lg border ${
              cookiesMessage.type === 'ok'
                ? 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-800 dark:text-emerald-300'
                : 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
            }`}
          >
            {cookiesMessage.text}
          </div>
        )}

        <div className="flex flex-wrap justify-end gap-2">
          {youtubeCookiesStatus.configured && (
            <button
              type="button"
              disabled={cookiesSaving}
              onClick={() => void handleDeleteCookies()}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-red-50 dark:hover:bg-red-500/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 hover:text-red-600 dark:hover:text-red-400 transition-colors"
            >
              <Trash2 className="w-3.5 h-3.5" />
              Удалить cookies
            </button>
          )}
          <button
            type="submit"
            disabled={cookiesSaving || !cookiesInput.trim()}
            className="inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
          >
            <Save className="w-3.5 h-3.5" />
            Сохранить cookies
          </button>
        </div>
      </form>

      {/* Section 5: Optional Mixcloud cookies.txt */}
      <form
        onSubmit={(e) => void handleSaveMixcloudCookies(e)}
        className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-4"
      >
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-4 border-b border-slate-200 dark:border-white/10">
          <div>
            <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
              <FileKey2 className="w-4 h-4 text-sky-600 dark:text-sky-400" />
              Mixcloud cookies.txt (опционально)
            </h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              По умолчанию Mixcloud скачивается без cookies. Загрузите файл только для миксов с ограничением доступа.
            </p>
          </div>
          {mixcloudCookiesStatus.configured && (
            <span className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-600 dark:text-emerald-400 whitespace-nowrap">
              <CheckCircle2 className="w-4 h-4" />
              Активны ({mixcloudCookiesStatus.lineCount} строк)
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <input
            ref={mcCookiesFileInputRef}
            type="file"
            accept=".txt,text/plain"
            onChange={(e) => void handleMixcloudCookiesFileChange(e)}
            className="hidden"
          />
          <button
            type="button"
            disabled={mcCookiesSaving}
            onClick={() => mcCookiesFileInputRef.current?.click()}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 disabled:opacity-50 text-slate-800 dark:text-slate-200 transition-colors"
          >
            <Upload className="w-3.5 h-3.5" />
            Выбрать файл cookies.txt
          </button>
        </div>

        <textarea
          rows={3}
          value={mcCookiesInput}
          onChange={(e) => setMcCookiesInput(e.target.value)}
          placeholder="# Netscape HTTP Cookie File..."
          className="w-full p-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500 font-mono"
        />

        {mcCookiesMessage && (
          <div
            className={`text-xs px-3.5 py-2.5 rounded-lg border ${
              mcCookiesMessage.type === 'ok'
                ? 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-800 dark:text-emerald-300'
                : 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
            }`}
          >
            {mcCookiesMessage.text}
          </div>
        )}

        <div className="flex flex-wrap justify-end gap-2">
          {mixcloudCookiesStatus.configured && (
            <button
              type="button"
              disabled={mcCookiesSaving}
              onClick={() => void handleDeleteMixcloudCookies()}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-red-50 dark:hover:bg-red-500/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 hover:text-red-600 dark:hover:text-red-400 transition-colors"
            >
              <Trash2 className="w-3.5 h-3.5" />
              Удалить cookies
            </button>
          )}
          <button
            type="submit"
            disabled={mcCookiesSaving || !mcCookiesInput.trim()}
            className="inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
          >
            <Save className="w-3.5 h-3.5" />
            Сохранить cookies
          </button>
        </div>
      </form>
    </div>
  );
}
