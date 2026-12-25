import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
	buildCueSheetText,
	distributeEvenly,
	extractTracklistIdFromUrl,
	formatCueTimestamp,
	formatHmsStrict,
	moveBoundary,
	normalizeTracksForTimeline,
	parsePastedTracklistText,
	parseSetDurationSeconds,
	toTrackItems,
} from "../src/features/cueEditor/cueUtils.ts";

describe("cueUtils", () => {
	it("extracts tracklist ID from 1001tracklists URLs", () => {
		assert.equal(
			extractTracklistIdFromUrl(
				"https://www.1001tracklists.com/tracklist/1sjuj5kk/jack-saunders-bbc-radio-1.html",
			),
			"1sjuj5kk",
		);
		assert.equal(extractTracklistIdFromUrl("https://1001.tl/abc123"), "abc123");
		assert.equal(extractTracklistIdFromUrl("https://example.com/foo"), null);
	});

	it("parses durations and formats strict HH:MM:SS and CUE MM:SS:00", () => {
		assert.equal(parseSetDurationSeconds("02:00:00"), 7200);
		assert.equal(parseSetDurationSeconds("1h 30m"), 5400);
		assert.equal(parseSetDurationSeconds("45:10"), 2710);
		assert.equal(formatHmsStrict(3725), "01:02:05");
		assert.equal(formatCueTimestamp(3725), "62:05:00");
	});

	it("normalizes tracks without timecodes evenly across duration", () => {
		const res = normalizeTracksForTimeline(
			[
				{ position: "01", cueSeconds: null, cueFormatted: "", title: "A - 1" },
				{ position: "02", cueSeconds: null, cueFormatted: "", title: "B - 2" },
				{ position: "03", cueSeconds: null, cueFormatted: "", title: "C - 3" },
			],
			900,
		);
		assert.equal(res.hadTimecodes, false);
		assert.equal(res.tracks[0].startSeconds, 0);
		assert.equal(res.tracks[1].startSeconds, 300);
		assert.equal(res.tracks[2].startSeconds, 600);
	});

	it("clamps dragged boundaries strictly between neighbors", () => {
		const base = normalizeTracksForTimeline(
			[
				{ position: "01", cueSeconds: 0, cueFormatted: "00:00", title: "A" },
				{ position: "02", cueSeconds: 120, cueFormatted: "02:00", title: "B" },
				{ position: "03", cueSeconds: 240, cueFormatted: "04:00", title: "C" },
			],
			600,
		).tracks;

		const clampedLow = moveBoundary(base, 1, -50, 600);
		assert.equal(clampedLow[1].startSeconds, 1);

		const clampedHigh = moveBoundary(base, 1, 500, 600);
		assert.equal(clampedHigh[1].startSeconds, 239);

		const validMove = moveBoundary(base, 1, 180, 600);
		assert.equal(validMove[1].startSeconds, 180);
		assert.equal(toTrackItems(validMove)[1].cueFormatted, "03:00");
	});

	it("parses pasted tracklists and distributes evenly", () => {
		const parsed = parsePastedTracklistText(
			"00:00 Artist One - Intro\n04:30 Artist Two - Anthem\nArtist Three - ID",
		);
		assert.equal(parsed.length, 3);
		assert.equal(parsed[1].cueSeconds, 270);
		assert.equal(parsed[2].cueSeconds, null);

		const norm = normalizeTracksForTimeline(parsed, 600);
		const even = distributeEvenly(norm.tracks, 600);
		assert.equal(even[0].startSeconds, 0);
		assert.equal(even[1].startSeconds, 200);
		assert.equal(even[2].startSeconds, 400);
	});

	it("builds a valid CUE sheet", () => {
		const tracks = normalizeTracksForTimeline(
			[
				{ position: "01", cueSeconds: 0, cueFormatted: "00:00", title: "DJ A - Track 1" },
				{ position: "02", cueSeconds: 185, cueFormatted: "03:05", title: "DJ B - Track 2" },
			],
			600,
		).tracks;
		const cue = buildCueSheetText({
			title: "Test Mix",
			performer: "Host",
			tracks,
			audioFileName: "mix.mp3",
		});
		assert.match(cue, /FILE "mix\.mp3" MP3/);
		assert.match(cue, /INDEX 01 00:00:00/);
		assert.match(cue, /INDEX 01 03:05:00/);
	});
});
