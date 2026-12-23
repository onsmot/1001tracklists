import { Search } from 'lucide-react';
import { useState } from 'react';
import type { AudioSearchCandidate, TracklistDetails } from '../../../../contracts/types.ts';
import { searchAudioCandidates } from '../../shared/api/index.ts';

interface AudioSourceControlsProps {
  details: TracklistDetails;
  hasAnySource: boolean;
  customAudioUrl: string;
  showCustomUrl: boolean;
  onCustomAudioUrlChange: (url: string) => void;
  onShowCustomUrl: () => void;
}

export function AudioSourceControls({
  details,
  hasAnySource,
  customAudioUrl,
  showCustomUrl,
  onCustomAudioUrlChange,
  onShowCustomUrl,
}: AudioSourceControlsProps) {
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searchResults, setSearchResults] = useState<AudioSearchCandidate[]>([]);

  const handleSearchExternalAudio = async () => {
    setSearchLoading(true);
    setSearchError(null);
    try {
      const res = await searchAudioCandidates({
        title: details.setTitle || details.title,
        performer: details.performer,
        date: details.date,
        duration: details.duration,
      });
      setSearchResults(res.candidates);
      if (res.candidates.length === 0) {
        setSearchError('Совпадения на внешних площадках не найдены.');
      }
    } catch (err) {
      setSearchError(err instanceof Error ? err.message : 'Ошибка поиска аудио');
    } finally {
      setSearchLoading(false);
    }
  };

  return (
    <>
      {!hasAnySource || showCustomUrl ? (
        <div className="mt-3 space-y-2">
          <label className="block text-xs text-slate-500 dark:text-slate-400">
            {hasAnySource
              ? 'Своя ссылка на аудио (заменит источник с сайта)'
              : 'На 1001Tracklists нет ссылки — запустите поиск по площадкам или вставьте URL вручную'}
          </label>
          <input
            type="url"
            value={customAudioUrl}
            onChange={(e) => onCustomAudioUrlChange(e.target.value)}
            placeholder="https://soundcloud.com/... или https://hearthis.at/..."
            className="w-full h-9 px-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
          />
        </div>
      ) : (
        <div className="mt-2.5 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={onShowCustomUrl}
            className="text-[11px] text-slate-500 dark:text-slate-400 hover:text-sky-600 dark:hover:text-sky-400 transition-colors"
          >
            Указать свою ссылку на аудио вручную
          </button>
        </div>
      )}

      <div className="mt-2.5 space-y-2">
        <button
          type="button"
          disabled={searchLoading}
          onClick={() => void handleSearchExternalAudio()}
          className="inline-flex items-center gap-1.5 text-[11px] font-medium text-sky-600 dark:text-sky-400 hover:underline disabled:opacity-50"
        >
          <Search className="w-3.5 h-3.5" />
          {searchLoading
            ? 'Поиск на HearThis, SoundCloud, Mixcloud, Apple, YouTube...'
            : 'Найти аудио на других сервисах'}
        </button>
        {searchError && (
          <p className="text-[11px] text-amber-600 dark:text-amber-400">{searchError}</p>
        )}
        {searchResults.length > 0 && (
          <div className="border border-slate-200 dark:border-white/10 rounded-lg divide-y divide-slate-100 dark:divide-white/5 bg-slate-50/70 dark:bg-[#0B0E14]">
            {searchResults.slice(0, 6).map((cand) => (
              <button
                key={cand.url}
                type="button"
                onClick={() => {
                  onCustomAudioUrlChange(cand.url);
                  onShowCustomUrl();
                }}
                className={`w-full px-3 py-2 text-left flex items-center justify-between gap-2 text-[11px] hover:bg-sky-50 dark:hover:bg-sky-500/10 transition-colors ${
                  customAudioUrl === cand.url ? 'bg-sky-50 dark:bg-sky-500/15' : ''
                }`}
              >
                <div className="min-w-0">
                  <div className="font-medium text-slate-800 dark:text-slate-200 truncate">
                    {cand.title || cand.url}
                  </div>
                  <div className="text-slate-500 dark:text-slate-400 truncate">
                    {cand.label}
                    {cand.uploader ? ` · ${cand.uploader}` : ''}
                  </div>
                </div>
                <span className="font-mono tabular-nums text-sky-600 dark:text-sky-400 shrink-0">
                  {Math.round(cand.score)} pts
                </span>
              </button>
            ))}
          </div>
        )}
      </div>
    </>
  );
}
