import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
	GenreOption,
	TracklistDetails,
	TracklistSummary,
} from "../../../../contracts/types.ts";
import { fetchGenres, fetchTracklists } from "../../shared/api/index.ts";

const PAGE_STEP = 25;

export function useFeed(authenticated: boolean) {
	const [genres, setGenres] = useState<GenreOption[]>([]);
	const [selectedGenre, setSelectedGenre] = useState("");
	const [onlyAudio, setOnlyAudio] = useState(true);
	const [searchQuery, setSearchQuery] = useState("");
	const [visibleCount, setVisibleCount] = useState(PAGE_STEP);
	const [releases, setReleases] = useState<TracklistSummary[]>([]);
	const [feedUpdatedAt, setFeedUpdatedAt] = useState<string | null>(null);
	const [feedLoading, setFeedLoading] = useState(true);
	const [feedError, setFeedError] = useState<string | null>(null);
	const feedRequestKeyRef = useRef(0);
	const abortControllerRef = useRef<AbortController | null>(null);

	const loadFeed = useCallback(
		async (genre: string, audioFilter: boolean, forceRefresh = false) => {
			// Guard against out-of-order responses when filters change quickly:
			// abort cancels network work, and the monotonic key ignores stale resolves.
			abortControllerRef.current?.abort();
			const controller = new AbortController();
			abortControllerRef.current = controller;
			const reqKey = ++feedRequestKeyRef.current;
			setFeedLoading(true);
			setFeedError(null);
			setVisibleCount(PAGE_STEP);
			try {
				const data = await fetchTracklists({
					genre,
					onlyAudio: audioFilter,
					forceRefresh,
					signal: controller.signal,
				});
				if (reqKey !== feedRequestKeyRef.current) return;
				setReleases(data.items);
				setFeedUpdatedAt(data.updatedAt);
			} catch (err) {
				if (
					controller.signal.aborted ||
					(err instanceof DOMException && err.name === "AbortError") ||
					reqKey !== feedRequestKeyRef.current
				) {
					return;
				}
				setFeedError(
					err instanceof Error
						? err.message
						: "Не удалось загрузить ленту релизов",
				);
			} finally {
				if (reqKey === feedRequestKeyRef.current) {
					setFeedLoading(false);
				}
			}
		},
		[],
	);

	useEffect(() => {
		if (!authenticated) return;
		fetchGenres()
			.then((res) => setGenres(res.genres))
			.catch((err) => {
				console.debug("fetchGenres failed:", err);
			});
	}, [authenticated]);

	useEffect(() => {
		if (!authenticated) return;
		void loadFeed(selectedGenre, onlyAudio);
		return () => {
			abortControllerRef.current?.abort();
		};
	}, [authenticated, selectedGenre, onlyAudio, loadFeed]);

	const filteredReleases = useMemo(() => {
		const q = searchQuery.trim().toLowerCase();
		if (!q) return releases;
		return releases.filter(
			(r) =>
				r.title.toLowerCase().includes(q) || r.genres.toLowerCase().includes(q),
		);
	}, [releases, searchQuery]);

	// Update the matching feed card in place after inspecting details to avoid refetching the feed.
	const patchReleaseFromDetails = useCallback((details: TracklistDetails) => {
		const platforms = Array.from(
			new Set(details.mediaSources.map((s) => s.platform)),
		);
		const hasDownload = details.mediaSources.some((s) => s.downloadable);
		setReleases((prev) =>
			prev.map((r) =>
				r.id === details.id
					? {
							...r,
							artworkUrl: details.artworkUrl || r.artworkUrl,
							platforms,
							hasDownloadableSource: hasDownload,
							audioStatus: hasDownload ? "available" : "none",
						}
					: r,
			),
		);
	}, []);

	const markReleasePublished = useCallback(
		(tracklistId: string | "all", published: boolean) => {
			setReleases((prev) =>
				tracklistId === "all"
					? prev.map((r) => ({ ...r, published }))
					: prev.map((r) => (r.id === tracklistId ? { ...r, published } : r)),
			);
		},
		[],
	);

	const showMore = useCallback(() => setVisibleCount((c) => c + PAGE_STEP), []);
	const resetReleases = useCallback(() => setReleases([]), []);

	return {
		genres,
		selectedGenre,
		setSelectedGenre,
		onlyAudio,
		setOnlyAudio,
		searchQuery,
		setSearchQuery,
		visibleCount,
		showMore,
		releases,
		filteredReleases,
		feedUpdatedAt,
		feedLoading,
		feedError,
		loadFeed,
		patchReleaseFromDetails,
		markReleasePublished,
		resetReleases,
	};
}
