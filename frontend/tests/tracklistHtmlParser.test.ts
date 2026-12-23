import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { importTracklistDetailsFromHtml } from '../src/shared/utils/tracklistHtmlParser.ts';

const HTML_ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
};

const VOID_TAGS = new Set([
  'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
  'link', 'meta', 'param', 'source', 'track', 'wbr',
]);

function decodeEntities(input: string): string {
  return input
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => String.fromCodePoint(parseInt(hex, 16)))
    .replace(/&#(\d+);/g, (_, dec) => String.fromCodePoint(parseInt(dec, 10)))
    .replace(/&([a-z]+);/gi, (match, name) => HTML_ENTITIES[name.toLowerCase()] ?? match);
}

interface AttrMap {
  [key: string]: string;
}

class MiniNode {
  tagName: string;
  attrs: AttrMap;
  children: MiniNode[] = [];
  parent: MiniNode | null = null;
  text = '';

  constructor(tagName: string, attrs: AttrMap = {}) {
    this.tagName = tagName.toLowerCase();
    this.attrs = attrs;
  }

  get textContent(): string {
    if (this.tagName === '#text') return this.text;
    return this.children.map((c) => c.textContent).join('');
  }

  getAttribute(name: string): string | null {
    const key = name.toLowerCase();
    return Object.prototype.hasOwnProperty.call(this.attrs, key) ? this.attrs[key] : null;
  }

  private matchesSimpleSelector(selector: string): boolean {
    if (this.tagName === '#text' || this.tagName === '#document') return false;
    let rest = selector.trim();
    if (!rest) return false;

    // Extract attribute selectors: [attr], [attr="val"], [attr$="val"], [attr*="val"]
    const attrMatches: Array<{ name: string; op: string; val: string }> = [];
    rest = rest.replace(/\[([^\]]+)\]/g, (_, inner: string) => {
      const m = inner.trim().match(/^([a-zA-Z0-9_-]+)(?:\s*([$*]?=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+)))?$/);
      if (!m) {
        attrMatches.push({ name: '__invalid__', op: '', val: '' });
      } else {
        attrMatches.push({
          name: m[1].toLowerCase(),
          op: m[2] || '',
          val: decodeEntities(m[3] ?? m[4] ?? m[5] ?? ''),
        });
      }
      return '';
    });

    for (const a of attrMatches) {
      if (a.name === '__invalid__') return false;
      const actual = this.getAttribute(a.name);
      if (actual === null) return false;
      if (a.op === '=' && actual !== a.val) return false;
      if (a.op === '$=' && !actual.endsWith(a.val)) return false;
      if (a.op === '*=' && !actual.includes(a.val)) return false;
    }

    const classes: string[] = [];
    rest = rest.replace(/\.([a-zA-Z0-9_-]+)/g, (_, cls: string) => {
      classes.push(cls);
      return '';
    });
    if (classes.length > 0) {
      const elClasses = new Set((this.getAttribute('class') || '').split(/\s+/).filter(Boolean));
      for (const cls of classes) {
        if (!elClasses.has(cls)) return false;
      }
    }

    const idMatch = rest.match(/#([a-zA-Z0-9_-]+)/);
    if (idMatch) {
      if (this.getAttribute('id') !== idMatch[1]) return false;
      rest = rest.replace(idMatch[0], '');
    }

    const tag = rest.trim().toLowerCase();
    if (tag && tag !== '*' && this.tagName !== tag) return false;
    return true;
  }

  private matchesCompoundChain(parts: string[]): boolean {
    if (parts.length === 0) return false;
    const last = parts[parts.length - 1];
    if (!this.matchesSimpleSelector(last)) return false;
    if (parts.length === 1) return true;

    const rest = parts.slice(0, -1);
    let cursor = this.parent;
    while (cursor) {
      if (cursor.matchesCompoundChain(rest)) return true;
      cursor = cursor.parent;
    }
    return false;
  }

  private splitSelectorList(selector: string): string[] {
    const result: string[] = [];
    let current = '';
    let inBracket = false;
    let quote = '';
    for (const ch of selector) {
      if (quote) {
        current += ch;
        if (ch === quote) quote = '';
      } else if (ch === '"' || ch === "'") {
        quote = ch;
        current += ch;
      } else if (ch === '[') {
        inBracket = true;
        current += ch;
      } else if (ch === ']') {
        inBracket = false;
        current += ch;
      } else if (ch === ',' && !inBracket) {
        if (current.trim()) result.push(current.trim());
        current = '';
      } else {
        current += ch;
      }
    }
    if (current.trim()) result.push(current.trim());
    return result;
  }

  private collectElements(out: MiniNode[]): void {
    for (const child of this.children) {
      if (child.tagName !== '#text') {
        out.push(child);
        child.collectElements(out);
      }
    }
  }

  private splitDescendantParts(selector: string): string[] {
    const result: string[] = [];
    let current = '';
    let inBracket = false;
    let quote = '';
    for (const ch of selector.trim()) {
      if (quote) {
        current += ch;
        if (ch === quote) quote = '';
      } else if (ch === '"' || ch === "'") {
        quote = ch;
        current += ch;
      } else if (ch === '[') {
        inBracket = true;
        current += ch;
      } else if (ch === ']') {
        inBracket = false;
        current += ch;
      } else if (/\s/.test(ch) && !inBracket) {
        if (current) {
          result.push(current);
          current = '';
        }
      } else {
        current += ch;
      }
    }
    if (current) result.push(current);
    return result;
  }

  querySelectorAll(selector: string): MiniNode[] {
    const all: MiniNode[] = [];
    this.collectElements(all);
    const groups = this.splitSelectorList(selector).map((s) => this.splitDescendantParts(s));
    return all.filter((el) => groups.some((parts) => el.matchesCompoundChain(parts)));
  }

  querySelector(selector: string): MiniNode | null {
    return this.querySelectorAll(selector)[0] ?? null;
  }

  getElementById(id: string): MiniNode | null {
    const all: MiniNode[] = [];
    this.collectElements(all);
    return all.find((el) => el.getAttribute('id') === id) ?? null;
  }

  get body(): MiniNode {
    return this.querySelector('body') ?? this;
  }
}

function parseAttrs(raw: string): AttrMap {
  const attrs: AttrMap = {};
  const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let m: RegExpExecArray | null;
  while ((m = attrRe.exec(raw)) !== null) {
    const key = m[1].toLowerCase();
    const val = m[2] ?? m[3] ?? m[4] ?? '';
    attrs[key] = decodeEntities(val);
  }
  return attrs;
}

class MiniDOMParser {
  parseFromString(html: string): MiniNode {
    const root = new MiniNode('#document');
    const stack: MiniNode[] = [root];
    const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)([\s\S]*?)(\/?)>/g;

    let lastIndex = 0;
    let m: RegExpExecArray | null;
    while ((m = tokenRe.exec(html)) !== null) {
      if (m.index > lastIndex) {
        const textNode = new MiniNode('#text');
        textNode.text = decodeEntities(html.slice(lastIndex, m.index));
        stack[stack.length - 1].children.push(textNode);
      }
      lastIndex = tokenRe.lastIndex;

      if (m[0].startsWith('<!--')) continue;

      if (m[1]) {
        const closeTag = m[1].toLowerCase();
        for (let i = stack.length - 1; i > 0; i -= 1) {
          if (stack[i].tagName === closeTag) {
            stack.length = i;
            break;
          }
        }
        continue;
      }

      const tagName = m[2].toLowerCase();
      const attrs = parseAttrs(m[3] || '');
      const selfClosing = Boolean(m[4]) || VOID_TAGS.has(tagName);
      const el = new MiniNode(tagName, attrs);
      const parent = stack[stack.length - 1];
      el.parent = parent;
      parent.children.push(el);
      if (!selfClosing) stack.push(el);
    }

    if (lastIndex < html.length) {
      const textNode = new MiniNode('#text');
      textNode.text = decodeEntities(html.slice(lastIndex));
      stack[stack.length - 1].children.push(textNode);
    }
    return root;
  }
}

function padHtml(inner: string): string {
  const padding = '<!-- pad -->'.repeat(45);
  return `<!doctype html><html>${inner}${padding}</html>`;
}

describe('importTracklistDetailsFromHtml', () => {
  const originalDOMParser = globalThis.DOMParser;

  before(() => {
    globalThis.DOMParser = MiniDOMParser as unknown as typeof DOMParser;
  });

  after(() => {
    if (originalDOMParser === undefined) {
      delete (globalThis as { DOMParser?: typeof DOMParser }).DOMParser;
    } else {
      globalThis.DOMParser = originalDOMParser;
    }
  });

  it('rejects empty or truncated HTML payloads', () => {
    assert.throws(() => importTracklistDetailsFromHtml(''), /полный исходный HTML/i);
    assert.throws(() => importTracklistDetailsFromHtml('<html><title>Short</title></html>'), /полный исходный HTML/i);
  });

  it('rejects HTML without URL or with untrusted host', () => {
    const noUrl = padHtml('<head><title>DJ - Set</title></head><body></body>');
    assert.throws(() => importTracklistDetailsFromHtml(noUrl), /Не найден адрес/i);

    const badHost = padHtml(
      '<head><link rel="canonical" href="https://evil.example.com/tracklist/abc123/" /><title>DJ - Set</title></head><body></body>',
    );
    assert.throws(() => importTracklistDetailsFromHtml(badHost), /1001tracklists/i);
  });

  it('rejects challenge pages and pages without a title', () => {
    const canonical = '<link rel="canonical" href="https://www.1001tracklists.com/tracklist/abc123/test.html" />';
    assert.throws(
      () => importTracklistDetailsFromHtml(padHtml(`<head>${canonical}</head><body></body>`)),
      /не содержит страницу треклиста/i,
    );
    assert.throws(
      () =>
        importTracklistDetailsFromHtml(
          padHtml(`<head>${canonical}<title>Just a moment</title></head><div id="turnstile-container"></div>`),
        ),
      /не содержит страницу треклиста/i,
    );
    assert.throws(
      () =>
        importTracklistDetailsFromHtml(
          padHtml(`<head>${canonical}<title>Blocked</title></head><p>limited due to overuse</p>`),
        ),
      /не содержит страницу треклиста/i,
    );
    assert.throws(
      () =>
        importTracklistDetailsFromHtml(
          padHtml(`<head>${canonical}<title>Wait</title></head><p>Please wait, you will be forwarded</p>`),
        ),
      /не содержит страницу треклиста/i,
    );
  });

  it('parses metadata, artwork fallbacks, cues, and decoded publisher labels', () => {
    const html = padHtml(`
      <head>
        <link rel="canonical" href="https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html" />
        <meta property="og:title" content="Solomun - Live at Tomorrowland 2026-07-20" />
        <meta property="og:image" content="//cdn.1001tracklists.com/artwork/show.jpg" />
      </head>
      <body>
        <div id="tl_music_styles">Melodic House, Techno</div>
        <span title="play time">01:30:00</span>

        <div class="tlpItem" id="row_a" data-id="10">
          <span id="row_a_tracknumber_value">01</span>
          <meta itemprop="name" content="Intro Track" />
          <meta itemprop="publisher" content="Diynamic &amp; Friends" />
          <input id="row_a_cue_seconds" value="0" />
        </div>

        <div class="tlpItem" id="row_b" data-id="11">
          <span id="row_b_tracknumber_value">02</span>
          <meta itemprop="name" content="Text Cue Beats Input" />
          <input id="row_b_cue_seconds" value="120" />
          <span class="cueValueField">02:30</span>
        </div>

        <div class="tlpItem" id="row_c" data-id="12" data-cue-seconds="305">
          <span class="trackFormat">Fallback Format Track</span>
        </div>

        <div class="tlpItem" id="row_d" data-id="13" data-cue="07:00">
          <span class="trackValue">Data Cue Track</span>
        </div>

        <div class="tlpItem" id="row_e">
          <input id="tlp4_cue_seconds" data-value="600" />
          <span class="trackValue">Input By Index Track</span>
        </div>

        <div class="tlpItem" id="row_empty">
          <span class="cueValueField">09:00</span>
        </div>

        <div class="tlpItem" id="row_f" data-id="14">
          <span class="cue">10:15</span>
          <meta itemprop="name" content="Class Cue Track" />
        </div>

        <div class="tlpItem" id="row_g" data-id="15">
          <input id="row_g_cue_seconds" value="0" />
          <span class="cueValueField">00:00</span>
          <meta itemprop="name" content="Placeholder Zero Track" />
        </div>

        <input id="tlp16_cue_seconds" value="720" />
        <div class="tlpItem" id="row_h" data-id="16">
          <meta itemprop="name" content="External Input By PosId" />
        </div>
      </body>
    `);

    const details = importTracklistDetailsFromHtml(html);

    assert.equal(details.id, 'svjxzb9');
    assert.equal(details.url, 'https://www.1001tracklists.com/tracklist/svjxzb9/test-set.html');
    assert.equal(details.performer, 'Solomun');
    assert.equal(details.setTitle, 'Live at Tomorrowland');
    assert.equal(details.date, '2026-07-20');
    assert.equal(details.duration, '01:30:00');
    assert.equal(details.genres, 'Melodic House, Techno');
    assert.equal(details.artworkUrl, 'https://cdn.1001tracklists.com/artwork/show.jpg');

    assert.equal(details.tracks.length, 8);
    assert.deepEqual(details.tracks[0], {
      position: '01',
      cueSeconds: 0,
      cueFormatted: '00:00',
      title: 'Intro Track',
      label: 'Diynamic & Friends',
    });
    assert.equal(details.tracks[1].cueSeconds, 150);
    assert.equal(details.tracks[1].cueFormatted, '02:30');
    assert.equal(details.tracks[2].cueSeconds, 305);
    assert.equal(details.tracks[2].title, 'Fallback Format Track');
    assert.equal(details.tracks[3].cueSeconds, 420);
    assert.equal(details.tracks[3].title, 'Data Cue Track');
    assert.equal(details.tracks[4].cueSeconds, 600);
    assert.equal(details.tracks[4].title, 'Input By Index Track');
    assert.equal(details.tracks[5].cueSeconds, 615);
    assert.equal(details.tracks[5].position, '07');
    assert.equal(details.tracks[6].cueSeconds, null);
    assert.equal(details.tracks[6].cueFormatted, '');
    assert.equal(details.tracks[7].cueSeconds, 720);
    assert.equal(details.tracks[7].title, 'External Input By PosId');
  });

  it('uses fallback selectors for url, title, artwork, date, genres, and tlpTog rows', () => {
    const html = padHtml(`
      <head>
        <meta property="og:url" content="https://1001.tl/xyz987" />
        <meta property="og:image" content="https://www.1001tracklists.com/images/static/empty.png" />
      </head>
      <body>
        <h1 id="pageTitle">DJ Fallback - Warehouse Session</h1>
        <span title="tracklist date">2026-08-01</span>
        <span title="musicstyle(s)">Techno</span>
        <div id="artworkLeft"><img data-src="/images/sets/cover.jpg" /></div>
        <div class="tlpTog" id="tog_0">
          <span class="bCue">01:05</span>
          <meta itemprop="name" content="Tog Track One" />
        </div>
      </body>
    `);

    const details = importTracklistDetailsFromHtml(html);
    assert.equal(details.id, 'xyz987');
    assert.equal(details.performer, 'DJ Fallback');
    assert.equal(details.setTitle, 'Warehouse Session');
    assert.equal(details.date, '2026-08-01');
    assert.equal(details.genres, 'Techno');
    assert.equal(details.artworkUrl, 'https://www.1001tracklists.com/images/sets/cover.jpg');
    assert.equal(details.tracks.length, 1);
    assert.equal(details.tracks[0].cueSeconds, 65);

    const htmlWithProvidedUrl = padHtml(`
      <head>
        <title>Minimal Set</title>
      </head>
      <body>
        <div id="artworkTop"><img src="https://cdn.example.com/top.png" /></div>
      </body>
    `);
    const minimal = importTracklistDetailsFromHtml(
      htmlWithProvidedUrl,
      'https://www.1001tracklists.com/tracklist/min001/minimal.html',
    );
    assert.equal(minimal.id, 'min001');
    assert.equal(minimal.performer, 'Various Artists');
    assert.equal(minimal.setTitle, 'Minimal Set');
    assert.equal(minimal.artworkUrl, 'https://cdn.example.com/top.png');
  });

  it('extracts, normalizes, deduplicates, and sorts media sources by priority', () => {
    const html = padHtml(`
      <head>
        <link rel="canonical" href="https://www.1001tracklists.com/tracklist/media1/set.html" />
        <title>Media DJ - Multi Platform Set</title>
      </head>
      <body>
        <iframe src="//w.soundcloud.com/player/?url=https%3A%2F%2Fapi.soundcloud.com%2Ftracks%2F99999"></iframe>
        <iframe src="https://w.soundcloud.com/player/?url="></iframe>
        <iframe src="not a valid :// url w.soundcloud.com/player/"></iframe>
        <iframe data-src="https://www.youtube-nocookie.com/embed/AbCdEf12345"></iframe>
        <iframe data-original="https://player-widget.mixcloud.com/widget/iframe/?feed=%2Fdjmix%2Fsummer-set%2F&amp;hide_cover=1"></iframe>
        <iframe src="https://player-widget.mixcloud.com/widget/iframe/?hide_cover=1"></iframe>
        <iframe src="//hearthis.at/artist/mix-name/embed/"></iframe>
        <iframe src="//embed.podcasts.apple.com/us/podcast/show/id123"></iframe>
        <iframe src="https://www.bbc.co.uk/sounds/play/m001abcd"></iframe>
        <iframe src=""></iframe>

        <div data-feed="https://www.mixcloud.com/discover/top-mixes/"></div>
        <div data-href="https://www.mixcloud.com/djalpha/uploads/"></div>
        <div data-url="https://www.mixcloud.com/onlyone/"></div>
        <div data-src="https://notmixcloud.com/dj/show/"></div>
        <div data-feed="/mixcloud-dj/night-mix/"></div>
        <div data-href="//www.mixcloud.com/djgamma/club-mix/"></div>
        <div data-url="https://www.mixcloud.com/widget/iframe/?feed=https%3A%2F%2Fwww.mixcloud.com%2Fdjdelta%2Fdeep-mix%2F"></div>
        <div data-feed="https://mixcloud.com/::invalid"></div>
        <div data-feed="http://[::1]mixcloud.com/bad/url"></div>

        <script>
          const sc = "https://api.soundcloud.com/tracks/123456";
          const yt1 = "https://www.youtube.com/embed/ZzYyXx98765";
          const yt2 = 'id="ytWidget_11223344556"';
          const mcWidget = "https:\\/\\/player-widget.mixcloud.com\\/widget\\/iframe\\/?feed=%2Fdjepsilon%2Flive-set%2F";
          const mcDirect = "https://www.mixcloud.com/djzeta/afterhours/";
          const apple = "https://embed.podcasts.apple.com/gb/podcast/ep/id456";
          const bbc = "https://www.bbc.com/iplayer/episode/m002wxyz";
        </script>

        <div id="mediaTab1001">
          <a href="#local">skip</a>
          <a href="https://soundcloud.com/dj/live-set">SC</a>
          <a href="https://www.youtube.com/watch?v=99887766554">YT</a>
          <a href="https://hearthis.at/dj/radio/">HT</a>
          <a href="https://www.mixcloud.com/djtheta/vinyl/">MC</a>
          <a href="https://podcasts.apple.com/us/podcast/mix/id789">AP</a>
          <a href="https://www.bbc.co.uk/programmes/m003qrst">BBC1</a>
          <a href="https://www.bbc.co.uk/sounds/mix">BBC2</a>
          <a href="https://cdn.example.com/sets/live.mp3?token=1">MP3</a>
        </div>

        <a href="https://www.mixcloud.com/djiota/outside-tab/">Outside Mixcloud</a>
      </body>
    `);

    const details = importTracklistDetailsFromHtml(html);
    const urls = details.mediaSources.map((s) => s.url);

    // Priority order check: soundcloud < apple < hearthis < direct < bbc < youtube < mixcloud
    const priorityMap: Record<string, number> = {
      soundcloud: 1,
      apple: 2,
      hearthis: 3,
      direct: 4,
      bbc: 5,
      youtube: 6,
      mixcloud: 7,
      spotify: 8,
    };
    const ranks = details.mediaSources.map((s) => priorityMap[s.platform]);
    assert.deepEqual(ranks, [...ranks].sort((a, b) => a - b));

    // No duplicates
    assert.equal(new Set(urls).size, urls.length);

    // SoundCloud
    assert.ok(urls.includes('https://api.soundcloud.com/tracks/99999'));
    assert.ok(urls.includes('https://api.soundcloud.com/tracks/123456'));
    assert.ok(urls.includes('https://soundcloud.com/dj/live-set'));

    // Apple normalized from embed host
    assert.ok(urls.includes('https://podcasts.apple.com/us/podcast/show/id123'));
    assert.ok(urls.includes('https://podcasts.apple.com/gb/podcast/ep/id456'));
    assert.ok(urls.includes('https://podcasts.apple.com/us/podcast/mix/id789'));

    // HearThis & direct mp3
    assert.ok(urls.includes('https://hearthis.at/artist/mix-name/embed/'));
    assert.ok(urls.includes('https://hearthis.at/dj/radio/'));
    assert.ok(urls.includes('https://cdn.example.com/sets/live.mp3?token=1'));

    // BBC normalized and fallback
    assert.ok(urls.includes('https://www.bbc.co.uk/programmes/m001abcd'));
    assert.ok(urls.includes('https://www.bbc.co.uk/programmes/m002wxyz'));
    assert.ok(urls.includes('https://www.bbc.co.uk/programmes/m003qrst'));
    assert.ok(urls.includes('https://www.bbc.co.uk/sounds/mix'));

    // YouTube iframe, raw embed, ytWidget, and media tab
    assert.ok(urls.includes('https://www.youtube.com/watch?v=AbCdEf12345'));
    assert.ok(urls.includes('https://www.youtube.com/watch?v=ZzYyXx98765'));
    assert.ok(urls.includes('https://www.youtube.com/watch?v=11223344556'));
    assert.ok(urls.includes('https://www.youtube.com/watch?v=99887766554'));

    // Mixcloud valid URLs normalized
    assert.ok(urls.includes('https://www.mixcloud.com/djmix/summer-set/'));
    assert.ok(urls.includes('https://www.mixcloud.com/mixcloud-dj/night-mix/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djgamma/club-mix/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djdelta/deep-mix/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djepsilon/live-set/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djzeta/afterhours/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djtheta/vinyl/'));
    assert.ok(urls.includes('https://www.mixcloud.com/djiota/outside-tab/'));

    // Filtered out invalid / reserved Mixcloud URLs
    assert.ok(!urls.some((u) => u.includes('/discover/')));
    assert.ok(!urls.some((u) => u.includes('/uploads/')));
    assert.ok(!urls.some((u) => u.includes('/onlyone')));
    assert.ok(!urls.some((u) => u.includes('notmixcloud.com')));
  });
});
