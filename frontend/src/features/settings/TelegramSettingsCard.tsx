import { Save, Webhook } from 'lucide-react';
import { useEffect, useState } from 'react';
import type { TelegramConfigStatus } from '../../../../contracts/types.ts';
import { setupTelegramWebhook } from '../../shared/api/index.ts';

interface TelegramSettingsCardProps {
  telegramConfig: TelegramConfigStatus;
  onSaveTelegram: (payload: { channelId: string }) => Promise<{
    botUsername: string;
    channelTitle: string;
  }>;
  onWebhookUpdated: (cfg: TelegramConfigStatus) => void;
}

export function TelegramSettingsCard({
  telegramConfig,
  onSaveTelegram,
  onWebhookUpdated,
}: TelegramSettingsCardProps) {
  const [channelId, setChannelId] = useState(telegramConfig.channelId || '');
  const [tgSaving, setTgSaving] = useState(false);
  const [tgMessage, setTgMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

  const [webhookUrlInput, setWebhookUrlInput] = useState('');
  const [webhookSaving, setWebhookSaving] = useState(false);
  const [webhookMessage, setWebhookMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);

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

  return (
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
  );
}
