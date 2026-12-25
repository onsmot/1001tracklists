export interface ParsedClientTrackLine {
	prefix: string;
	title: string;
}

export function escapeTelegramHtml(text: string): string {
	return (text || "")
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;");
}

export function pluralTracksRu(count: number): string {
	const n = Math.abs(count) % 100;
	const n1 = n % 10;
	if (n >= 11 && n <= 19) return "треков";
	if (n1 === 1) return "трек";
	if (n1 >= 2 && n1 <= 4) return "трека";
	return "треков";
}

export function parseClientTracksText(
	tracksText: string,
): ParsedClientTrackLine[] {
	const lines = tracksText
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter(Boolean);

	return lines.map((line, idx) => {
		const cueMatch = line.match(
			/^[[(]?(\d{1,3}:\d{2}(?::\d{2})?)[\])]?\s+(.+)$/,
		);
		if (cueMatch) {
			return { prefix: cueMatch[1], title: cueMatch[2].trim() };
		}
		const numMatch = line.match(/^(\d{1,3}[.)])\s+(.+)$/);
		if (numMatch) {
			return { prefix: numMatch[1], title: numMatch[2].trim() };
		}
		return { prefix: `${String(idx + 1).padStart(2, "0")}.`, title: line };
	});
}

function buildSourceLinkHtml(
	sourceUrl?: string,
	includeSourceLink?: boolean,
): string {
	if (!includeSourceLink || !sourceUrl?.trim()) return "";
	return `<a href="${escapeTelegramHtml(sourceUrl.trim())}">1001Tracklists</a>`;
}

export function estimateTracklistHtmlLength(
	tracksText: string,
	options?: { sourceUrl?: string; includeSourceLink?: boolean },
): number {
	const parsed = parseClientTracksText(tracksText);
	const blocks: string[] = [];
	if (parsed.length > 0) {
		const trackBlock = [
			"<b>Треклист:</b>",
			...parsed.map(
				(tr) => `${escapeTelegramHtml(tr.prefix)} ${escapeTelegramHtml(tr.title)}`,
			),
		].join("\n");
		blocks.push(trackBlock);
	}
	const sourceLink = buildSourceLinkHtml(
		options?.sourceUrl,
		options?.includeSourceLink,
	);
	if (sourceLink) {
		blocks.push(sourceLink);
	}
	return blocks.join("\n\n").length;
}

function stripVerboseTrackTagsClient(line: string): string {
	const cueMatch = line.match(
		/^([[(]?\d{1,3}:\d{2}(?::\d{2})?[\])]?)\s+(.+)$/,
	);
	const numMatch = line.match(/^(\d{1,3}[.)])\s+(.+)$/);
	const prefix = cueMatch ? cueMatch[1] : numMatch ? numMatch[1] : "";
	let title = cueMatch
		? cueMatch[2].trim()
		: numMatch
			? numMatch[2].trim()
			: line;

	title = title
		.replace(
			/\s*\((?:Original|Extended|Club|Vocal|Dub|Radio|Album|Remastered|12")\s+Mix\)/gi,
			"",
		)
		.replace(
			/\s*-\s*(?:Original|Extended|Club|Vocal|Dub|Radio|Album)\s+Mix$/gi,
			"",
		)
		.replace(
			/\s*\[(?:1001Tracklists|Exclusive|World Premiere|Free Download)\]/gi,
			"",
		)
		.replace(/\s*\((?:feat\.|ft\.)\s*([^)]+)\)/gi, " ft. $1")
		.replace(/\s{2,}/g, " ")
		.trim();

	return prefix ? `${prefix} ${title}` : title;
}

export function compactTracksTextClient(
	text: string,
	maxHtmlLen = 1010,
	options?: { sourceUrl?: string; includeSourceLink?: boolean },
): {
	compactedText: string;
	savedChars: number;
	omittedCount: number;
} {
	const lines = text
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter(Boolean);

	if (lines.length === 0) {
		return { compactedText: text, savedChars: 0, omittedCount: 0 };
	}

	const cleanedLines = lines.map(stripVerboseTrackTagsClient);
	const sourceLink = buildSourceLinkHtml(
		options?.sourceUrl,
		options?.includeSourceLink,
	);

	const getHtmlLen = (trackLines: string[], includeFooter: boolean): number => {
		const hasHeader = trackLines.some((l) =>
			/^(?:<b>)?Треклист:(?:<\/b>)?$/i.test(l),
		);
		const escapedLines = trackLines.map((l) =>
			/^(?:<b>)?Треклист:(?:<\/b>)?$/i.test(l) ? "<b>Треклист:</b>" : escapeTelegramHtml(l),
		);
		const blocks: string[] = [];
		if (escapedLines.length > 0) {
			blocks.push(
				(hasHeader ? escapedLines : ["<b>Треклист:</b>", ...escapedLines]).join(
					"\n",
				),
			);
		}
		if (includeFooter && sourceLink) {
			blocks.push(sourceLink);
		}
		return blocks.join("\n\n").length;
	};

	if (getHtmlLen(cleanedLines, true) <= maxHtmlLen) {
		const finalText = cleanedLines.join("\n");
		return {
			compactedText: finalText,
			savedChars: Math.max(0, text.length - finalText.length),
			omittedCount: 0,
		};
	}

	const footerAttempts = sourceLink ? [true, false] : [false];
	for (const includeFooter of footerAttempts) {
		for (let k = cleanedLines.length - 1; k >= 1; k--) {
			const omitted = cleanedLines.length - k;
			const suffix = `...и ещё ${omitted} ${pluralTracksRu(omitted)}`;
			const candidateLines = [...cleanedLines.slice(0, k), suffix];
			if (getHtmlLen(candidateLines, includeFooter) <= maxHtmlLen) {
				const finalText = candidateLines.join("\n");
				return {
					compactedText: finalText,
					savedChars: Math.max(0, text.length - finalText.length),
					omittedCount: omitted,
				};
			}
		}
	}

	// Single track line alone exceeds maxHtmlLen: truncate it instead of emitting "...и ещё 0 треков".
	const omitted = cleanedLines.length - 1;
	const suffix =
		omitted > 0 ? `...и ещё ${omitted} ${pluralTracksRu(omitted)}` : "";
	let first = cleanedLines[0];
	while (
		first.length > 1 &&
		getHtmlLen(suffix ? [`${first}…`, suffix] : [`${first}…`], false) >
			maxHtmlLen
	) {
		first = first.slice(0, -1).trimEnd();
	}
	const finalLines = suffix ? [`${first}…`, suffix] : [`${first}…`];
	const finalText = finalLines.join("\n");
	return {
		compactedText: finalText,
		savedChars: Math.max(0, text.length - finalText.length),
		omittedCount: omitted,
	};
}
