import type { CueStatus, TrackItem } from "../../../../contracts/types.ts";
import { apiFetch } from "../../shared/api/client.ts";

export interface CuePointsPayload {
	tracklistId: string;
	tracks: TrackItem[];
	cueStatus: CueStatus;
	source: string;
	audioUrl: string | null;
	updatedAt: string;
	updatedBy: string | null;
}

export async function fetchCuePoints(tracklistId: string): Promise<{
	cuePoints: CuePointsPayload;
	title?: string;
}> {
	return apiFetch<{ cuePoints: CuePointsPayload; title?: string }>(
		`/api/cue-points/${encodeURIComponent(tracklistId)}`,
		{ method: "GET" },
	);
}

export async function saveCuePoints(
	tracklistId: string,
	payload: {
		tracks: TrackItem[];
		cueStatus?: CueStatus;
		audioUrl?: string | null;
		updateTelegram?: boolean;
	},
): Promise<{
	cuePoints: CuePointsPayload;
	telegramWarning?: string | null;
}> {
	return apiFetch<{
		cuePoints: CuePointsPayload;
		telegramWarning?: string | null;
	}>(`/api/cue-points/${encodeURIComponent(tracklistId)}`, {
		method: "PUT",
		body: JSON.stringify(payload),
	});
}
