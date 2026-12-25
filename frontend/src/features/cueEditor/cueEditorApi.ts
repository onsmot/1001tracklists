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

export type CueAnalysisStatus =
	| "queued"
	| "scraping"
	| "downloading"
	| "analyzing"
	| "saving"
	| "completed"
	| "failed";

export interface CueAnalysisJob {
	id: string;
	tracklistId: string;
	url: string;
	title: string;
	performer: string;
	status: CueAnalysisStatus;
	mode: "tracklist_cues" | "librosa" | null;
	progressText: string;
	error: string | null;
	tracks: TrackItem[] | null;
	cueStatus: CueStatus | null;
	durationSeconds: number | null;
	hasAudio?: boolean;
	createdAt: string;
	updatedAt: string;
}

export interface CueMediaInfo {
	hasAudio: boolean;
	audioUrl: string | null;
	peaks: number[] | null;
	durationSeconds: number | null;
}

export async function startCueAnalysis(payload: {
	url: string;
	tracklistId?: string;
	forceScrape?: boolean;
	forceAnalyze?: boolean;
	tracks?: TrackItem[];
}): Promise<{ job: CueAnalysisJob }> {
	return apiFetch<{ job: CueAnalysisJob }>("/api/cue-editor/analyze", {
		method: "POST",
		body: JSON.stringify(payload),
	});
}

export async function fetchCueAnalysisJob(
	jobId: string,
): Promise<{ job: CueAnalysisJob }> {
	return apiFetch<{ job: CueAnalysisJob }>(
		`/api/cue-editor/jobs/${encodeURIComponent(jobId)}`,
		{ method: "GET" },
	);
}

export async function fetchCueMedia(
	tracklistId: string,
): Promise<CueMediaInfo> {
	return apiFetch<CueMediaInfo>(
		`/api/cue-editor/media/${encodeURIComponent(tracklistId)}`,
		{ method: "GET" },
	);
}

export interface CueAnalysisHistoryItem {
	tracklistId: string;
	url: string;
	title: string;
	performer: string;
	mode: string;
	trackCount: number;
	durationSeconds: number | null;
	cueStatus: CueStatus;
	updatedAt: string;
	hasAudio: boolean;
}

export async function fetchCueAnalysisHistory(): Promise<{
	items: CueAnalysisHistoryItem[];
}> {
	return apiFetch<{ items: CueAnalysisHistoryItem[] }>(
		"/api/cue-editor/history",
		{ method: "GET" },
	);
}

export async function deleteCueAnalysisHistory(
	tracklistId: string,
): Promise<{ ok: boolean; tracklistId: string }> {
	return apiFetch<{ ok: boolean; tracklistId: string }>(
		`/api/cue-editor/history/${encodeURIComponent(tracklistId)}`,
		{ method: "DELETE" },
	);
}

