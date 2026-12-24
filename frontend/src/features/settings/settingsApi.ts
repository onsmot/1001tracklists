import {
	type AppSettings,
	DEFAULT_SETTINGS,
	type MixcloudCookiesStatus,
	type PipelineRuntimeInfo,
	type YouTubeCookiesStatus,
} from "../../../../contracts/types.ts";
import {
	apiFetch,
	fetchBootstrap,
	invalidateBootstrapCache,
} from "../../shared/api/client.ts";

function clampInt(
	value: unknown,
	fallback: number,
	min: number,
	max: number,
): number {
	const n = Number(value);
	return Math.max(
		min,
		Math.min(max, Number.isFinite(n) && n !== 0 ? n : fallback),
	);
}

export async function fetchSettings(): Promise<{
	settings: AppSettings;
	autoPollStatus: {
		lastPollAt: string | null;
		lastPollResult: { scanned: number; enqueued: number } | null;
	};
}> {
	const data = await fetchBootstrap();
	return {
		settings: { ...DEFAULT_SETTINGS, ...(data.settings || {}) },
		autoPollStatus: {
			lastPollAt: data.autoPollState?.lastPollAt || null,
			lastPollResult: data.autoPollState?.lastPollResult || null,
		},
	};
}

export async function saveSettings(
	patch: Partial<AppSettings>,
): Promise<{
	settings: AppSettings;
	pipelineRuntime?: PipelineRuntimeInfo | null;
}> {
	const current = (await fetchSettings()).settings;
	const updated: AppSettings = {
		...current,
		...patch,
		autoPollIntervalMinutes: clampInt(
			patch.autoPollIntervalMinutes ?? current.autoPollIntervalMinutes,
			30,
			5,
			360,
		),
		collectorMaxEnqueue: clampInt(
			patch.collectorMaxEnqueue ?? current.collectorMaxEnqueue,
			100,
			1,
			100,
		),
		enrichIntervalMinutes: clampInt(
			patch.enrichIntervalMinutes ?? current.enrichIntervalMinutes,
			30,
			5,
			180,
		),
		enrichMaxPerRun: clampInt(
			patch.enrichMaxPerRun ?? current.enrichMaxPerRun,
			10,
			1,
			20,
		),
		enrichMaxAhead: clampInt(
			patch.enrichMaxAhead ?? current.enrichMaxAhead,
			10,
			1,
			50,
		),
		enrichRateLimitCooldownMinutes: clampInt(
			patch.enrichRateLimitCooldownMinutes ??
				current.enrichRateLimitCooldownMinutes,
			15,
			5,
			120,
		),
		trackedIntervalMinutes: clampInt(
			patch.trackedIntervalMinutes ?? current.trackedIntervalMinutes,
			20,
			10,
			720,
		),
		trackedMinAgeHours: clampInt(
			patch.trackedMinAgeHours ?? current.trackedMinAgeHours,
			6,
			1,
			48,
		),
		trackedMaxPerRun: Math.max(
			0,
			Math.min(
				10,
				Number(patch.trackedMaxPerRun ?? current.trackedMaxPerRun ?? 3),
			),
		),
	};
	const res = await apiFetch<{
		ok: boolean;
		settings?: Partial<AppSettings>;
		pipelineRuntime?: PipelineRuntimeInfo | null;
	}>("/api/settings", {
		method: "PUT",
		body: JSON.stringify({ key: "app_settings", value: updated }),
	});
	invalidateBootstrapCache();
	return {
		settings: { ...DEFAULT_SETTINGS, ...(res.settings || updated) },
		pipelineRuntime: res.pipelineRuntime ?? null,
	};
}

export async function saveYouTubeCookies(
	content: string,
): Promise<{ cookies: YouTubeCookiesStatus }> {
	const res = await apiFetch<{ cookies: YouTubeCookiesStatus }>(
		"/api/settings",
		{
			method: "PUT",
			body: JSON.stringify({ key: "youtube_cookies", value: { content } }),
		},
	);
	invalidateBootstrapCache();
	return res;
}

export async function deleteYouTubeCookies(): Promise<{
	cookies: YouTubeCookiesStatus;
}> {
	const res = await apiFetch<{ cookies: YouTubeCookiesStatus }>(
		"/api/settings",
		{
			method: "PUT",
			body: JSON.stringify({ key: "youtube_cookies", value: null }),
		},
	);
	invalidateBootstrapCache();
	return res;
}

export async function saveMixcloudCookies(
	content: string,
): Promise<{ cookies: MixcloudCookiesStatus }> {
	const res = await apiFetch<{ cookies: MixcloudCookiesStatus }>(
		"/api/settings",
		{
			method: "PUT",
			body: JSON.stringify({ key: "mixcloud_cookies", value: { content } }),
		},
	);
	invalidateBootstrapCache();
	return res;
}

export async function deleteMixcloudCookies(): Promise<{
	cookies: MixcloudCookiesStatus;
}> {
	const res = await apiFetch<{ cookies: MixcloudCookiesStatus }>(
		"/api/settings",
		{
			method: "PUT",
			body: JSON.stringify({ key: "mixcloud_cookies", value: null }),
		},
	);
	invalidateBootstrapCache();
	return res;
}
