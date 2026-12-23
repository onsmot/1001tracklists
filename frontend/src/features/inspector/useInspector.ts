import { useCallback, useEffect, useState } from 'react';
import type { PublishedRecord, TracklistDetails, TracklistSummary } from '../../../../contracts/types.ts';
import { importTracklistHtml, inspectTracklist } from '../../shared/api/index.ts';
import { countTracklistTimecodes } from '../../shared/utils/tracks.ts';

interface UseInspectorOptions {
  history: PublishedRecord[];
  onDetailsLoaded: (details: TracklistDetails) => void;
  onActivateReleasesTab: () => void;
  showToast: (text: string, isError?: boolean) => void;
}

export function useInspector({
  history,
  onDetailsLoaded,
  onActivateReleasesTab,
  showToast,
}: UseInspectorOptions) {
  const [urlInput, setUrlInput] = useState('');
  const [requestedUrl, setRequestedUrl] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [inspectedDetails, setInspectedDetails] = useState<TracklistDetails | null>(null);
  const [inspectedPublished, setInspectedPublished] = useState(false);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(false);

  const closeInspector = useCallback(() => setInspectorOpen(false), []);

  useEffect(() => {
    if (!inspectorOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setInspectorOpen(false);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [inspectorOpen]);

  const handleInspectUrl = useCallback(
    async (url: string, idHint?: string, summary?: TracklistSummary) => {
      setRequestedUrl(url);
      setSelectedId(idHint || null);
      setInspectLoading(true);
      setInspectError(null);
      setInspectorOpen(true);
      onActivateReleasesTab();
      try {
        const res = await inspectTracklist(url, summary);
        setInspectedDetails(res.details);
        setInspectedPublished(history.some((h) => h.tracklistId === res.details.id));
        setSelectedId(res.details.id);
        onDetailsLoaded(res.details);
      } catch (err) {
        setInspectError(err instanceof Error ? err.message : 'Ошибка загрузки треклиста');
      } finally {
        setInspectLoading(false);
      }
    },
    [history, onActivateReleasesTab, onDetailsLoaded],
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

  return {
    urlInput,
    setUrlInput,
    requestedUrl,
    selectedId,
    inspectedDetails,
    inspectedPublished,
    setInspectedPublished,
    inspectLoading,
    inspectError,
    inspectorOpen,
    closeInspector,
    handleInspectUrl,
    handleImportHtml,
  };
}
