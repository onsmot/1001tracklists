import {
	Check,
	Copy,
	Download,
	ExternalLink,
	FileCode2,
	Link2,
	Save,
	Terminal,
} from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import type {
	PublishedRecord,
	TracklistDetails,
} from "../../../../contracts/types.ts";
import {
	importTracklistHtml,
	inspectTracklist,
} from "../../shared/api/index.ts";
import { HtmlImportForm } from "../inspector/HtmlImportForm.tsx";
import { fetchCuePoints, saveCuePoints } from "./cueEditorApi.ts";
import {
	buildCueSheetText,
	type EditorTrack,
	extractTracklistIdFromUrl,
	formatHmsStrict,
	normalizeTracksForTimeline,
	parsePastedTracklistText,
	parseSetDurationSeconds,
	toTrackItems,
	triggerTextDownload,
} from "./cueUtils.ts";
import { TimelineBoundaryEditor } from "./TimelineBoundaryEditor.tsx";

interface CueEditorViewProps {
	history: PublishedRecord[];
	initialUrl?: string;
	initialDetails?: TracklistDetails | null;
	onInitialConsumed?: () => void;
	showToast: (text: string, isError?: boolean) => void;
}

export function CueEditorView({
	history,
	initialUrl,
	initialDetails,
	onInitialConsumed,
	showToast,
}: CueEditorViewProps) {
	const [urlInput, setUrlInput] = useState(initialUrl || "");
	const [tracklistId, setTracklistId] = useState("");
	const [tracklistUrl, setTracklistUrl] = useState("");
	const [setTitle, setSetTitle] = useState("");
	const [performer, setPerformer] = useState("");
	const [durationSeconds, setDurationSeconds] = useState(7200);
	const [durationDraft, setDurationDraft] = useState("02:00:00");
	const [audioFileName, setAudioFileName] = useState("source.mp3");
	const [tracks, setTracks] = useState<EditorTrack[]>([]);
	const [sourceNote, setSourceNote] = useState<string | null>(null);

	const [loading, setLoading] = useState(false);
	const [saving, setSaving] = useState(false);
	const [error, setError] = useState<string | null>(null);

	// Fallback import panel (HTML or plain text)
	const [fallbackOpen, setFallbackOpen] = useState(false);
	const [fallbackMode, setFallbackMode] = useState<"html" | "text">("html");
	const [plainTracklistText, setPlainTracklistText] = useState("");
	const [copiedCmd, setCopiedCmd] = useState(false);
	const [showVpsCmd, setShowVpsCmd] = useState(false);

	const applyDuration = useCallback((sec: number) => {
		const safe = Math.max(60, Math.round(sec));
		setDurationSeconds(safe);
		setDurationDraft(formatHmsStrict(safe));
	}, []);

	const applyLoadedDetails = useCallback(
		(details: TracklistDetails, note: string) => {
			setTracklistId(details.id);
			setTracklistUrl(details.url);
			setUrlInput(details.url);
			setSetTitle(details.title || details.setTitle || details.id);
			setPerformer(details.performer || "");
			const parsedDur = parseSetDurationSeconds(details.duration, 7200);
			const normalized = normalizeTracksForTimeline(details.tracks, parsedDur);
			setTracks(normalized.tracks);
			applyDuration(normalized.durationSeconds);
			setSourceNote(
				normalized.hadTimecodes
					? note
					: `${note} · без таймкодов, распределено равномерно`,
			);
			setError(null);
			setFallbackOpen(false);
		},
		[applyDuration],
	);

	// Load pre-selected set if opened from another tab.
	useEffect(() => {
		if (initialDetails) {
			applyLoadedDetails(initialDetails, "Загружено из карточки релиза");
			onInitialConsumed?.();
		} else if (initialUrl) {
			setUrlInput(initialUrl);
			onInitialConsumed?.();
		}
	}, [applyLoadedDetails, initialDetails, initialUrl, onInitialConsumed]);

	const handleLoadUrl = async (rawUrl?: string) => {
		const target = (rawUrl ?? urlInput).trim();
		if (!target) return;
		const parsedId = extractTracklistIdFromUrl(target);
		if (!parsedId) {
			setError(
				"Укажите ссылку вида https://www.1001tracklists.com/tracklist/...",
			);
			return;
		}

		setLoading(true);
		setError(null);
		setSourceNote(null);
		setTracklistId(parsedId);
		setTracklistUrl(target);

		try {
			// 1. Check saved cue points first (e.g. librosa or previous manual edit).
			let savedTitle = "";
			let savedTracks = null;
			try {
				const cp = await fetchCuePoints(parsedId);
				if (cp.cuePoints?.tracks?.length) {
					savedTracks = cp.cuePoints.tracks;
					savedTitle = cp.title || "";
				}
			} catch {
				// 404 is expected when set has no saved cue points yet.
			}

			if (savedTracks) {
				const rec = history.find((h) => h.tracklistId === parsedId);
				setSetTitle(savedTitle || rec?.title || target);
				setPerformer(rec?.performer || "");
				const baseDur = rec?.durationSeconds || 7200;
				const normalized = normalizeTracksForTimeline(savedTracks, baseDur);
				setTracks(normalized.tracks);
				applyDuration(normalized.durationSeconds);
				setSourceNote(
					normalized.hadTimecodes
						? "Загружены сохранённые таймкоды с сервера"
						: "Загружен треклист без таймкодов (распределён равномерно)",
				);
				setFallbackOpen(false);
				return;
			}

			// 2. Otherwise inspect via backend cache/scraper.
			const res = await inspectTracklist(target);
			applyLoadedDetails(res.details, "Загружено с сервера");
		} catch (err) {
			const msg =
				err instanceof Error
					? err.message
					: "Не удалось загрузить треклист напрямую.";
			setError(msg);
			setFallbackOpen(true);
		} finally {
			setLoading(false);
		}
	};

	const handleImportHtml = async (rawHtml: string) => {
		const res = await importTracklistHtml(rawHtml, urlInput.trim() || undefined);
		applyLoadedDetails(res.details, "Импортировано из HTML");
		showToast(`Загружено ${res.details.tracks.length} треков из HTML`);
	};

	const handleImportPlainText = () => {
		const parsed = parsePastedTracklistText(plainTracklistText);
		if (parsed.length === 0) {
			setError("Вставьте хотя бы одну строку с названием трека.");
			return;
		}
		const cleanUrl = urlInput.trim();
		const id =
			tracklistId ||
			extractTracklistIdFromUrl(cleanUrl) ||
			`manual-${Date.now().toString(36)}`;
		setTracklistId(id);
		if (cleanUrl) setTracklistUrl(cleanUrl);
		if (!setTitle) setSetTitle(cleanUrl ? `Сет ${id}` : "Ручной сет");
		const normalized = normalizeTracksForTimeline(parsed, durationSeconds);
		setTracks(normalized.tracks);
		applyDuration(normalized.durationSeconds);
		setSourceNote(
			normalized.hadTimecodes
				? "Загружено из текста"
				: "Загружено из текста (распределено равномерно)",
		);
		setError(null);
		setFallbackOpen(false);
		showToast(`Загружено ${normalized.tracks.length} треков`);
	};

	const handleLoadFromHistory = (record: PublishedRecord) => {
		const normalized = normalizeTracksForTimeline(
			record.tracks || [],
			record.durationSeconds || 7200,
		);
		setTracklistId(record.tracklistId);
		setTracklistUrl(record.tracklistUrl);
		setUrlInput(record.tracklistUrl);
		setSetTitle(record.title);
		setPerformer(record.performer || "");
		setTracks(normalized.tracks);
		applyDuration(normalized.durationSeconds);
		setSourceNote("Загружено из истории канала");
		setError(null);
		setFallbackOpen(normalized.tracks.length === 0);
	};

	const handleSaveToServer = async () => {
		if (!tracklistId || tracks.length === 0) return;
		setSaving(true);
		setError(null);
		try {
			const payloadTracks = toTrackItems(tracks);
			await saveCuePoints(tracklistId, {
				tracks: payloadTracks,
				cueStatus: "manual",
			});
			showToast(
				`Таймкоды сохранены на сервере (${payloadTracks.length} треков)`,
			);
		} catch (err) {
			const msg =
				err instanceof Error ? err.message : "Ошибка сохранения таймкодов";
			setError(msg);
			showToast(msg, true);
		} finally {
			setSaving(false);
		}
	};

	const handleDownloadCue = () => {
		if (tracks.length === 0) return;
		const content = buildCueSheetText({
			title: setTitle || tracklistId || "DJ Set",
			performer,
			tracks,
			audioFileName,
		});
		const safeName = (tracklistId || "tracklist").replace(/[^A-Za-z0-9_-]/g, "_");
		triggerTextDownload(`${safeName}.cue`, content, "text/plain;charset=utf-8");
	};

	const handleDownloadJson = () => {
		if (tracks.length === 0) return;
		const payload = {
			id: tracklistId || "manual",
			url: tracklistUrl || urlInput.trim(),
			title: setTitle || tracklistId || "DJ Set",
			performer,
			durationSeconds,
			tracks: toTrackItems(tracks),
		};
		const safeName = (tracklistId || "analyzed").replace(/[^A-Za-z0-9_-]/g, "_");
		triggerTextDownload(
			`${safeName}.json`,
			JSON.stringify(payload, null, 2),
			"application/json;charset=utf-8",
		);
	};

	const vpsExportCommand = tracklistUrl
		? `cd ~/1001tracklists && docker cp services/plex_export/. setcast:/tmp/plex_export/ && docker exec -e PYTHONPATH=/app:/app/backend setcast python3 /tmp/plex_export/pipeline_one_set.py --url "${tracklistUrl}" --out /tmp/plex_one_set_stage --raw-only`
		: "";

	const handleCopyVpsCmd = async () => {
		if (!vpsExportCommand) return;
		try {
			await navigator.clipboard.writeText(vpsExportCommand);
			setCopiedCmd(true);
			setTimeout(() => setCopiedCmd(false), 2000);
		} catch {
			showToast("Не удалось скопировать команду", true);
		}
	};

	const historyWithTracks = history.filter((r) => (r.tracks?.length || 0) > 0);

	return (
		<div className="space-y-5">
			{/* Top URL Input Form */}
			<section className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] p-4 sm:p-5 space-y-4">
				<div className="flex flex-col sm:flex-row sm:items-end justify-between gap-2">
					<div>
						<h2 className="text-base font-semibold text-slate-900 dark:text-slate-100 font-display">
							Редактор таймкодов
						</h2>
						<p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
							Вставьте ссылку на сет 1001Tracklists и двигайте границы треков мышью или касанием
						</p>
					</div>
					<button
						type="button"
						onClick={() => setFallbackOpen((v) => !v)}
						className="text-xs text-sky-600 dark:text-sky-400 hover:underline self-start sm:self-auto whitespace-nowrap shrink-0"
					>
						{fallbackOpen ? "Скрыть ручной импорт" : "Импорт HTML / текста"}
					</button>
				</div>

				<form
					onSubmit={(e) => {
						e.preventDefault();
						void handleLoadUrl();
					}}
					className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2.5"
				>
					<div className="relative flex-1">
						<Link2 className="w-4 h-4 text-slate-400 dark:text-slate-500 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
						<input
							type="url"
							value={urlInput}
							onChange={(e) => setUrlInput(e.target.value)}
							placeholder="https://www.1001tracklists.com/tracklist/..."
							className="w-full h-10 pl-9 pr-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
						/>
					</div>
					<button
						type="submit"
						disabled={loading || !urlInput.trim()}
						className="h-10 px-5 rounded-lg text-sm font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white transition-colors whitespace-nowrap shrink-0"
					>
						{loading ? "Загрузка..." : "Загрузить"}
					</button>
				</form>

				{error && (
					<div className="p-3 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-xs text-red-700 dark:text-red-300">
						{error}
					</div>
				)}

				{fallbackOpen && (
					<div className="pt-3 border-t border-slate-200 dark:border-white/10 space-y-3">
						<div className="inline-flex items-center gap-1 p-1 rounded-lg bg-slate-100 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10">
							<button
								type="button"
								onClick={() => setFallbackMode("html")}
								className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
									fallbackMode === "html"
										? "bg-white dark:bg-[#1E2635] text-slate-900 dark:text-white shadow-xs"
										: "text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200"
								}`}
							>
								Исходный HTML
							</button>
							<button
								type="button"
								onClick={() => setFallbackMode("text")}
								className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
									fallbackMode === "text"
										? "bg-white dark:bg-[#1E2635] text-slate-900 dark:text-white shadow-xs"
										: "text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200"
								}`}
							>
								Список треков текстом
							</button>
						</div>

						{fallbackMode === "html" ? (
							<div className="space-y-2">
								<p className="text-xs text-slate-500 dark:text-slate-400">
									Откройте страницу сета на 1001Tracklists, нажмите{" "}
									<span className="font-mono">Ctrl+U → Ctrl+A → Ctrl+C</span> и вставьте код ниже:
								</p>
								<HtmlImportForm
									rows={4}
									placeholder="Вставьте HTML страницы 1001Tracklists..."
									onImport={handleImportHtml}
									submitLabel="Открыть на таймлайне"
								/>
							</div>
						) : (
							<div className="space-y-2">
								<textarea
									rows={5}
									value={plainTracklistText}
									onChange={(e) => setPlainTracklistText(e.target.value)}
									placeholder={
										"00:00 Artist - Intro\n04:15 Artist - Track Two\nили просто по одному треку на строку (таймкоды распределятся равномерно)"
									}
									className="w-full p-3 text-xs font-mono leading-relaxed bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
								/>
								<button
									type="button"
									onClick={handleImportPlainText}
									className="h-9 px-4 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors"
								>
									Открыть на таймлайне
								</button>
							</div>
						)}
					</div>
				)}

				{historyWithTracks.length > 0 && tracks.length === 0 && (
					<div className="pt-3 border-t border-slate-200 dark:border-white/10 space-y-2">
						<div className="text-xs text-slate-500 dark:text-slate-400">
							Из истории канала:
						</div>
						<div className="flex flex-wrap gap-2">
							{historyWithTracks.slice(0, 6).map((rec) => (
								<button
									key={rec.tracklistId}
									type="button"
									onClick={() => handleLoadFromHistory(rec)}
									className="px-3 py-1.5 rounded-lg text-xs bg-slate-50 dark:bg-[#0B0E14] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 transition-colors truncate max-w-[280px]"
								>
									{rec.title}
								</button>
							))}
						</div>
					</div>
				)}
			</section>

			{/* Loaded set metadata & drag-and-drop timeline */}
			{tracks.length > 0 ? (
				<>
					<section className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-4">
						<div className="grid grid-cols-1 sm:grid-cols-3 gap-3 flex-1 min-w-0">
							<div className="sm:col-span-2 min-w-0">
								<label className="block text-[11px] text-slate-500 dark:text-slate-400 mb-1">
									Название сета
								</label>
								<input
									type="text"
									value={setTitle}
									onChange={(e) => setSetTitle(e.target.value)}
									className="w-full h-9 px-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
								/>
							</div>
							<div>
								<label className="block text-[11px] text-slate-500 dark:text-slate-400 mb-1">
									Длительность (ЧЧ:ММ:СС)
								</label>
								<input
									type="text"
									value={durationDraft}
									onChange={(e) => setDurationDraft(e.target.value)}
									onBlur={() => {
										const parsed = parseSetDurationSeconds(durationDraft, durationSeconds);
										const minDur = Math.max(
											60,
											tracks[tracks.length - 1]?.startSeconds + 1 || 60,
										);
										applyDuration(Math.max(minDur, parsed));
									}}
									onKeyDown={(e) => {
										if (e.key === "Enter") {
											const parsed = parseSetDurationSeconds(
												durationDraft,
												durationSeconds,
											);
											const minDur = Math.max(
												60,
												tracks[tracks.length - 1]?.startSeconds + 1 || 60,
											);
											applyDuration(Math.max(minDur, parsed));
											e.currentTarget.blur();
										}
									}}
									className="w-full h-9 px-3 text-xs font-mono tabular-nums bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
								/>
							</div>
						</div>

						<div className="flex flex-wrap items-center gap-2 shrink-0">
							{tracklistUrl && (
								<a
									href={tracklistUrl}
									target="_blank"
									rel="noopener noreferrer"
									className="h-9 px-3 rounded-lg text-xs font-medium bg-slate-50 dark:bg-[#0B0E14] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-200 inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
								>
									<ExternalLink className="w-3.5 h-3.5" />
									Источник
								</a>
							)}
							{sourceNote && (
								<span className="text-xs text-slate-500 dark:text-slate-400">
									{sourceNote}
								</span>
							)}
						</div>
					</section>

					<TimelineBoundaryEditor
						tracks={tracks}
						durationSeconds={durationSeconds}
						onChangeTracks={setTracks}
						onDurationChange={applyDuration}
						onAudioFileNameChange={setAudioFileName}
					/>

					{/* Save & Export bar */}
					<section className="rounded-xl border border-slate-200 dark:border-white/10 bg-white dark:bg-[#121721] p-4 space-y-3">
						<div className="flex flex-wrap items-center justify-between gap-3">
							<div className="flex flex-wrap items-center gap-2">
								<button
									type="button"
									onClick={() => void handleSaveToServer()}
									disabled={saving}
									className="h-9 px-4 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-40 text-white inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
								>
									<Save className="w-3.5 h-3.5" />
									{saving ? "Сохранение..." : "Сохранить таймкоды"}
								</button>
								<button
									type="button"
									onClick={handleDownloadCue}
									className="h-9 px-3.5 rounded-lg text-xs font-medium bg-slate-50 dark:bg-[#0B0E14] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
								>
									<Download className="w-3.5 h-3.5" />
									Скачать .cue
								</button>
								<button
									type="button"
									onClick={handleDownloadJson}
									className="h-9 px-3.5 rounded-lg text-xs font-medium bg-slate-50 dark:bg-[#0B0E14] hover:bg-slate-100 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 text-slate-800 dark:text-slate-200 inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
								>
									<FileCode2 className="w-3.5 h-3.5" />
									Скачать JSON
								</button>
							</div>

							{vpsExportCommand && (
								<button
									type="button"
									onClick={() => setShowVpsCmd((v) => !v)}
									className="h-9 px-3 rounded-lg text-xs font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5 inline-flex items-center gap-1.5 transition-colors whitespace-nowrap"
								>
									<Terminal className="w-3.5 h-3.5" />
									{showVpsCmd ? "Скрыть команду VPS" : "Команда для VPS"}
								</button>
							)}
						</div>

						{showVpsCmd && vpsExportCommand && (
							<div className="flex items-start gap-2 p-3 rounded-lg bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10">
								<code className="flex-1 text-[11px] font-mono text-slate-700 dark:text-slate-300 break-all">
									{vpsExportCommand}
								</code>
								<button
									type="button"
									onClick={() => void handleCopyVpsCmd()}
									className="p-1.5 rounded-md text-slate-500 hover:text-slate-900 dark:hover:text-white hover:bg-slate-200/70 dark:hover:bg-white/10 shrink-0"
									aria-label="Скопировать команду"
								>
									{copiedCmd ? (
										<Check className="w-4 h-4 text-emerald-500" />
									) : (
										<Copy className="w-4 h-4" />
									)}
								</button>
							</div>
						)}
					</section>
				</>
			) : (
				<section className="rounded-xl border border-dashed border-slate-300 dark:border-white/15 bg-white/60 dark:bg-[#121721]/60 p-10 text-center space-y-2">
					<p className="text-sm font-medium text-slate-800 dark:text-slate-200">
						Вставьте ссылку на сет 1001Tracklists выше
					</p>
					<p className="text-xs text-slate-500 dark:text-slate-400 max-w-md mx-auto">
						После загрузки откроется интерактивный таймлайн с перетаскиванием границ треков, масштабированием и выгрузкой в .cue или JSON.
					</p>
				</section>
			)}
		</div>
	);
}
