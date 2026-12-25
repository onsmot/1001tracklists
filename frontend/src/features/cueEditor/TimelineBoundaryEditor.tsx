import {
	AudioWaveform,
	ChevronLeft,
	ChevronRight,
	Pause,
	Play,
	Plus,
	Trash2,
	Undo2,
	ZoomIn,
	ZoomOut,
} from "lucide-react";
import {
	useCallback,
	useEffect,
	useMemo,
	useRef,
	useState,
} from "react";
import { formatDuration } from "../../shared/utils/format.ts";
import {
	formatCueSeconds,
	parseCueTextToSeconds,
} from "../../shared/utils/tracks.ts";
import {
	type EditorTrack,
	distributeEvenly,
	makeTrackUid,
	moveBoundary,
} from "./cueUtils.ts";

interface TimelineBoundaryEditorProps {
	tracks: EditorTrack[];
	durationSeconds: number;
	serverAudioUrl?: string | null;
	serverWaveformPeaks?: number[] | null;
	isAnalyzing?: boolean;
	onRequestAnalyze?: () => void;
	onChangeTracks: (next: EditorTrack[]) => void;
	onDurationChange: (nextSeconds: number) => void;
	onAudioFileNameChange?: (name: string) => void;
}

const ZOOM_LEVELS = [1, 2, 4, 8] as const;

export function TimelineBoundaryEditor({
	tracks,
	durationSeconds,
	serverAudioUrl,
	serverWaveformPeaks,
	isAnalyzing = false,
	onRequestAnalyze,
	onChangeTracks,
	onDurationChange,
	onAudioFileNameChange,
}: TimelineBoundaryEditorProps) {
	const [zoom, setZoom] = useState<(typeof ZOOM_LEVELS)[number]>(1);
	const [selectedIndex, setSelectedIndex] = useState<number>(0);
	const [draggingIndex, setDraggingIndex] = useState<number | null>(null);
	const [undoStack, setUndoStack] = useState<EditorTrack[][]>([]);

	// Local audio playback + Web Audio waveform peaks (or server-cached stream/peaks)
	const [localAudioUrl, setLocalAudioUrl] = useState<string | null>(null);
	const [audioFileName, setAudioFileName] = useState<string>("");
	const [localPeaks, setLocalPeaks] = useState<number[] | null>(null);
	const [waveformLoading, setWaveformLoading] = useState(false);
	const [isPlaying, setIsPlaying] = useState(false);
	const [currentTime, setCurrentTime] = useState(0);
	const [audioError, setAudioError] = useState<string | null>(null);
	const [audioPromptOpen, setAudioPromptOpen] = useState(false);
	const [activeFragmentIdx, setActiveFragmentIdx] = useState<number | null>(null);

	const audioUrl = localAudioUrl || serverAudioUrl || null;
	const waveformPeaks = localAudioUrl ? localPeaks : (serverWaveformPeaks ?? localPeaks);

	// Inline timecode text drafts keyed by track uid
	const [cueDrafts, setCueDrafts] = useState<Record<string, string>>({});

	const timelineInnerRef = useRef<HTMLDivElement | null>(null);
	const canvasRef = useRef<HTMLCanvasElement | null>(null);
	const audioRef = useRef<HTMLAudioElement | null>(null);
	const audioFileInputRef = useRef<HTMLInputElement | null>(null);
	const playerBarRef = useRef<HTMLDivElement | null>(null);
	const tracksBeforeDragRef = useRef<EditorTrack[] | null>(null);
	const stopAtSecondsRef = useRef<number | null>(null);

	const safeDuration = Math.max(
		60,
		durationSeconds,
		tracks.length > 0 ? tracks[tracks.length - 1].startSeconds + 1 : 60,
	);

	// Revoke local blob object URL when unmounting or changing file.
	useEffect(() => {
		return () => {
			if (localAudioUrl?.startsWith("blob:")) URL.revokeObjectURL(localAudioUrl);
		};
	}, [localAudioUrl]);

	// Reset playback position when switching to a different audio source.
	useEffect(() => {
		setCurrentTime(0);
		setIsPlaying(false);
		setAudioError(null);
		setActiveFragmentIdx(null);
		stopAtSecondsRef.current = null;
		if (audioUrl) setAudioPromptOpen(false);
	}, [audioUrl]);

	// Keep canvas waveform synced with peaks, zoom, and container width.
	useEffect(() => {
		const canvas = canvasRef.current;
		if (!canvas || !waveformPeaks || waveformPeaks.length === 0) return;
		const dpr = window.devicePixelRatio || 1;
		const width = Math.max(300, canvas.clientWidth);
		const height = Math.max(40, canvas.clientHeight);
		canvas.width = Math.floor(width * dpr);
		canvas.height = Math.floor(height * dpr);
		const ctx = canvas.getContext("2d");
		if (!ctx) return;
		ctx.scale(dpr, dpr);
		ctx.clearRect(0, 0, width, height);

		const isDark = document.documentElement.classList.contains("dark");
		ctx.fillStyle = isDark
			? "rgba(148, 163, 184, 0.35)"
			: "rgba(100, 116, 139, 0.32)";

		const count = waveformPeaks.length;
		const barStep = width / count;
		const barWidth = Math.max(1, barStep * 0.65);
		const midY = height / 2;

		for (let i = 0; i < count; i += 1) {
			const amp = Math.max(0.04, waveformPeaks[i]);
			const barH = amp * (height - 8);
			ctx.fillRect(i * barStep, midY - barH / 2, barWidth, barH);
		}
	}, [waveformPeaks, zoom]);

	const pushUndo = useCallback((snapshot: EditorTrack[]) => {
		setUndoStack((prev) => [...prev.slice(-19), snapshot]);
	}, []);

	const handleUndo = useCallback(() => {
		setUndoStack((prev) => {
			if (prev.length === 0) return prev;
			const last = prev[prev.length - 1];
			onChangeTracks(last);
			return prev.slice(0, -1);
		});
	}, [onChangeTracks]);

	// Keyboard shortcut: Ctrl+Z / Cmd+Z for undo
	useEffect(() => {
		const onKey = (e: KeyboardEvent) => {
			if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z" && !e.shiftKey) {
				const tag = (e.target as HTMLElement | null)?.tagName;
				if (tag === "INPUT" || tag === "TEXTAREA") return;
				if (undoStack.length > 0) {
					e.preventDefault();
					handleUndo();
				}
			}
		};
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	}, [handleUndo, undoStack.length]);

	const handlePickAudioFile = async (
		e: React.ChangeEvent<HTMLInputElement>,
	) => {
		const file = e.target.files?.[0];
		e.target.value = "";
		if (!file) return;

		if (localAudioUrl?.startsWith("blob:")) URL.revokeObjectURL(localAudioUrl);
		const nextUrl = URL.createObjectURL(file);
		setLocalAudioUrl(nextUrl);
		setAudioFileName(file.name);
		onAudioFileNameChange?.(file.name);
		setCurrentTime(0);
		setIsPlaying(false);
		setLocalPeaks(null);

		// Decode waveform asynchronously (skip very large > 250 MB files to keep browser memory safe).
		if (file.size <= 250 * 1024 * 1024) {
			setWaveformLoading(true);
			try {
				const buffer = await file.arrayBuffer();
				const AudioCtx =
					window.AudioContext ||
					(window as unknown as { webkitAudioContext: typeof AudioContext })
						.webkitAudioContext;
				const ctx = new AudioCtx();
				const decoded = await ctx.decodeAudioData(buffer);
				const channel = decoded.getChannelData(0);
				const buckets = 360;
				const blockSize = Math.max(1, Math.floor(channel.length / buckets));
				const peaks: number[] = [];
				let maxPeak = 0.001;
				for (let i = 0; i < buckets; i += 1) {
					const start = i * blockSize;
					const end = Math.min(channel.length, start + blockSize);
					let localMax = 0;
					const step = Math.max(1, Math.floor((end - start) / 400));
					for (let j = start; j < end; j += step) {
						const v = Math.abs(channel[j]);
						if (v > localMax) localMax = v;
					}
					if (localMax > maxPeak) maxPeak = localMax;
					peaks.push(localMax);
				}
				setLocalPeaks(peaks.map((p) => p / maxPeak));
				onDurationChange(Math.max(60, Math.round(decoded.duration)));
				await ctx.close();
			} catch {
				// Audio playback still works via <audio> even if Web Audio decode fails.
				setLocalPeaks(null);
			} finally {
				setWaveformLoading(false);
			}
		}
	};

	const seekTo = useCallback(
		(sec: number) => {
			const clamped = Math.max(0, Math.min(safeDuration, sec));
			setCurrentTime(clamped);
			if (audioRef.current) {
				audioRef.current.currentTime = clamped;
			}
		},
		[safeDuration],
	);

	const notifyAudioMissing = useCallback(() => {
		setAudioPromptOpen(true);
		playerBarRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
	}, []);

	const togglePlayFullSet = () => {
		if (!audioUrl) {
			notifyAudioMissing();
			return;
		}
		const el = audioRef.current;
		if (!el) return;
		stopAtSecondsRef.current = null;
		setActiveFragmentIdx(null);
		if (el.paused) {
			if (el.currentTime >= safeDuration - 1) {
				el.currentTime = 0;
				setCurrentTime(0);
			}
			setAudioError(null);
			void el.play().catch(() => {
				setAudioError("Браузер не смог начать воспроизведение. Попробуйте ещё раз или подключите локальный MP3.");
			});
		} else {
			el.pause();
		}
	};

	const playTrackFragment = (idx: number) => {
		if (!audioUrl) {
			notifyAudioMissing();
			return;
		}
		const el = audioRef.current;
		const tr = tracks[idx];
		if (!el || !tr) return;
		if (activeFragmentIdx === idx && !el.paused) {
			el.pause();
			return;
		}
		const endSec =
			idx + 1 < tracks.length ? tracks[idx + 1].startSeconds : safeDuration;
		setSelectedIndex(idx);
		setActiveFragmentIdx(idx);
		stopAtSecondsRef.current = endSec;
		setAudioError(null);
		seekTo(tr.startSeconds);
		void el.play().catch(() => {
			setAudioError("Не удалось воспроизвести фрагмент. Попробуйте подключить локальный MP3.");
		});
	};

	const playTransitionPreview = (idx: number) => {
		if (!audioUrl) {
			notifyAudioMissing();
			return;
		}
		const el = audioRef.current;
		const tr = tracks[idx];
		if (!el || !tr) return;
		setSelectedIndex(idx);
		setActiveFragmentIdx(null);
		stopAtSecondsRef.current = null;
		setAudioError(null);
		seekTo(Math.max(0, tr.startSeconds - 5));
		void el.play().catch(() => {
			setAudioError("Не удалось воспроизвести переход.");
		});
	};

	const pointerToSeconds = useCallback(
		(clientX: number): number => {
			const rect = timelineInnerRef.current?.getBoundingClientRect();
			if (!rect || rect.width <= 0) return 0;
			const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
			return ratio * safeDuration;
		},
		[safeDuration],
	);

	const handleBoundaryPointerDown = (
		e: React.PointerEvent<HTMLButtonElement>,
		boundaryIndex: number,
	) => {
		e.stopPropagation();
		e.preventDefault();
		e.currentTarget.setPointerCapture(e.pointerId);
		tracksBeforeDragRef.current = tracks;
		setDraggingIndex(boundaryIndex);
		setSelectedIndex(boundaryIndex);
	};

	const handleBoundaryPointerMove = (
		e: React.PointerEvent<HTMLButtonElement>,
		boundaryIndex: number,
	) => {
		if (draggingIndex !== boundaryIndex) return;
		const sec = pointerToSeconds(e.clientX);
		const next = moveBoundary(tracks, boundaryIndex, sec, safeDuration);
		if (next !== tracks) onChangeTracks(next);
	};

	const handleBoundaryPointerUp = (
		e: React.PointerEvent<HTMLButtonElement>,
		boundaryIndex: number,
	) => {
		if (draggingIndex !== boundaryIndex) return;
		try {
			e.currentTarget.releasePointerCapture(e.pointerId);
		} catch {
			// ignore if already released
		}
		if (
			tracksBeforeDragRef.current &&
			tracksBeforeDragRef.current !== tracks
		) {
			pushUndo(tracksBeforeDragRef.current);
		}
		tracksBeforeDragRef.current = null;
		setDraggingIndex(null);
	};

	const handleBoundaryKeyDown = (
		e: React.KeyboardEvent<HTMLButtonElement>,
		boundaryIndex: number,
	) => {
		if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
		e.preventDefault();
		const step = e.shiftKey ? 10 : 1;
		const delta = e.key === "ArrowRight" ? step : -step;
		pushUndo(tracks);
		const next = moveBoundary(
			tracks,
			boundaryIndex,
			tracks[boundaryIndex].startSeconds + delta,
			safeDuration,
		);
		onChangeTracks(next);
	};

	const handleNudgeSelected = (delta: number) => {
		if (selectedIndex <= 0 || selectedIndex >= tracks.length) return;
		pushUndo(tracks);
		onChangeTracks(
			moveBoundary(
				tracks,
				selectedIndex,
				tracks[selectedIndex].startSeconds + delta,
				safeDuration,
			),
		);
	};

	const handleSnapToPlayhead = (idx: number) => {
		if (idx <= 0 || !audioUrl) return;
		pushUndo(tracks);
		onChangeTracks(moveBoundary(tracks, idx, currentTime, safeDuration));
	};

	const handleUpdateCueInput = (track: EditorTrack, idx: number, raw: string) => {
		setCueDrafts((prev) => ({ ...prev, [track.uid]: raw }));
		const parsed = parseCueTextToSeconds(raw);
		if (parsed === null || idx === 0) return;
		onChangeTracks(moveBoundary(tracks, idx, parsed, safeDuration));
	};

	const handleCommitCueInput = (track: EditorTrack, idx: number) => {
		const draft = cueDrafts[track.uid];
		setCueDrafts((prev) => {
			const next = { ...prev };
			delete next[track.uid];
			return next;
		});
		if (draft === undefined || idx === 0) return;
		const parsed = parseCueTextToSeconds(draft);
		if (parsed !== null && parsed !== track.startSeconds) {
			pushUndo(tracks);
			onChangeTracks(moveBoundary(tracks, idx, parsed, safeDuration));
		}
	};

	const handleUpdateTitle = (idx: number, title: string) => {
		onChangeTracks(tracks.map((t, i) => (i === idx ? { ...t, title } : t)));
	};

	const handleRemoveTrack = (idx: number) => {
		if (tracks.length <= 1) return;
		pushUndo(tracks);
		const next = tracks.filter((_, i) => i !== idx);
		if (next.length > 0) next[0] = { ...next[0], startSeconds: 0 };
		onChangeTracks(next);
		setSelectedIndex((prev) => Math.max(0, Math.min(prev, next.length - 1)));
	};

	const handleAddTrack = () => {
		pushUndo(tracks);
		const lastStart = tracks.length > 0 ? tracks[tracks.length - 1].startSeconds : 0;
		const startSeconds = Math.min(
			safeDuration - 1,
			Math.round((lastStart + safeDuration) / 2),
		);
		const next: EditorTrack[] = [
			...tracks,
			{
				uid: makeTrackUid(),
				position: String(tracks.length + 1).padStart(2, "0"),
				title: "Новый трек",
				startSeconds: Math.max(lastStart + 1, startSeconds),
			},
		];
		onChangeTracks(next);
		setSelectedIndex(next.length - 1);
	};

	const rulerTicks = useMemo(() => {
		const step =
			safeDuration / zoom > 5400
				? 900
				: safeDuration / zoom > 2400
					? 600
					: safeDuration / zoom > 900
						? 300
						: 60;
		const ticks: number[] = [];
		for (let t = 0; t <= safeDuration; t += step) {
			ticks.push(t);
		}
		return ticks;
	}, [safeDuration, zoom]);

	const zoomIdx = ZOOM_LEVELS.indexOf(zoom);
	const playheadPct = Math.max(0, Math.min(100, (currentTime / safeDuration) * 100));

	return (
		<div className="space-y-4">
			{/* Audio + Timeline controls */}
			<div className="flex flex-wrap items-center justify-between gap-3">
				<div className="flex flex-wrap items-center gap-2">
					<input
						ref={audioFileInputRef}
						type="file"
						accept="audio/*"
						onChange={(e) => void handlePickAudioFile(e)}
						className="hidden"
					/>
					<button
						type="button"
						onClick={() => audioFileInputRef.current?.click()}
						className="h-9 px-3 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 inline-flex items-center gap-2 transition-colors whitespace-nowrap shrink-0"
					>
						<AudioWaveform className="w-3.5 h-3.5 text-sky-500" />
						{audioFileName
							? "Сменить аудио"
							: serverAudioUrl
								? "Заменить на локальное аудио"
								: "Подключить аудио (волна)"}
					</button>

					{waveformLoading && (
						<span className="text-xs text-slate-500 dark:text-slate-400">
							Строим волну...
						</span>
					)}
					{!waveformLoading && (audioFileName || serverAudioUrl) && (
						<span className="text-xs text-slate-500 dark:text-slate-400 truncate max-w-[220px]">
							{audioFileName || "Аудио кэшировано на сервере"}
						</span>
					)}
				</div>

				<div className="flex flex-wrap items-center gap-2">
					{selectedIndex > 0 && selectedIndex < tracks.length && (
						<div className="inline-flex items-center rounded-lg border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] overflow-hidden">
							<button
								type="button"
								onClick={() => handleNudgeSelected(-5)}
								className="h-9 px-2.5 text-xs font-mono tabular-nums text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors"
								title="Сдвинуть выбранную границу на -5 сек"
							>
								-5с
							</button>
							<button
								type="button"
								onClick={() => handleNudgeSelected(-1)}
								className="h-9 px-2 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 border-x border-slate-200 dark:border-white/10 transition-colors"
								title="Сдвинуть выбранную границу на -1 сек"
							>
								<ChevronLeft className="w-3.5 h-3.5" />
							</button>
							<span className="px-2.5 text-xs font-mono tabular-nums text-sky-600 dark:text-sky-400">
								#{String(selectedIndex + 1).padStart(2, "0")}{" "}
								{formatCueSeconds(tracks[selectedIndex].startSeconds)}
							</span>
							<button
								type="button"
								onClick={() => handleNudgeSelected(1)}
								className="h-9 px-2 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 border-x border-slate-200 dark:border-white/10 transition-colors"
								title="Сдвинуть выбранную границу на +1 сек"
							>
								<ChevronRight className="w-3.5 h-3.5" />
							</button>
							<button
								type="button"
								onClick={() => handleNudgeSelected(5)}
								className="h-9 px-2.5 text-xs font-mono tabular-nums text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 transition-colors"
								title="Сдвинуть выбранную границу на +5 сек"
							>
								+5с
							</button>
						</div>
					)}

					<button
						type="button"
						onClick={() => {
							pushUndo(tracks);
							onChangeTracks(distributeEvenly(tracks, safeDuration));
						}}
						className="h-9 px-3 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 transition-colors whitespace-nowrap shrink-0"
					>
						Равномерно
					</button>

					<button
						type="button"
						onClick={handleUndo}
						disabled={undoStack.length === 0}
						className="h-9 px-2.5 rounded-lg text-xs font-medium bg-white dark:bg-[#121721] hover:bg-slate-100 dark:hover:bg-white/5 disabled:opacity-35 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 inline-flex items-center gap-1 transition-colors whitespace-nowrap shrink-0"
						title="Отменить последнее изменение (Ctrl+Z)"
					>
						<Undo2 className="w-3.5 h-3.5" />
					</button>

					<div className="inline-flex items-center rounded-lg border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] overflow-hidden">
						<button
							type="button"
							disabled={zoomIdx <= 0}
							onClick={() => setZoom(ZOOM_LEVELS[Math.max(0, zoomIdx - 1)])}
							className="h-9 px-2.5 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 disabled:opacity-35 transition-colors"
							aria-label="Уменьшить масштаб"
						>
							<ZoomOut className="w-3.5 h-3.5" />
						</button>
						<span className="px-2 text-xs font-mono tabular-nums text-slate-700 dark:text-slate-300 border-x border-slate-200 dark:border-white/10">
							{zoom}x
						</span>
						<button
							type="button"
							disabled={zoomIdx >= ZOOM_LEVELS.length - 1}
							onClick={() =>
								setZoom(
									ZOOM_LEVELS[Math.min(ZOOM_LEVELS.length - 1, zoomIdx + 1)],
								)
							}
							className="h-9 px-2.5 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 disabled:opacity-35 transition-colors"
							aria-label="Увеличить масштаб"
						>
							<ZoomIn className="w-3.5 h-3.5" />
						</button>
					</div>
				</div>
			</div>

			{/* Always-visible player bar for whole set & fragment status */}
			<div
				ref={playerBarRef}
				className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] p-3 space-y-2.5"
			>
				<div className="flex flex-wrap items-center gap-3">
					<button
						type="button"
						onClick={togglePlayFullSet}
						className={`h-9 px-4 rounded-lg text-xs font-medium inline-flex items-center gap-2 transition-colors whitespace-nowrap shrink-0 ${
							audioUrl
								? "bg-sky-500 hover:bg-sky-400 text-white"
								: "bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200"
						}`}
					>
						{isPlaying && activeFragmentIdx === null ? (
							<Pause className="w-3.5 h-3.5" />
						) : (
							<Play className="w-3.5 h-3.5" />
						)}
						{isPlaying && activeFragmentIdx === null ? "Пауза" : "Играть сет"}
					</button>

					<span className="text-xs font-mono tabular-nums text-slate-600 dark:text-slate-300 whitespace-nowrap shrink-0">
						{formatCueSeconds(currentTime) || "00:00"} /{" "}
						{formatDuration(safeDuration)}
					</span>

					<input
						type="range"
						min={0}
						max={safeDuration}
						step={1}
						value={Math.min(safeDuration, Math.round(currentTime))}
						disabled={!audioUrl}
						onChange={(e) => {
							stopAtSecondsRef.current = null;
							setActiveFragmentIdx(null);
							seekTo(Number(e.target.value));
						}}
						aria-label="Позиция воспроизведения сета"
						className="flex-1 min-w-[140px] accent-sky-500 disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
					/>

					{activeFragmentIdx !== null && tracks[activeFragmentIdx] && (
						<button
							type="button"
							onClick={() => {
								stopAtSecondsRef.current = null;
								setActiveFragmentIdx(null);
							}}
							className="text-[11px] font-mono tabular-nums px-2 py-1 rounded-md bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300 hover:bg-sky-100 dark:hover:bg-sky-500/25 transition-colors whitespace-nowrap shrink-0"
							title="Убрать ограничение фрагмента и продолжить воспроизведение всего сета"
						>
							Фрагмент #{String(activeFragmentIdx + 1).padStart(2, "0")} · до{" "}
							{formatCueSeconds(
								activeFragmentIdx + 1 < tracks.length
									? tracks[activeFragmentIdx + 1].startSeconds
									: safeDuration,
							)}
						</button>
					)}
				</div>

				{audioError && (
					<div className="text-xs text-red-600 dark:text-red-400">
						{audioError}
					</div>
				)}

				{!audioUrl && (audioPromptOpen || !serverAudioUrl) && (
					<div
						className={`flex flex-wrap items-center justify-between gap-2 pt-2 border-t text-xs ${
							audioPromptOpen
								? "border-amber-200 dark:border-amber-500/30 text-amber-800 dark:text-amber-200"
								: "border-slate-100 dark:border-white/5 text-slate-500 dark:text-slate-400"
						}`}
					>
						<span>
							Для прослушивания сета и фрагментов нужно кэшированное аудио с сервера или локальный MP3-файл.
						</span>
						<div className="flex flex-wrap items-center gap-2">
							{onRequestAnalyze && (
								<button
									type="button"
									disabled={isAnalyzing}
									onClick={onRequestAnalyze}
									className="h-8 px-3 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors whitespace-nowrap"
								>
									{isAnalyzing ? "Скачивание и анализ..." : "Скачать аудио и проанализировать"}
								</button>
							)}
							<button
								type="button"
								onClick={() => audioFileInputRef.current?.click()}
								className="h-8 px-3 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors whitespace-nowrap"
							>
								Выбрать MP3 с диска
							</button>
						</div>
					</div>
				)}
			</div>

			{audioUrl && (
				<audio
					ref={audioRef}
					src={audioUrl}
					preload="metadata"
					onLoadedMetadata={(e) => {
						const d = e.currentTarget.duration;
						if (Number.isFinite(d) && d > 10) {
							onDurationChange(Math.round(d));
						}
					}}
					onTimeUpdate={(e) => {
						const now = e.currentTarget.currentTime;
						setCurrentTime(now);
						if (
							stopAtSecondsRef.current !== null &&
							now >= stopAtSecondsRef.current
						) {
							e.currentTarget.pause();
							stopAtSecondsRef.current = null;
							setActiveFragmentIdx(null);
						}
					}}
					onPlay={() => setIsPlaying(true)}
					onPause={() => setIsPlaying(false)}
					onEnded={() => {
						setIsPlaying(false);
						setActiveFragmentIdx(null);
						stopAtSecondsRef.current = null;
					}}
					onError={() => {
						setIsPlaying(false);
						setAudioError(
							"Не удалось загрузить аудио с сервера. Попробуйте переанализировать сет или выбрать MP3 с диска.",
						);
					}}
					className="hidden"
				/>
			)}

			{/* Interactive scrollable timeline */}
			<div className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] overflow-hidden">
				<div className="px-4 py-2 border-b border-slate-200 dark:border-white/10 flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
					<span>
						Перетаскивайте вертикальные линии между треками, чтобы двигать таймкоды
					</span>
					<span className="font-mono tabular-nums whitespace-nowrap shrink-0 ml-3">
						{tracks.length} тр. · {formatDuration(safeDuration)}
					</span>
				</div>

				<div className="overflow-x-auto">
					<div
						ref={timelineInnerRef}
						style={{ width: `${zoom * 100}%`, minWidth: "100%" }}
						className="relative select-none"
					>
						{/* Time Ruler */}
						<div
							className="relative h-7 border-b border-slate-200 dark:border-white/10 bg-slate-50 dark:bg-[#0B0E14] cursor-pointer"
							onClick={(e) => {
								if (audioUrl) seekTo(pointerToSeconds(e.clientX));
							}}
						>
							{rulerTicks.map((t) => {
								const pct = (t / safeDuration) * 100;
								return (
									<div
										key={t}
										style={{ left: `${pct}%` }}
										className="absolute top-0 bottom-0 flex flex-col justify-end pointer-events-none"
									>
										<span className="pl-1 pb-0.5 text-[10px] font-mono tabular-nums text-slate-500 dark:text-slate-400 whitespace-nowrap">
											{formatCueSeconds(t) || "00:00"}
										</span>
										<div className="w-px h-1.5 bg-slate-300 dark:bg-white/20" />
									</div>
								);
							})}
						</div>

						{/* Track segments + optional waveform + draggable handles */}
						<div
							className="relative h-28 bg-slate-50/70 dark:bg-[#0B0E14]/70 cursor-pointer"
							onClick={(e) => {
								if (audioUrl && draggingIndex === null) {
									seekTo(pointerToSeconds(e.clientX));
								}
							}}
						>
							{waveformPeaks && (
								<canvas
									ref={canvasRef}
									className="absolute inset-0 w-full h-full pointer-events-none opacity-80"
								/>
							)}

							{tracks.map((tr, idx) => {
								const endSec =
									idx + 1 < tracks.length
										? tracks[idx + 1].startSeconds
										: safeDuration;
								const leftPct = (tr.startSeconds / safeDuration) * 100;
								const widthPct = Math.max(0.2, ((endSec - tr.startSeconds) / safeDuration) * 100);
								const isSelected = selectedIndex === idx;
								const isEven = idx % 2 === 0;
								return (
									<div
										key={tr.uid}
										style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
										onClick={(e) => {
											e.stopPropagation();
											setSelectedIndex(idx);
											if (audioUrl) seekTo(pointerToSeconds(e.clientX));
										}}
										title={`${String(idx + 1).padStart(2, "0")}. ${tr.title} (${formatCueSeconds(tr.startSeconds) || "00:00"} — ${formatCueSeconds(endSec)})`}
										className={`absolute top-0 bottom-0 px-1.5 py-2 flex flex-col justify-between overflow-hidden border-r border-slate-300/60 dark:border-white/10 transition-colors ${
											isSelected
												? "bg-sky-500/20 dark:bg-sky-500/25"
												: isEven
													? "bg-slate-200/45 dark:bg-white/[0.04] hover:bg-sky-500/10"
													: "bg-slate-100/45 dark:bg-white/[0.015] hover:bg-sky-500/10"
										}`}
									>
										<div className="text-[11px] font-mono tabular-nums font-medium text-slate-700 dark:text-slate-200 truncate pointer-events-none">
											{String(idx + 1).padStart(2, "0")}
										</div>
										<div className="text-[10px] leading-tight text-slate-600 dark:text-slate-300 truncate pointer-events-none">
											{tr.title}
										</div>
									</div>
								);
							})}

							{/* Playhead */}
							{audioUrl && (
								<div
									style={{ left: `${playheadPct}%` }}
									className="absolute top-0 bottom-0 w-0.5 bg-amber-500 pointer-events-none z-20"
								/>
							)}

							{/* Draggable boundary handles (for tracks 1..N-1) */}
							{tracks.map((tr, idx) => {
								if (idx === 0) return null;
								const leftPct = (tr.startSeconds / safeDuration) * 100;
								const isDragging = draggingIndex === idx;
								const isSelected = selectedIndex === idx;
								return (
									<button
										key={`handle-${tr.uid}`}
										type="button"
										aria-label={`Граница трека ${idx + 1}: ${formatCueSeconds(tr.startSeconds) || "00:00"}`}
										style={{ left: `${leftPct}%` }}
										onPointerDown={(e) => handleBoundaryPointerDown(e, idx)}
										onPointerMove={(e) => handleBoundaryPointerMove(e, idx)}
										onPointerUp={(e) => handleBoundaryPointerUp(e, idx)}
										onPointerCancel={(e) => handleBoundaryPointerUp(e, idx)}
										onKeyDown={(e) => handleBoundaryKeyDown(e, idx)}
										onClick={(e) => {
											e.stopPropagation();
											setSelectedIndex(idx);
										}}
										className="group absolute top-0 bottom-0 -translate-x-1/2 w-4 flex items-center justify-center cursor-ew-resize touch-none z-30 focus:outline-none"
									>
										<span
											className={`block h-full transition-colors ${
												isDragging
													? "w-0.5 bg-sky-400 shadow-[0_0_0_2px_rgba(56,189,248,0.3)]"
													: isSelected
														? "w-0.5 bg-sky-500"
														: "w-px bg-slate-500/70 dark:bg-slate-400/70 group-hover:w-0.5 group-hover:bg-sky-500 group-focus-visible:w-0.5 group-focus-visible:bg-sky-500"
											}`}
										/>
										<span
											className={`absolute top-1/2 -translate-y-1/2 w-2.5 h-6 rounded-sm border transition-opacity ${
												isDragging
													? "opacity-100 bg-sky-500 border-sky-200"
													: isSelected
														? "opacity-100 bg-sky-500 border-white dark:border-[#0B0E14]"
														: "opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100 bg-white dark:bg-[#1E293B] border-sky-500"
											}`}
										/>
										{(isDragging || isSelected) && (
											<span className="absolute -top-6 left-1/2 -translate-x-1/2 px-1.5 py-0.5 rounded text-[10px] font-mono tabular-nums bg-slate-900 dark:bg-sky-500 text-white whitespace-nowrap pointer-events-none">
												{formatCueSeconds(tr.startSeconds) || "00:00"}
											</span>
										)}
									</button>
								);
							})}
						</div>
					</div>
				</div>
			</div>

			{/* Tracklist precision table */}
			<div className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] overflow-hidden">
				<div className="overflow-x-auto">
					<table className="w-full text-left border-collapse">
						<thead>
							<tr className="border-b border-slate-200 dark:border-white/10 text-[11px] font-medium text-slate-500 dark:text-slate-400 bg-slate-50 dark:bg-[#0B0E14]">
								<th className="py-2.5 px-3 w-12">#</th>
								<th className="py-2.5 px-3 w-28">Старт</th>
								<th className="py-2.5 px-3 w-24 text-right">Длит.</th>
								<th className="py-2.5 px-3">Трек</th>
								<th className="py-2.5 px-3 w-56 text-right">Действия</th>
							</tr>
						</thead>
						<tbody className="divide-y divide-slate-100 dark:divide-white/5 text-xs">
							{tracks.map((tr, idx) => {
								const nextSec =
									idx + 1 < tracks.length
										? tracks[idx + 1].startSeconds
										: safeDuration;
								const segLen = Math.max(1, nextSec - tr.startSeconds);
								const isSelected = selectedIndex === idx;
								const cueValue =
									cueDrafts[tr.uid] ??
									(formatCueSeconds(tr.startSeconds) || "00:00");
								return (
									<tr
										key={tr.uid}
										onClick={() => setSelectedIndex(idx)}
										className={`transition-colors ${
											isSelected
												? "bg-sky-50/70 dark:bg-sky-500/10"
												: "hover:bg-slate-50 dark:hover:bg-white/[0.02]"
										}`}
									>
										<td className="py-1.5 px-3 font-mono tabular-nums text-slate-500 dark:text-slate-400">
											{String(idx + 1).padStart(2, "0")}
										</td>
										<td className="py-1.5 px-3">
											<input
												type="text"
												value={cueValue}
												disabled={idx === 0}
												onChange={(e) =>
													handleUpdateCueInput(tr, idx, e.target.value)
												}
												onBlur={() => handleCommitCueInput(tr, idx)}
												onKeyDown={(e) => {
													if (e.key === "Enter") {
														handleCommitCueInput(tr, idx);
														e.currentTarget.blur();
													}
												}}
												className="w-24 h-8 px-2 text-xs font-mono tabular-nums rounded-md bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 text-slate-900 dark:text-slate-100 disabled:opacity-60 focus:outline-none focus:border-sky-500"
											/>
										</td>
										<td className="py-1.5 px-3 text-right font-mono tabular-nums text-slate-500 dark:text-slate-400 whitespace-nowrap">
											{formatCueSeconds(segLen) || "00:00"}
										</td>
										<td className="py-1.5 px-3 min-w-[220px]">
											<input
												type="text"
												value={tr.title}
												onChange={(e) => handleUpdateTitle(idx, e.target.value)}
												className="w-full h-8 px-2 text-xs rounded-md bg-transparent hover:bg-slate-100/70 dark:hover:bg-white/5 focus:bg-slate-50 dark:focus:bg-[#0B0E14] border border-transparent focus:border-sky-500 text-slate-900 dark:text-slate-100 focus:outline-none"
											/>
										</td>
										<td className="py-1.5 px-3">
											<div className="flex items-center justify-end gap-1">
												<button
													type="button"
													onClick={(e) => {
														e.stopPropagation();
														playTrackFragment(idx);
													}}
													className={`h-7 px-2 rounded-md inline-flex items-center gap-1 text-[11px] font-medium transition-colors whitespace-nowrap ${
														activeFragmentIdx === idx && isPlaying
															? "bg-sky-500 text-white"
															: audioUrl
																? "text-sky-700 dark:text-sky-300 bg-sky-50 dark:bg-sky-500/15 hover:bg-sky-100 dark:hover:bg-sky-500/25"
																: "text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-white/5 hover:bg-slate-200 dark:hover:bg-white/10"
													}`}
													title={
														audioUrl
															? `Играть фрагмент #${String(idx + 1).padStart(2, "0")} (${formatCueSeconds(tr.startSeconds) || "00:00"} — ${formatCueSeconds(nextSec)})`
															: "Подключите аудио или запустите анализ, чтобы прослушать фрагмент"
													}
													aria-label={
														activeFragmentIdx === idx && isPlaying
															? `Пауза трека ${idx + 1}`
															: `Играть фрагмент трека ${idx + 1}`
													}
												>
													{activeFragmentIdx === idx && isPlaying ? (
														<Pause className="w-3 h-3" />
													) : (
														<Play className="w-3 h-3" />
													)}
												</button>
												<button
													type="button"
													onClick={(e) => {
														e.stopPropagation();
														playTransitionPreview(idx);
													}}
													className={`h-7 px-2 rounded-md text-[11px] font-mono tabular-nums transition-colors whitespace-nowrap ${
														audioUrl
															? "text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-white/10"
															: "text-slate-400 dark:text-slate-500 hover:bg-slate-100 dark:hover:bg-white/5"
													}`}
													title="Послушать переход за 5 сек до начала трека"
												>
													-5с
												</button>
												{audioUrl && idx > 0 && (
													<button
														type="button"
														onClick={(e) => {
															e.stopPropagation();
															handleSnapToPlayhead(idx);
														}}
														className="h-7 px-2 rounded-md text-[11px] text-sky-600 dark:text-sky-400 hover:bg-sky-500/15 transition-colors whitespace-nowrap"
														title="Поставить границу на текущую позицию плеера"
													>
														Курсор
													</button>
												)}
												<button
													type="button"
													disabled={tracks.length <= 1}
													onClick={(e) => {
														e.stopPropagation();
														handleRemoveTrack(idx);
													}}
													className="p-1.5 rounded-md text-slate-400 hover:text-red-500 hover:bg-red-500/10 disabled:opacity-30 transition-colors"
													aria-label="Удалить трек"
												>
													<Trash2 className="w-3.5 h-3.5" />
												</button>
											</div>
										</td>
									</tr>
								);
							})}
						</tbody>
					</table>
				</div>

				<div className="px-3 py-2.5 border-t border-slate-200 dark:border-white/10 flex items-center justify-between">
					<button
						type="button"
						onClick={handleAddTrack}
						className="h-8 px-3 rounded-lg text-xs font-medium text-slate-700 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 inline-flex items-center gap-1.5 transition-colors"
					>
						<Plus className="w-3.5 h-3.5" />
						Добавить трек
					</button>
					<span className="text-[11px] text-slate-400 dark:text-slate-500">
						Стрелки ←/→ двигают выбранную границу на 1с (с Shift — 10с)
					</span>
				</div>
			</div>
		</div>
	);
}
