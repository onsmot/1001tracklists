import { Play, Save } from 'lucide-react';
import { useEffect, useState } from 'react';
import type {
  AppSettings,
  AudioFormat,
  EnrichMode,
  GenreOption,
  PipelineRuntimeInfo,
  PublishMode,
} from '../../../../contracts/types.ts';

interface PipelineSettingsFormProps {
  settings: AppSettings;
  pipelineRuntime?: PipelineRuntimeInfo | null;
  genres: GenreOption[];
  autoPollStatus: {
    lastPollAt: string | null;
    lastPollResult: { scanned: number; enqueued: number } | null;
  };
  onSaveSettings: (patch: Partial<AppSettings>) => Promise<void>;
  onTriggerPollNow: () => Promise<void>;
}

export function PipelineSettingsForm({
  settings,
  pipelineRuntime,
  genres,
  autoPollStatus,
  onSaveSettings,
  onTriggerPollNow,
}: PipelineSettingsFormProps) {
  const [draft, setDraft] = useState<AppSettings>(settings);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [settingsSavedMsg, setSettingsSavedMsg] = useState<string | null>(null);
  const [pollRunning, setPollRunning] = useState(false);
  const [pollFeedback, setPollFeedback] = useState<string | null>(null);

  useEffect(() => {
    setDraft(settings);
  }, [settings]);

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

  return (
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
  );
}
