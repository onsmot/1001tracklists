import { useCallback, useEffect, useState } from 'react';
import { fetchVpsHealth } from '../api.ts';
import type {
  AppSettings,
  GenreOption,
  MixcloudCookiesStatus,
  PipelineRuntimeInfo,
  TelegramConfigStatus,
  VpsHealthReport,
  YouTubeCookiesStatus,
} from '../../shared/types.ts';
import { CookiesSettingsCard } from './settings/CookiesSettingsCard.tsx';
import { PipelineSettingsForm } from './settings/PipelineSettingsForm.tsx';
import { ServerStatusCard } from './settings/ServerStatusCard.tsx';
import { TelegramSettingsCard } from './settings/TelegramSettingsCard.tsx';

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

  return (
    <div className="max-w-4xl space-y-6">
      <ServerStatusCard
        health={health}
        healthError={healthError}
        healthChecking={healthChecking}
        telegramConfig={telegramConfig}
        onCheckHealth={() => void runHealthCheck()}
        onLogout={() => void onLogout()}
      />

      <TelegramSettingsCard
        telegramConfig={telegramConfig}
        onSaveTelegram={onSaveTelegram}
        onWebhookUpdated={onWebhookUpdated}
      />

      <PipelineSettingsForm
        settings={settings}
        pipelineRuntime={pipelineRuntime}
        genres={genres}
        autoPollStatus={autoPollStatus}
        onSaveSettings={onSaveSettings}
        onTriggerPollNow={onTriggerPollNow}
      />

      <CookiesSettingsCard
        title="YouTube cookies.txt (опционально)"
        description="По умолчанию yt-dlp скачивает YouTube без cookies (через bgutil PO Token). Cookies нужны только как резерв для видео с возрастным ограничением или жёстким антиботом."
        status={youtubeCookiesStatus}
        showUpdatedAt
        savedFileLabel={(name, count) => `Файл ${name} сохранён на VPS (${count} строк cookies).`}
        savedTextLabel={(count) => `YouTube cookies сохранены на VPS (${count} строк).`}
        deletedText="YouTube cookies удалены."
        uploadErrorText="Не удалось загрузить cookies.txt"
        saveErrorText="Не удалось сохранить cookies.txt"
        deleteErrorText="Не удалось удалить cookies"
        onSave={onSaveYouTubeCookies}
        onDelete={onDeleteYouTubeCookies}
      />

      <CookiesSettingsCard
        title="Mixcloud cookies.txt (опционально)"
        description="По умолчанию Mixcloud скачивается без cookies. Загрузите файл только для миксов с ограничением доступа."
        status={mixcloudCookiesStatus}
        savedFileLabel={(name, count) => `Файл ${name} для Mixcloud сохранён на VPS (${count} строк cookies).`}
        savedTextLabel={(count) => `Mixcloud cookies сохранены на VPS (${count} строк).`}
        deletedText="Mixcloud cookies удалены."
        uploadErrorText="Не удалось загрузить mixcloud cookies.txt"
        saveErrorText="Не удалось сохранить mixcloud cookies.txt"
        deleteErrorText="Не удалось удалить Mixcloud cookies"
        onSave={onSaveMixcloudCookies}
        onDelete={onDeleteMixcloudCookies}
      />
    </div>
  );
}
