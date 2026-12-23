import { Activity, AlertTriangle, CheckCircle2, Database, LogOut, RefreshCw, Send } from 'lucide-react';
import type { TelegramConfigStatus, VpsHealthReport } from '../../../../contracts/types.ts';

interface ServerStatusCardProps {
  health: VpsHealthReport | null;
  healthError: string | null;
  healthChecking: boolean;
  telegramConfig: TelegramConfigStatus;
  onCheckHealth: () => void;
  onLogout: () => void;
}

export function ServerStatusCard({
  health,
  healthError,
  healthChecking,
  telegramConfig,
  onCheckHealth,
  onLogout,
}: ServerStatusCardProps) {
  return (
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
            onClick={onCheckHealth}
            disabled={healthChecking}
            className="inline-flex items-center gap-1.5 h-9 px-3 rounded-lg border border-slate-200 dark:border-white/10 text-xs font-medium text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-white/5 disabled:opacity-60 transition"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${healthChecking ? 'animate-spin' : ''}`} />
            Проверить
          </button>
          <button
            type="button"
            onClick={onLogout}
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
  );
}
