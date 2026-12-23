import { Clock } from 'lucide-react';
import type {
  AppSettings,
  AudioFormat,
  PublishMode,
  TrackItem,
  TracklistDetails,
} from '../../../../contracts/types.ts';
import { hasTracklistTimecodes } from '../../shared/utils/tracks.ts';
import { ArtworkImage, resolveArtworkSrc } from '../../shared/components/ArtworkImage.tsx';

export function sanitizeClientTracks(tracks: TrackItem[]): TrackItem[] {
  const hasAnyPositiveCue = tracks.some(
    (t) =>
      (t.cueSeconds !== null && t.cueSeconds > 0) ||
      Boolean(t.cueFormatted && t.cueFormatted !== '00:00' && t.cueFormatted !== '0:00'),
  );
  return tracks.map((t, index) => {
    const isZero = t.cueSeconds === 0 || t.cueFormatted === '00:00' || t.cueFormatted === '0:00';
    const isPlaceholderZero = isZero && (!hasAnyPositiveCue || index > 0);
    if (!isPlaceholderZero && t.cueFormatted) {
      return t;
    }
    return {
      ...t,
      cueSeconds: isPlaceholderZero ? null : t.cueSeconds,
      cueFormatted: isPlaceholderZero ? '' : t.cueFormatted,
    };
  });
}

export function formatTrackPrefixClient(tr: TrackItem, index: number): string {
  const cleaned = tr.position.trim().replace(/\.$/, '');
  if (!cleaned) return `${String(index + 1).padStart(2, '0')}.`;
  if (/^\d+$/.test(cleaned)) return `${cleaned}.`;
  return cleaned;
}

interface TelegramPreviewPaneProps {
  details: TracklistDetails;
  displayTracks: TrackItem[];
  effectiveArtworkUrl: string;
  format: AudioFormat;
  publishMode: PublishMode;
  settings: AppSettings;
}

function TracklistLines({ tracks }: { tracks: TrackItem[] }) {
  return (
    <>
      <div className="font-semibold text-slate-800 dark:text-slate-200">Треклист:</div>
      {tracks.slice(0, 12).map((t, i) => (
        <div key={i} className="text-slate-700 dark:text-slate-300">
          {t.cueFormatted ? (
            <span className="font-mono text-sky-600 dark:text-sky-400 underline decoration-sky-500/40 dark:decoration-sky-400/40 mr-1.5">
              {t.cueFormatted}
            </span>
          ) : (
            <span className="font-mono text-slate-500 dark:text-slate-400 mr-1.5">
              {formatTrackPrefixClient(t, i)}
            </span>
          )}
          {t.title}
        </div>
      ))}
      {tracks.length > 12 && (
        <div className="text-slate-500 dark:text-slate-400 italic">
          ...и ещё {tracks.length - 12} треков
        </div>
      )}
    </>
  );
}

function PostMetaLine({
  genreTags,
  date,
  includeSourceLink,
  customFooter,
}: {
  genreTags: string;
  date: string;
  includeSourceLink: boolean;
  customFooter: string;
}) {
  const trimmedFooter = customFooter.trim();
  if (!genreTags && !date && !includeSourceLink && !trimmedFooter) return null;
  return (
    <div className="space-y-1">
      {genreTags && <div className="text-xs text-sky-600 dark:text-sky-400">{genreTags}</div>}
      {(date || includeSourceLink || trimmedFooter) && (
        <div className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
          {date && <span>{date}</span>}
          {date && (includeSourceLink || trimmedFooter) && ' · '}
          {includeSourceLink && <span className="text-sky-600 dark:text-sky-400">1001Tracklists</span>}
          {includeSourceLink && trimmedFooter && ' · '}
          {trimmedFooter && <span>{trimmedFooter}</span>}
        </div>
      )}
    </div>
  );
}

export function TelegramPreviewPane({
  details,
  displayTracks,
  effectiveArtworkUrl,
  format,
  publishMode,
  settings,
}: TelegramPreviewPaneProps) {
  const hasTimecodes = hasTracklistTimecodes(displayTracks);
  const genreTags =
    settings.includeGenresHashtags && details.genres
      ? details.genres
          .split(/[,/]/)
          .map((g) => g.trim().replace(/[^a-zA-Z0-9а-яА-ЯёЁ]/g, ''))
          .filter(Boolean)
          .slice(0, 4)
          .map((g) => `#${g}`)
          .join(' ')
      : '';

  return (
    <div className="p-5 bg-slate-100 dark:bg-[#0B0E14] space-y-3">
      {publishMode === 'photo_then_audio' && (
        <div className="max-w-md mx-auto bg-white dark:bg-[#17212B] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden text-[13px] text-slate-900 dark:text-slate-100 shadow-xs dark:shadow-none">
          {effectiveArtworkUrl && (
            <img
              src={resolveArtworkSrc(effectiveArtworkUrl)}
              alt={details.title}
              referrerPolicy="no-referrer"
              onError={(e) => {
                const img = e.currentTarget;
                if (img.dataset.fallbackTried !== '1' && img.src !== effectiveArtworkUrl) {
                  img.dataset.fallbackTried = '1';
                  img.src = effectiveArtworkUrl;
                } else {
                  img.style.display = 'none';
                }
              }}
              className="w-full h-44 object-cover"
            />
          )}
          {(genreTags || details.date || settings.includeSourceLink || settings.customFooter.trim()) && (
            <div className="p-3.5">
              <PostMetaLine
                genreTags={genreTags}
                date={details.date}
                includeSourceLink={settings.includeSourceLink}
                customFooter={settings.customFooter}
              />
            </div>
          )}
        </div>
      )}

      <div className="max-w-md mx-auto bg-white dark:bg-[#17212B] border border-slate-200 dark:border-white/10 rounded-xl overflow-hidden text-[13px] text-slate-900 dark:text-slate-100 shadow-xs dark:shadow-none">
        <div className="p-3.5 space-y-2.5">
          <div className="flex items-center gap-3 p-2.5 rounded-lg bg-slate-100 dark:bg-[#232E3C]">
            <ArtworkImage src={effectiveArtworkUrl} alt={details.title} className="w-10 h-10" />
            <div className="min-w-0 flex-1">
              <div className="font-medium text-xs truncate">{details.setTitle}</div>
              <div className="text-[11px] text-slate-500 dark:text-slate-400 truncate">
                {details.performer} · {format.toUpperCase()}
              </div>
            </div>
            <Clock className="w-4 h-4 text-sky-600 dark:text-sky-400 shrink-0" />
          </div>

          {publishMode !== 'photo_then_audio' && (
            <PostMetaLine
              genreTags={genreTags}
              date={details.date}
              includeSourceLink={settings.includeSourceLink}
              customFooter={settings.customFooter}
            />
          )}

          {publishMode === 'photo_then_audio' && displayTracks.length > 0 && (
            <div className="pt-2 border-t border-slate-200 dark:border-white/10 space-y-1.5">
              <div className="flex items-center justify-between text-[11px]">
                <span className="text-sky-600 dark:text-sky-400 font-medium">
                  {hasTimecodes
                    ? 'Комментарий к аудио · кликабельные таймкоды:'
                    : 'В комментариях к аудио (без таймкодов треклист отправляется в комментарии):'}
                </span>
                {!hasTimecodes && (
                  <span className="text-[10px] text-amber-600 dark:text-amber-400 font-sans">
                    без таймкодов
                  </span>
                )}
              </div>
              <div className="p-2.5 rounded-lg bg-slate-50 dark:bg-[#1E2A38] border border-slate-200/80 dark:border-transparent space-y-1 text-xs leading-relaxed">
                <TracklistLines tracks={displayTracks} />
              </div>
            </div>
          )}

          {publishMode === 'audio_with_tracklist' && displayTracks.length > 0 && (
            <div className="pt-1 space-y-1 text-xs leading-relaxed">
              <TracklistLines tracks={displayTracks} />
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
