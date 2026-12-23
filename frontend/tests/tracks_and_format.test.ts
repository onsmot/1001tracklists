import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { formatBytes, formatDuration } from '../src/shared/utils/format.ts';
import {
  countTracklistTimecodes,
  formatCueSeconds,
  hasTracklistTimecodes,
  parseCueTextToSeconds,
} from '../src/shared/utils/tracks.ts';

describe('tracks utils', () => {
  it('formats cue seconds into MM:SS and H:MM:SS', () => {
    assert.equal(formatCueSeconds(null), '');
    assert.equal(formatCueSeconds(-5), '');
    assert.equal(formatCueSeconds(0), '00:00');
    assert.equal(formatCueSeconds(75), '01:15');
    assert.equal(formatCueSeconds(3661), '1:01:01');
  });

  it('parses cue text safely and rejects invalid timestamps', () => {
    assert.equal(parseCueTextToSeconds(''), null);
    assert.equal(parseCueTextToSeconds('[05:30]'), 330);
    assert.equal(parseCueTextToSeconds('(1:02:03)'), 3723);
    assert.equal(parseCueTextToSeconds('90'), 90);
    assert.equal(parseCueTextToSeconds('10:65'), null);
    assert.equal(parseCueTextToSeconds('1:60:00'), null);
    assert.equal(parseCueTextToSeconds('not-a-time'), null);
  });

  it('checks and counts tracks with timecodes', () => {
    const empty = [
      { position: '01', cueSeconds: null, cueFormatted: '', title: 'Track A' },
      { position: '02', cueSeconds: null, cueFormatted: '', title: 'Track B' },
    ];
    assert.equal(hasTracklistTimecodes(empty), false);
    assert.equal(countTracklistTimecodes(empty), 0);
    assert.equal(countTracklistTimecodes(undefined), 0);

    const partial = [
      { position: '01', cueSeconds: 0, cueFormatted: '00:00', title: 'Track A' },
      { position: '02', cueSeconds: null, cueFormatted: '', title: 'Track B' },
      { position: '03', cueSeconds: 185, cueFormatted: '03:05', title: 'Track C' },
    ];
    assert.equal(hasTracklistTimecodes(partial), true);
    assert.equal(countTracklistTimecodes(partial), 2);
  });
});

describe('format utils', () => {
  it('formats byte sizes in megabytes', () => {
    assert.equal(formatBytes(0), '—');
    assert.equal(formatBytes(undefined), '—');
    assert.equal(formatBytes(10 * 1024 * 1024), '10.0 МБ');
  });

  it('formats duration in MM:SS and H:MM:SS', () => {
    assert.equal(formatDuration(0), '—');
    assert.equal(formatDuration(125), '02:05');
    assert.equal(formatDuration(3723), '1:02:03');
  });
});
