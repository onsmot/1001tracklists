import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
	compactTracksTextClient,
	escapeTelegramHtml,
	estimateTracklistHtmlLength,
	pluralTracksRu,
} from "../src/shared/utils/telegramFormatting.ts";

describe("telegramFormatting", () => {
	it("escapes HTML special characters", () => {
		assert.equal(escapeTelegramHtml(`A & B <C> "D"`), `A &amp; B &lt;C&gt; "D"`);
	});

	it("formats Russian track plurals including 11..19", () => {
		assert.equal(pluralTracksRu(1), "трек");
		assert.equal(pluralTracksRu(2), "трека");
		assert.equal(pluralTracksRu(5), "треков");
		assert.equal(pluralTracksRu(11), "треков");
		assert.equal(pluralTracksRu(14), "треков");
		assert.equal(pluralTracksRu(21), "трек");
		assert.equal(pluralTracksRu(22), "трека");
		assert.equal(pluralTracksRu(25), "треков");
	});

	it("accounts for HTML escaping and optional source link in length estimate", () => {
		const raw = "00:00 Artist & Co <Live> - Track";
		const plainLen = estimateTracklistHtmlLength(raw);
		const withLinkLen = estimateTracklistHtmlLength(raw, {
			includeSourceLink: true,
			sourceUrl: "https://www.1001tracklists.com/tracklist/abc/set.html",
		});
		assert.ok(plainLen > raw.length);
		assert.ok(withLinkLen > plainLen);
	});

	it("compacts long tracklists inside HTML budget without outputting zero omitted", () => {
		const lines = Array.from(
			{ length: 35 },
			(_, idx) =>
				`${String(idx).padStart(2, "0")}:00 Artist ${idx} & Co - Track Name Extended Mix`,
		).join("\n");
		const opts = {
			includeSourceLink: true,
			sourceUrl: "https://www.1001tracklists.com/tracklist/abc/set.html",
		};
		const { compactedText, omittedCount } = compactTracksTextClient(
			lines,
			900,
			opts,
		);
		assert.ok(omittedCount > 0);
		assert.ok(estimateTracklistHtmlLength(compactedText, opts) <= 900);
		assert.equal(compactedText.includes("ещё 0 "), false);
	});

	it("truncates a single ultra-long track without appending 'и ещё 0 треков'", () => {
		const singleLong = `00:00 ${"VeryLongArtistAndTitle ".repeat(60)}`;
		const { compactedText, omittedCount } = compactTracksTextClient(
			singleLong,
			250,
		);
		assert.equal(omittedCount, 0);
		assert.ok(estimateTracklistHtmlLength(compactedText) <= 250);
		assert.equal(compactedText.includes("ещё 0 "), false);
	});
});
