import type { TrackItem } from "../../../../contracts/types.ts";
import {
	formatCueSeconds,
	parseCueTextToSeconds,
} from "../../shared/utils/tracks.ts";

export interface EditorTrack {
	uid: string;
	position: string;
	title: string;
	label?: string;
	startSeconds: number;
}

let uidCounter = 1;
export function makeTrackUid(): string {
	return `tr-${Date.now().toString(36)}-${uidCounter++}`;
}

export function extractTracklistIdFromUrl(rawUrl: string): string | null {
	const clean = rawUrl.trim();
	const m =
		clean.match(/\/tracklist\/([a-z0-9]+)/i) ||
		clean.match(/^https?:\/\/1001\.tl\/([a-z0-9]+)/i);
	return m?.[1] || null;
}

/** Parse durations like "1:58:20", "58:20", "2h 05m", "120m", or plain seconds. */
export function parseSetDurationSeconds(
	raw: string | null | undefined,
	fallback = 7200,
): number {
	if (!raw) return fallback;
	const clean = raw.trim();
	if (!clean) return fallback;

	const hm = clean.match(/(\d+)\s*h(?:\s*(\d+)\s*m)?(?:\s*(\d+)\s*s)?/i);
	if (hm) {
		const total =
			Number(hm[1]) * 3600 +
			Number(hm[2] || 0) * 60 +
			Number(hm[3] || 0);
		if (total > 0) return total;
	}

	const ms = clean.match(/^(\d+)\s*m(?:\s*(\d+)\s*s)?$/i);
	if (ms) {
		const total = Number(ms[1]) * 60 + Number(ms[2] || 0);
		if (total > 0) return total;
	}

	const parsed = parseCueTextToSeconds(clean);
	if (parsed !== null && parsed > 0) return parsed;
	return fallback;
}

export function formatHmsStrict(seconds: number): string {
	const total = Math.max(0, Math.round(seconds));
	const h = Math.floor(total / 3600);
	const m = Math.floor((total % 3600) / 60);
	const s = total % 60;
	const pad = (n: number) => String(n).padStart(2, "0");
	return `${pad(h)}:${pad(m)}:${pad(s)}`;
}

export function formatCueTimestamp(seconds: number): string {
	const total = Math.max(0, Math.round(seconds));
	const m = Math.floor(total / 60);
	const s = total % 60;
	const pad = (n: number) => String(n).padStart(2, "0");
	return `${pad(m)}:${pad(s)}:00`;
}

/** Normalize TrackItem[] into strictly ascending EditorTrack[] bounded inside totalDuration. */
export function normalizeTracksForTimeline(
	tracks: TrackItem[],
	totalDuration: number,
): { tracks: EditorTrack[]; durationSeconds: number; hadTimecodes: boolean } {
	const filtered = tracks.filter((t) => t.title.trim().length > 0);
	if (filtered.length === 0) {
		return {
			tracks: [],
			durationSeconds: Math.max(60, Math.round(totalDuration)),
			hadTimecodes: false,
		};
	}

	const rawCues = filtered.map((t) =>
		typeof t.cueSeconds === "number" && Number.isFinite(t.cueSeconds) && t.cueSeconds >= 0
			? Math.round(t.cueSeconds)
			: parseCueTextToSeconds(t.cueFormatted),
	);

	const maxCue = rawCues.reduce<number>(
		(acc, v) => (v !== null && v > acc ? v : acc),
		0,
	);
	const duration = Math.max(
		Math.round(totalDuration),
		maxCue + 180,
		filtered.length * 10,
	);
	const validCueCount = rawCues.filter((v) => v !== null && v >= 0).length;

	if (validCueCount === 0) {
		const step = duration / filtered.length;
		return {
			tracks: filtered.map((t, i) => ({
				uid: makeTrackUid(),
				position: t.position || String(i + 1).padStart(2, "0"),
				title: t.title.trim(),
				...(t.label ? { label: t.label } : {}),
				startSeconds: Math.round(i * step),
			})),
			durationSeconds: duration,
			hadTimecodes: false,
		};
	}

	// Fill missing intermediate cues linearly between known anchors.
	const starts: number[] = rawCues.map((v) => (v === null ? -1 : v));
	if (starts[0] < 0) starts[0] = 0;

	let i = 0;
	while (i < starts.length) {
		if (starts[i] >= 0) {
			i += 1;
			continue;
		}
		let j = i;
		while (j < starts.length && starts[j] < 0) j += 1;
		const left = starts[i - 1];
		const right = j < starts.length ? starts[j] : duration;
		const count = j - i + 1;
		const step = (right - left) / count;
		for (let k = i; k < j; k += 1) {
			starts[k] = Math.round(left + step * (k - i + 1));
		}
		i = j;
	}

	// Guarantee strictly increasing startSeconds with at least 1s gap.
	starts[0] = 0;
	for (let k = 1; k < starts.length; k += 1) {
		if (starts[k] <= starts[k - 1]) {
			starts[k] = starts[k - 1] + 1;
		}
	}
	const finalDuration = Math.max(duration, starts[starts.length - 1] + 1);

	return {
		tracks: filtered.map((t, idx) => ({
			uid: makeTrackUid(),
			position: t.position || String(idx + 1).padStart(2, "0"),
			title: t.title.trim(),
			...(t.label ? { label: t.label } : {}),
			startSeconds: Math.min(starts[idx], finalDuration - 1),
		})),
		durationSeconds: finalDuration,
		hadTimecodes: true,
	};
}

/** Clamp a dragged boundary between tracks[index - 1] and tracks[index + 1]. */
export function moveBoundary(
	tracks: EditorTrack[],
	boundaryIndex: number,
	nextSeconds: number,
	durationSeconds: number,
): EditorTrack[] {
	if (boundaryIndex <= 0 || boundaryIndex >= tracks.length) return tracks;
	const minSec = tracks[boundaryIndex - 1].startSeconds + 1;
	const maxSec =
		boundaryIndex + 1 < tracks.length
			? tracks[boundaryIndex + 1].startSeconds - 1
			: Math.max(minSec, Math.floor(durationSeconds) - 1);
	const clamped = Math.max(minSec, Math.min(maxSec, Math.round(nextSeconds)));
	if (tracks[boundaryIndex].startSeconds === clamped) return tracks;
	return tracks.map((t, idx) =>
		idx === boundaryIndex ? { ...t, startSeconds: clamped } : t,
	);
}

export function distributeEvenly(
	tracks: EditorTrack[],
	durationSeconds: number,
): EditorTrack[] {
	if (tracks.length <= 1) return tracks;
	const total = Math.max(tracks.length, Math.round(durationSeconds));
	const step = total / tracks.length;
	let prev = 0;
	return tracks.map((t, idx) => {
		if (idx === 0) return { ...t, startSeconds: 0 };
		const start = Math.max(prev + 1, Math.min(total - (tracks.length - idx), Math.round(idx * step)));
		prev = start;
		return { ...t, startSeconds: start };
	});
}

export function toTrackItems(tracks: EditorTrack[]): TrackItem[] {
	return tracks.map((t, idx) => ({
		position: String(idx + 1).padStart(2, "0"),
		cueSeconds: Math.max(0, Math.round(t.startSeconds)),
		cueFormatted: formatCueSeconds(Math.max(0, Math.round(t.startSeconds))),
		title: t.title.trim(),
		...(t.label ? { label: t.label } : {}),
	}));
}

/** Parse pasted plain-text tracklist lines (with or without timecodes). */
export function parsePastedTracklistText(raw: string): TrackItem[] {
	const lines = raw
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter(Boolean);
	const out: TrackItem[] = [];
	for (const line of lines) {
		const cueMatch = line.match(
			/^[[(]?(\d{1,3}:\d{2}(?::\d{2})?)[\])]?\s+[-–—]?\s*(.+)$/,
		);
		if (cueMatch) {
			const sec = parseCueTextToSeconds(cueMatch[1]);
			out.push({
				position: String(out.length + 1).padStart(2, "0"),
				cueSeconds: sec,
				cueFormatted: sec !== null ? formatCueSeconds(sec) : "",
				title: cueMatch[2].trim(),
			});
			continue;
		}
		const numMatch = line.match(/^(\d{1,3})[.)]\s+(.+)$/);
		if (numMatch) {
			out.push({
				position: numMatch[1].padStart(2, "0"),
				cueSeconds: null,
				cueFormatted: "",
				title: numMatch[2].trim(),
			});
			continue;
		}
		out.push({
			position: String(out.length + 1).padStart(2, "0"),
			cueSeconds: null,
			cueFormatted: "",
			title: line,
		});
	}
	return out;
}

function splitArtistTitle(fullTitle: string): { artist: string; title: string } {
	const idx = fullTitle.indexOf(" - ");
	if (idx > 0) {
		return {
			artist: fullTitle.slice(0, idx).trim(),
			title: fullTitle.slice(idx + 3).trim(),
		};
	}
	return { artist: "", title: fullTitle.trim() };
}

export function buildCueSheetText(params: {
	title: string;
	performer: string;
	tracks: EditorTrack[];
	audioFileName?: string;
}): string {
	const safe = (v: string) => v.replace(/"/g, "'");
	const lines: string[] = [];
	if (params.performer) lines.push(`PERFORMER "${safe(params.performer)}"`);
	lines.push(`TITLE "${safe(params.title || "DJ Set")}"`);
	lines.push(`FILE "${safe(params.audioFileName || "source.mp3")}" MP3`);
	params.tracks.forEach((tr, idx) => {
		const num = String(idx + 1).padStart(2, "0");
		const { artist, title } = splitArtistTitle(tr.title);
		lines.push(`  TRACK ${num} AUDIO`);
		lines.push(`    TITLE "${safe(title || tr.title)}"`);
		if (artist || params.performer) {
			lines.push(`    PERFORMER "${safe(artist || params.performer)}"`);
		}
		lines.push(`    INDEX 01 ${formatCueTimestamp(tr.startSeconds)}`);
	});
	return `${lines.join("\n")}\n`;
}

export function triggerTextDownload(filename: string, content: string, mime: string): void {
	const blob = new Blob([content], { type: mime });
	const url = URL.createObjectURL(blob);
	const a = document.createElement("a");
	a.href = url;
	a.download = filename;
	document.body.appendChild(a);
	a.click();
	document.body.removeChild(a);
	URL.revokeObjectURL(url);
}
