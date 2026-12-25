import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { parseAntiBotError } from "../src/shared/utils/antiBot.ts";
import {
	assertSafeTracklistUrl,
	extractTracklistIdFromUrl,
	sanitizeTracklistCues,
	splitPerformerAndTitle,
} from "../src/shared/utils/tracklistHtmlParser.ts";

describe("parseAntiBotError", () => {
	it("returns null for empty or non-antibot errors", () => {
		assert.equal(parseAntiBotError(""), null);
		assert.equal(parseAntiBotError(null), null);
		assert.equal(
			parseAntiBotError("Network timeout while downloading audio"),
			null,
		);
	});

	it("classifies overuse with cooldown minutes", () => {
		const info = parseAntiBotError(
			"Антибот, пауза ~15 мин после: HTTP 403, limited due to overuse.",
		);
		assert.notEqual(info, null);
		if (!info) return;
		assert.equal(info.kind, "overuse");
		assert.equal(info.cooldownMinutes, 15);
		assert.match(info.title, /403/);
	});

	it("classifies Cloudflare Turnstile and managed challenge responses", () => {
		const turnstile = parseAntiBotError("HTTP 206, Cloudflare Turnstile");
		assert.equal(turnstile?.kind, "turnstile");

		const managed = parseAntiBotError("HTTP 403, Cloudflare Managed Challenge");
		assert.equal(managed?.kind, "managed_challenge");
	});

	it("focuses on final step after arrow when Camoufox fallback runs", () => {
		const info = parseAntiBotError(
			"HTTP 206, Cloudflare Turnstile → Camoufox error: browser crashed",
		);
		assert.equal(info?.kind, "camoufox_error");
	});
});

describe("tracklistHtmlParser pure helpers", () => {
	it("validates allowed 1001tracklists hosts and rejects untrusted URLs", () => {
		const parsed = assertSafeTracklistUrl(
			"https://www.1001tracklists.com/tracklist/abc123/test.html",
		);
		assert.equal(parsed.hostname, "www.1001tracklists.com");
		assert.equal(
			assertSafeTracklistUrl("https://1001.tl/abc123").hostname,
			"1001.tl",
		);

		assert.throws(() =>
			assertSafeTracklistUrl("https://evil.example.com/tracklist/abc123/"),
		);
		assert.throws(() =>
			assertSafeTracklistUrl("ftp://www.1001tracklists.com/tracklist/abc123/"),
		);
		assert.throws(() => assertSafeTracklistUrl("not-a-url"));
	});

	it("extracts tracklist IDs from canonical and short URLs", () => {
		assert.equal(
			extractTracklistIdFromUrl(
				"https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html",
			),
			"svjxzb9",
		);
		assert.equal(extractTracklistIdFromUrl("https://1001.tl/xyz987"), "xyz987");
		assert.match(
			extractTracklistIdFromUrl("https://www.1001tracklists.com/"),
			/^tl-[a-z0-9]+$/,
		);
	});

	it("splits performer and title while stripping trailing ISO date", () => {
		assert.deepEqual(
			splitPerformerAndTitle("Solomun - Live at Tomorrowland 2026-07-20"),
			{
				performer: "Solomun",
				setTitle: "Live at Tomorrowland",
			},
		);
		assert.deepEqual(splitPerformerAndTitle("Essential Mix 2026-05-01"), {
			performer: "Various Artists",
			setTitle: "Essential Mix",
		});
	});

	it("clears placeholder zero cues while keeping genuine opening 00:00", () => {
		const noPositive = sanitizeTracklistCues([
			{
				position: "01",
				cueSeconds: 0,
				cueFormatted: "00:00",
				title: "Track 1",
			},
			{
				position: "02",
				cueSeconds: 0,
				cueFormatted: "00:00",
				title: "Track 2",
			},
		]);
		assert.equal(noPositive[0].cueSeconds, null);
		assert.equal(noPositive[1].cueFormatted, "");

		const withPositive = sanitizeTracklistCues([
			{ position: "01", cueSeconds: 0, cueFormatted: "00:00", title: "Intro" },
			{
				position: "02",
				cueSeconds: null,
				cueFormatted: "03:45",
				title: "Second",
			},
			{
				position: "03",
				cueSeconds: 0,
				cueFormatted: "00:00",
				title: "Unknown cue",
			},
		]);
		assert.equal(withPositive[0].cueFormatted, "00:00");
		assert.equal(withPositive[1].cueSeconds, 225);
		assert.equal(withPositive[1].cueFormatted, "03:45");
		assert.equal(withPositive[2].cueSeconds, null);
	});
});
