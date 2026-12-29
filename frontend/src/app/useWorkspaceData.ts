import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
	type AppSettings,
	DEFAULT_SETTINGS,
	type MixcloudCookiesStatus,
	type PipelineRuntimeInfo,
	type PublishedRecord,
	type PublishJob,
	type QueueStats,
	type TelegramConfigStatus,
	type TracklistDetails,
	type YouTubeCookiesStatus,
} from "../../../contracts/types.ts";
import {
	clearFinishedJobsApi,
	clearHistoryApi,
	deleteHistoryRecord,
	deleteJob,
	deleteMixcloudCookies,
	deleteYouTubeCookies,
	extractTracklistToAudioCaption,
	fetchBootstrap,
	fetchHistory,
	fetchJobs,
	moveTracklistToComments,
	retryJob,
	saveAndVerifyTelegramConfig,
	saveMixcloudCookies,
	saveSettings,
	saveYouTubeCookies,
	submitJobDetails,
	triggerAutoPollNow,
} from "../shared/api/index.ts";
import type { NavTab } from "./SidebarNav.tsx";

export interface AutoPollStatus {
	lastPollAt: string | null;
	lastPollResult: { scanned: number; enqueued: number } | null;
}

const EMPTY_TELEGRAM_CONFIG: TelegramConfigStatus = {
	configured: false,
	fromEnv: false,
	maskedToken: "",
	channelId: "",
};

export function useWorkspaceData(authenticated: boolean, activeTab: NavTab) {
	const [jobs, setJobs] = useState<PublishJob[]>([]);
	const [queueStats, setQueueStats] = useState<QueueStats | undefined>(
		undefined,
	);
	const [history, setHistory] = useState<PublishedRecord[]>([]);
	const [historyLoaded, setHistoryLoaded] = useState(false);
	const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
	const [pipelineRuntime, setPipelineRuntime] =
		useState<PipelineRuntimeInfo | null>(null);
	const [autoPollStatus, setAutoPollStatus] = useState<AutoPollStatus>({
		lastPollAt: null,
		lastPollResult: null,
	});
	const [telegramConfig, setTelegramConfig] = useState<TelegramConfigStatus>(
		EMPTY_TELEGRAM_CONFIG,
	);
	const [youtubeCookiesStatus, setYoutubeCookiesStatus] =
		useState<YouTubeCookiesStatus>({
			configured: false,
			lineCount: 0,
		});
	const [mixcloudCookiesStatus, setMixcloudCookiesStatus] =
		useState<MixcloudCookiesStatus>({
			configured: false,
			lineCount: 0,
		});

	const refreshSidebarData = useCallback(async () => {
		try {
			const boot = await fetchBootstrap(true);
			setJobs(boot.jobs || []);
			setQueueStats(boot.queueStats);
			setHistory(boot.history || []);
			setHistoryLoaded(true);
			setSettings({ ...DEFAULT_SETTINGS, ...(boot.settings || {}) });
			if (boot.pipelineRuntime) setPipelineRuntime(boot.pipelineRuntime);
			setAutoPollStatus({
				lastPollAt: boot.autoPollState?.lastPollAt || null,
				lastPollResult: boot.autoPollState?.lastPollResult || null,
			});
			if (boot.telegramMeta) setTelegramConfig(boot.telegramMeta);
			setYoutubeCookiesStatus({
				configured: Boolean(
					boot.youtubeCookies && (boot.youtubeCookies.lineCount ?? 0) > 0,
				),
				lineCount: boot.youtubeCookies?.lineCount ?? 0,
				updatedAt: boot.youtubeCookies?.updatedAt,
			});
			setMixcloudCookiesStatus({
				configured: Boolean(
					boot.mixcloudCookies && (boot.mixcloudCookies.lineCount ?? 0) > 0,
				),
				lineCount: boot.mixcloudCookies?.lineCount ?? 0,
				updatedAt: boot.mixcloudCookies?.updatedAt,
			});
		} catch (err) {
			// handled by auth failure listener if 401
			console.debug("refreshSidebarData failed:", err);
		}
	}, []);

	const jobsPollInFlightRef = useRef(false);

	const refreshJobs = useCallback(() => {
		if (jobsPollInFlightRef.current) return;
		jobsPollInFlightRef.current = true;
		// Background polling swallows transient network errors to avoid flashing UI errors.
		void fetchJobs()
			.then((res) => {
				setJobs(res.jobs);
				setQueueStats(res.queueStats);
			})
			.catch((err) => {
				console.debug("refreshJobs poll failed:", err);
			})
			.finally(() => {
				jobsPollInFlightRef.current = false;
			});
	}, []);

	const refreshHistory = useCallback(() => {
		void fetchHistory()
			.then((res) => {
				setHistory(res.history);
				setHistoryLoaded(true);
			})
			.catch((err) => {
				console.debug("refreshHistory failed:", err);
			});
	}, []);

	useEffect(() => {
		if (!authenticated) return;
		void refreshSidebarData();
	}, [authenticated, refreshSidebarData]);

	const activeJobsCount = useMemo(
		() =>
			jobs.filter((j) => j.status !== "completed" && j.status !== "failed")
				.length,
		[jobs],
	);
	const hasActiveJobs = activeJobsCount > 0;

	// Track active job IDs across polls so history only refetches on active -> completed
	// transitions instead of every poll tick.
	const prevActiveIdsRef = useRef<Set<string>>(new Set());

	useEffect(() => {
		if (!authenticated) {
			prevActiveIdsRef.current = new Set();
			return;
		}
		const prevActive = prevActiveIdsRef.current;
		const nextActive = new Set<string>();
		let newlyCompleted = false;
		for (const j of jobs) {
			if (j.status !== "completed" && j.status !== "failed") {
				nextActive.add(j.id);
			} else if (j.status === "completed" && prevActive.has(j.id)) {
				newlyCompleted = true;
			}
		}
		prevActiveIdsRef.current = nextActive;
		if (newlyCompleted) {
			refreshHistory();
		}
	}, [authenticated, jobs, refreshHistory]);

	useEffect(() => {
		if (!authenticated || activeTab !== "history") return;
		refreshHistory();
	}, [authenticated, activeTab, refreshHistory]);

	useEffect(() => {
		// Poll only while work is in flight or the jobs tab is visible (and tab is active).
		if (!authenticated || (!hasActiveJobs && activeTab !== "jobs")) return;
		const tick = () => {
			if (!document.hidden) {
				refreshJobs();
			}
		};
		const timer = setInterval(tick, 3500);
		const onVisibilityChange = () => {
			if (!document.hidden) {
				refreshJobs();
			}
		};
		document.addEventListener("visibilitychange", onVisibilityChange);
		return () => {
			clearInterval(timer);
			document.removeEventListener("visibilitychange", onVisibilityChange);
		};
	}, [authenticated, hasActiveJobs, activeTab, refreshJobs]);

	const upsertJob = useCallback((job: PublishJob, stats?: QueueStats) => {
		setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)]);
		setQueueStats(stats);
	}, []);

	const retryJobAction = useCallback(
		async (jobId: string) => {
			const res = await retryJob(jobId);
			upsertJob(res.job, res.queueStats);
			return res;
		},
		[upsertJob],
	);

	const submitJobDetailsAction = useCallback(
		async (jobId: string, details: TracklistDetails) => {
			const res = await submitJobDetails(jobId, details);
			upsertJob(res.job, res.queueStats);
			return res;
		},
		[upsertJob],
	);

	const deleteJobAction = useCallback(async (jobId: string) => {
		const res = await deleteJob(jobId);
		setJobs(res.jobs);
	}, []);

	const clearFinishedJobsAction = useCallback(async () => {
		const res = await clearFinishedJobsApi();
		setJobs(res.jobs);
	}, []);

	const extractToCaptionAction = useCallback(async (tracklistId: string) => {
		const res = await extractTracklistToAudioCaption(tracklistId);
		setHistory(res.history);
		setHistoryLoaded(true);
		return res;
	}, []);

	const moveToCommentsAction = useCallback(async (tracklistId: string) => {
		const res = await moveTracklistToComments(tracklistId);
		setHistory(res.history);
		setHistoryLoaded(true);
		return res;
	}, []);

	const deleteHistoryAction = useCallback(
		async (tracklistId: string, deleteFromTelegram = false) => {
			const res = await deleteHistoryRecord(tracklistId, deleteFromTelegram);
			setHistory(res.history);
			setHistoryLoaded(true);
			if (res.jobs) setJobs(res.jobs);
			return res;
		},
		[],
	);

	const clearHistoryAction = useCallback(async () => {
		const res = await clearHistoryApi();
		setHistory(res.history);
		setHistoryLoaded(true);
		if (res.jobs) setJobs(res.jobs);
		return res;
	}, []);

	const saveTelegramAction = useCallback(
		async (payload: { channelId: string }) => {
			const res = await saveAndVerifyTelegramConfig(payload);
			setTelegramConfig(res.config);
			return res.verified;
		},
		[],
	);

	const saveYouTubeCookiesAction = useCallback(async (content: string) => {
		const res = await saveYouTubeCookies(content);
		setYoutubeCookiesStatus(res.cookies);
		return res.cookies;
	}, []);

	const deleteYouTubeCookiesAction = useCallback(async () => {
		const res = await deleteYouTubeCookies();
		setYoutubeCookiesStatus(res.cookies);
		return res.cookies;
	}, []);

	const saveMixcloudCookiesAction = useCallback(async (content: string) => {
		const res = await saveMixcloudCookies(content);
		setMixcloudCookiesStatus(res.cookies);
		return res.cookies;
	}, []);

	const deleteMixcloudCookiesAction = useCallback(async () => {
		const res = await deleteMixcloudCookies();
		setMixcloudCookiesStatus(res.cookies);
		return res.cookies;
	}, []);

	const saveSettingsAction = useCallback(
		async (patch: Partial<AppSettings>) => {
			const res = await saveSettings(patch);
			setSettings(res.settings);
			if (res.pipelineRuntime) setPipelineRuntime(res.pipelineRuntime);
		},
		[],
	);

	const triggerPollAction = useCallback(async () => {
		const res = await triggerAutoPollNow();
		setAutoPollStatus({
			lastPollAt: res.lastPollAt,
			lastPollResult: res.lastPollResult,
		});
		return res;
	}, []);

	const resetWorkspaceData = useCallback(() => {
		setJobs([]);
		setHistory([]);
		setHistoryLoaded(false);
		setQueueStats(undefined);
	}, []);

	return {
		jobs,
		queueStats,
		activeJobsCount,
		history,
		setHistory,
		historyLoaded,
		settings,
		pipelineRuntime,
		autoPollStatus,
		telegramConfig,
		setTelegramConfig,
		youtubeCookiesStatus,
		mixcloudCookiesStatus,
		refreshSidebarData,
		refreshJobs,
		upsertJob,
		retryJobAction,
		submitJobDetailsAction,
		deleteJobAction,
		clearFinishedJobsAction,
		extractToCaptionAction,
		moveToCommentsAction,
		deleteHistoryAction,
		clearHistoryAction,
		saveTelegramAction,
		saveYouTubeCookiesAction,
		deleteYouTubeCookiesAction,
		saveMixcloudCookiesAction,
		deleteMixcloudCookiesAction,
		saveSettingsAction,
		triggerPollAction,
		resetWorkspaceData,
	};
}
