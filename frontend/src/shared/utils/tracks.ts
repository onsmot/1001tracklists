import type { TrackItem } from "../../../../contracts/types.ts";

export const PLATFORM_SHORT_LABEL: Record<string, string> = {
	soundcloud: "SoundCloud",
	apple: "Apple Podcasts",
	youtube: "YouTube",
	hearthis: "HearThis",
	mixcloud: "Mixcloud",
	bbc: "BBC Sounds",
	spotify: "Spotify",
	direct: "Audio",
};

export function formatCueSeconds(seconds: number | null): string {
	if (seconds === null || Number.isNaN(seconds) || seconds < 0) return "";
	const total = Math.floor(seconds);
	const hrs = Math.floor(total / 3600);
	const mins = Math.floor((total % 3600) / 60);
	const secs = total % 60;
	const pad = (n: number) => String(n).padStart(2, "0");
	return hrs > 0
		? `${hrs}:${pad(mins)}:${pad(secs)}`
		: `${pad(mins)}:${pad(secs)}`;
}

export function parseCueTextToSeconds(
	raw: string | null | undefined,
): number | null {
	if (!raw) return null;
	const cleaned = raw.replace(/[[\]()]/g, "").trim();
	if (!cleaned) return null;
	if (/^\d+$/.test(cleaned)) {
		const n = Number(cleaned);
		return Number.isFinite(n) && n >= 0 ? n : null;
	}
	const match = cleaned.match(/^(\d{1,3}):(\d{2})(?::(\d{2}))?$/);
	if (!match) return null;
	if (match[3] !== undefined) {
		const hrs = Number(match[1]);
		const mins = Number(match[2]);
		const secs = Number(match[3]);
		if (mins >= 60 || secs >= 60) return null;
		return hrs * 3600 + mins * 60 + secs;
	}
	const mins = Number(match[1]);
	const secs = Number(match[2]);
	if (secs >= 60) return null;
	return mins * 60 + secs;
}

export function hasTracklistTimecodes(
	tracks: TrackItem[] | null | undefined,
): boolean {
	if (!tracks || tracks.length === 0) return false;
	return tracks.some(
		(t) =>
			(t.cueSeconds !== null && t.cueSeconds > 0) ||
			(Boolean(t.cueFormatted) &&
				t.cueFormatted !== "00:00" &&
				t.cueFormatted !== "0:00"),
	);
}

export function countTracklistTimecodes(
	tracks: TrackItem[] | null | undefined,
): number {
	if (!tracks || tracks.length === 0) return 0;
	const hasPositive = hasTracklistTimecodes(tracks);
	if (!hasPositive) return 0;
	return tracks.filter(
		(t, idx) =>
			Boolean(t.cueFormatted) &&
			(idx === 0 ||
				(t.cueFormatted !== "00:00" && t.cueFormatted !== "0:00")),
	).length;
}

export function sanitizeClientTracks(tracks: TrackItem[]): TrackItem[] {
	const hasAnyPositiveCue = tracks.some(
		(t) =>
			(t.cueSeconds !== null && t.cueSeconds > 0) ||
			Boolean(
				t.cueFormatted &&
					t.cueFormatted !== "00:00" &&
					t.cueFormatted !== "0:00",
			),
	);
	return tracks.map((t, index) => {
		const isZero =
			t.cueSeconds === 0 ||
			t.cueFormatted === "00:00" ||
			t.cueFormatted === "0:00";
		const isPlaceholderZero = isZero && (!hasAnyPositiveCue || index > 0);
		if (!isPlaceholderZero && t.cueFormatted) {
			return t;
		}
		return {
			...t,
			cueSeconds: isPlaceholderZero ? null : t.cueSeconds,
			cueFormatted: isPlaceholderZero ? "" : t.cueFormatted,
		};
	});
}

export function formatTrackPrefixClient(tr: TrackItem, index: number): string {
	const cleaned = tr.position.trim().replace(/\.$/, "");
	if (!cleaned) return `${String(index + 1).padStart(2, "0")}.`;
	if (/^\d+$/.test(cleaned)) return `${cleaned}.`;
	return cleaned;
}

