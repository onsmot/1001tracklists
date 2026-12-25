#!/usr/bin/env python3
"""Standalone exporter: cut a single DJ set with timecodes into a Plexamp album folder.

Uses only Python 3 standard library + ffmpeg/ffprobe. Never modifies the source database.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r'[\\/*?:"<>|\x00-\x1f]+')
MULTISPACE_RE = re.compile(r"\s+")
TRAILING_DATE_RE = re.compile(r"\s+(\d{4}-\d{2}-\d{2})$")
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
TRACKLIST_ID_RE = re.compile(r"/tracklist/([a-z0-9]+)(?:/|$)", re.I)


def sanitize_filename(name: str, fallback: str = "Unknown") -> str:
    cleaned = SAFE_NAME_RE.sub(" ", name or "")
    cleaned = MULTISPACE_RE.sub(" ", cleaned).strip(" .")
    return cleaned[:140] if cleaned else fallback


def extract_tracklist_id(id_or_url: str) -> str:
    raw = (id_or_url or "").strip()
    m = TRACKLIST_ID_RE.search(raw)
    if m:
        return m.group(1).lower()
    return raw.lower()


def parse_cue_to_seconds(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and math.isfinite(raw):
        val = int(raw)
        return val if val >= 0 else None
    text = str(raw).strip().strip("[]()")
    if not text:
        return None
    if re.fullmatch(r"\d+", text):
        return int(text)
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        if nums[1] >= 60:
            return None
        return nums[0] * 60 + nums[1]
    if nums[1] >= 60 or nums[2] >= 60:
        return None
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def format_cue_hms(seconds: int) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_cue_index_msf(seconds: int) -> str:
    sec = max(0, int(seconds))
    total_min, s = divmod(sec, 60)
    return f"{total_min:02d}:{s:02d}:00"


def split_artist_title(raw_title: str, default_artist: str) -> tuple[str, str]:
    clean = MULTISPACE_RE.sub(" ", (raw_title or "").strip())
    if " - " in clean:
        artist, title = clean.split(" - ", 1)
        if artist.strip() and title.strip():
            return artist.strip(), title.strip()
    return default_artist or "Unknown Artist", clean or "Untitled"


def split_performer_and_set(full_title: str) -> tuple[str, str]:
    clean = TRAILING_DATE_RE.sub("", (full_title or "").strip()).strip()
    if " - " in clean:
        performer, set_title = clean.split(" - ", 1)
        if performer.strip() and set_title.strip():
            return performer.strip(), set_title.strip()
    return "Various Artists", clean or "DJ Set"


def extract_year(date_str: str, title: str) -> str:
    for candidate in (date_str or "", title or ""):
        m = YEAR_RE.search(candidate)
        if m:
            return m.group(0)
    return ""


def normalize_timed_tracks(raw_tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep tracks that have reliable, non-decreasing cue points."""
    candidates: list[dict[str, Any]] = []
    for idx, t in enumerate(raw_tracks):
        if not isinstance(t, dict):
            continue
        title = str(t.get("title") or "").strip()
        if not title:
            continue
        cue = parse_cue_to_seconds(t.get("cueSeconds"))
        if cue is None:
            cue = parse_cue_to_seconds(t.get("cueFormatted"))
        if cue is None:
            continue
        # Treat 0 after the first track as a missing placeholder cue.
        if cue == 0 and idx > 0 and candidates:
            continue
        candidates.append(
            {
                "position": str(t.get("position") or f"{idx + 1:02d}"),
                "cueSeconds": cue,
                "title": title,
                "label": str(t.get("label") or "").strip() or None,
            }
        )

    if not candidates:
        return []
    # Deduplicate identical timestamps while keeping order; enforce monotonic order.
    ordered: list[dict[str, Any]] = []
    last_sec = -1
    for item in sorted(candidates, key=lambda x: x["cueSeconds"]):
        sec = int(item["cueSeconds"])
        if sec <= last_sec:
            continue
        last_sec = sec
        ordered.append(item)
    return ordered


def count_valid_cues(raw_tracks: list[dict[str, Any]]) -> int:
    return len(normalize_timed_tracks(raw_tracks))


def open_db_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def load_set_from_db(db_path: Path, id_or_url: str) -> dict[str, Any] | None:
    tid = extract_tracklist_id(id_or_url)
    conn = open_db_readonly(db_path)
    try:
        cached_row = conn.execute(
            "SELECT data FROM tracklist_cache WHERE lower(tracklist_id) = ? LIMIT 1",
            (tid,),
        ).fetchone()
        hist_row = conn.execute(
            "SELECT data FROM history WHERE lower(tracklist_id) = ? LIMIT 1",
            (tid,),
        ).fetchone()
        cue_row = conn.execute(
            "SELECT tracks_json FROM cue_points WHERE lower(tracklist_id) = ? LIMIT 1",
            (tid,),
        ).fetchone()

        meta: dict[str, Any] = {}
        if cached_row:
            meta.update(json.loads(cached_row["data"]))
        if hist_row:
            hdata = json.loads(hist_row["data"])
            for k in (
                "tracklistId",
                "tracklistUrl",
                "title",
                "performer",
                "date",
                "genres",
                "artworkUrl",
                "tracks",
            ):
                if hdata.get(k) and not meta.get(k):
                    meta[k] = hdata[k]
            if hdata.get("tracks") and count_valid_cues(hdata["tracks"]) > count_valid_cues(
                meta.get("tracks") or []
            ):
                meta["tracks"] = hdata["tracks"]
        if cue_row:
            cue_tracks = json.loads(cue_row["tracks_json"])
            if isinstance(cue_tracks, list) and count_valid_cues(
                cue_tracks
            ) >= count_valid_cues(meta.get("tracks") or []):
                meta["tracks"] = cue_tracks

        if not meta:
            return None
        meta.setdefault("id", tid)
        if not meta.get("url") and meta.get("tracklistUrl"):
            meta["url"] = meta["tracklistUrl"]
        if not meta.get("setTitle"):
            perf, stitle = split_performer_and_set(str(meta.get("title") or ""))
            meta["performer"] = meta.get("performer") or perf
            meta["setTitle"] = stitle
        return meta
    finally:
        conn.close()


def list_sets_with_timecodes(db_path: Path, limit: int = 30) -> list[dict[str, Any]]:
    conn = open_db_readonly(db_path)
    try:
        ids: list[str] = []
        seen: set[str] = set()
        for sql in (
            "SELECT tracklist_id FROM cue_points ORDER BY updated_at DESC LIMIT 200",
            "SELECT tracklist_id FROM history ORDER BY published_at DESC LIMIT 200",
            "SELECT tracklist_id FROM tracklist_cache ORDER BY fetched_at DESC LIMIT 200",
        ):
            try:
                rows = conn.execute(sql).fetchall()
            except sqlite3.OperationalError:
                continue
            for r in rows:
                tid = str(r["tracklist_id"] or "").strip()
                if tid and tid.lower() not in seen:
                    seen.add(tid.lower())
                    ids.append(tid)

        found: list[dict[str, Any]] = []
        for tid in ids:
            meta = load_set_from_db(db_path, tid)
            if not meta:
                continue
            tracks = meta.get("tracks") or []
            cues = count_valid_cues(tracks)
            if cues >= 2:
                found.append(
                    {
                        "id": meta.get("id") or tid,
                        "title": meta.get("title") or tid,
                        "date": meta.get("date") or "",
                        "totalTracks": len(tracks),
                        "timedTracks": cues,
                        "hasSources": bool(meta.get("mediaSources")),
                    }
                )
            if len(found) >= limit:
                break
        return found
    finally:
        conn.close()


def probe_duration_seconds(audio_path: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    dur = float(res.stdout.strip())
    if not math.isfinite(dur) or dur <= 0:
        raise RuntimeError(f"Invalid audio duration from ffprobe: {res.stdout!r}")
    return dur


def prepare_cover_jpg(
    *,
    cover_path: Path | None,
    artwork_url: str,
    dest_cover: Path,
) -> bool:
    if cover_path and cover_path.exists():
        shutil.copyfile(cover_path, dest_cover)
        return True
    if not artwork_url or not artwork_url.lower().startswith(("http://", "https://")):
        return False
    tmp_raw = dest_cover.parent / ".cover_raw"
    try:
        req = urllib.request.Request(artwork_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status < 200 or resp.status >= 300:
                return False
            data = resp.read(15 * 1024 * 1024)
        if len(data) < 64:
            return False
        tmp_raw.write_bytes(data)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(tmp_raw),
                "-vf",
                "scale=1000:1000:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-q:v",
                "2",
                str(dest_cover),
            ],
            check=True,
            timeout=60,
        )
        return dest_cover.exists()
    except Exception as exc:
        print(f"[warn] Could not fetch cover artwork: {exc}", file=sys.stderr)
        dest_cover.unlink(missing_ok=True)
        return False
    finally:
        tmp_raw.unlink(missing_ok=True)


def write_cue_and_txt(
    *,
    out_dir: Path,
    performer: str,
    album_name: str,
    source_url: str,
    segments: list[dict[str, Any]],
) -> None:
    cue_lines = [
        f'PERFORMER "{performer.replace(chr(34), "")}"',
        f'TITLE "{album_name.replace(chr(34), "")}"',
    ]
    if source_url:
        cue_lines.append(f'REM COMMENT "Source: {source_url}"')
    txt_lines = [f"{performer} — {album_name}"]
    if source_url:
        txt_lines.append(source_url)
    txt_lines.append("")

    for seg in segments:
        idx = int(seg["trackNum"])
        fname = seg["filename"]
        artist = str(seg["artist"]).replace('"', "")
        title = str(seg["title"]).replace('"', "")
        cue_lines.append(f'FILE "{fname}" {"MP3" if fname.lower().endswith(".mp3") else "WAVE"}')
        cue_lines.append(f"  TRACK {idx:02d} AUDIO")
        cue_lines.append(f'    TITLE "{title}"')
        cue_lines.append(f'    PERFORMER "{artist}"')
        cue_lines.append("    INDEX 01 00:00:00")
        txt_lines.append(
            f"[{format_cue_hms(seg['startSec'])}] {seg['artist']} - {seg['title']}"
        )

    (out_dir / "tracklist.cue").write_text("\n".join(cue_lines) + "\n", encoding="utf-8")
    (out_dir / "tracklist.txt").write_text("\n".join(txt_lines) + "\n", encoding="utf-8")


def export_set(
    *,
    metadata: dict[str, Any],
    audio_path: Path | None,
    out_root: Path,
    cover_path: Path | None = None,
    dry_run: bool = False,
    remove_source: bool = False,
) -> Path:
    full_title = str(metadata.get("title") or "DJ Set").strip()
    performer = str(metadata.get("performer") or "").strip()
    set_title = str(metadata.get("setTitle") or "").strip()
    if not performer or not set_title:
        p_guess, s_guess = split_performer_and_set(full_title)
        performer = performer or p_guess
        set_title = set_title or s_guess

    date_str = str(metadata.get("date") or "").strip()
    year = extract_year(date_str, full_title)
    genres = str(metadata.get("genres") or "").strip()
    artwork_url = str(metadata.get("artworkUrl") or "").strip()
    source_url = str(metadata.get("url") or metadata.get("tracklistUrl") or "").strip()

    album_name = f"{year} - {set_title}" if year and not set_title.startswith(year) else set_title
    dj_dir_name = sanitize_filename(performer, "Various Artists")
    album_dir_name = sanitize_filename(album_name, "DJ Set")
    out_dir = out_root / dj_dir_name / album_dir_name

    timed_tracks = normalize_timed_tracks(metadata.get("tracks") or [])
    if not timed_tracks:
        raise ValueError("No valid timecodes found in tracklist metadata.")

    total_tracks = len(timed_tracks)
    ext = audio_path.suffix.lower() if audio_path else ".mp3"
    if ext not in (".mp3", ".m4a"):
        ext = ".mp3"

    total_dur: float | None = None
    if audio_path and audio_path.exists():
        total_dur = probe_duration_seconds(audio_path)

    segments: list[dict[str, Any]] = []
    for idx, t in enumerate(timed_tracks):
        start_sec = int(t["cueSeconds"])
        if idx + 1 < total_tracks:
            end_sec = int(timed_tracks[idx + 1]["cueSeconds"])
        elif total_dur is not None:
            end_sec = max(start_sec, int(round(total_dur)))
        else:
            end_sec = -1
        if total_dur is not None and start_sec >= total_dur:
            break
        if end_sec != -1 and end_sec <= start_sec:
            continue
        artist, title = split_artist_title(t["title"], performer)
        track_num = len(segments) + 1
        filename = sanitize_filename(f"{track_num:02d} - {artist} - {title}") + ext
        segments.append(
            {
                "trackNum": track_num,
                "startSec": start_sec,
                "endSec": end_sec,
                "artist": artist,
                "title": title,
                "filename": filename,
            }
        )

    if not segments:
        raise ValueError("No valid audio segments computed from timecodes.")

    print(f"Set:       {performer} — {album_name}")
    print(f"Target:    {out_dir}")
    print(f"Segments:  {len(segments)} (source tracks: {len(metadata.get('tracks') or [])})")
    if total_dur is not None:
        print(f"Duration:  {format_cue_hms(int(round(total_dur)))}")
    for seg in segments[:10]:
        end_lbl = format_cue_hms(seg["endSec"]) if seg["endSec"] >= 0 else "END"
        print(f"  {seg['trackNum']:02d}. [{format_cue_hms(seg['startSec'])} -> {end_lbl}] {seg['artist']} - {seg['title']}")
    if len(segments) > 10:
        print(f"  ... and {len(segments) - 10} more tracks")

    if dry_run:
        return out_dir

    if not audio_path or not audio_path.exists():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    cover_file = out_dir / "cover.jpg"
    has_cover = prepare_cover_jpg(
        cover_path=cover_path,
        artwork_url=artwork_url,
        dest_cover=cover_file,
    )

    real_total = len(segments)
    for seg in segments:
        out_file = out_dir / seg["filename"]
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(seg["startSec"]),
        ]
        if seg["endSec"] > seg["startSec"]:
            cmd.extend(["-to", str(seg["endSec"])])
        cmd.extend(["-i", str(audio_path)])

        if has_cover and ext == ".mp3":
            cmd.extend(
                [
                    "-i",
                    str(cover_file),
                    "-map",
                    "0:a",
                    "-map",
                    "1:v",
                    "-c:a",
                    "copy",
                    "-c:v",
                    "copy",
                    "-id3v2_version",
                    "3",
                    "-metadata:s:v",
                    "title=Album cover",
                    "-metadata:s:v",
                    "comment=Cover (front)",
                    "-disposition:v",
                    "attached_pic",
                ]
            )
        else:
            cmd.extend(["-vn", "-c:a", "copy"])

        cmd.extend(
            [
                "-metadata",
                f"title={seg['title']}",
                "-metadata",
                f"artist={seg['artist']}",
                "-metadata",
                f"album={album_name}",
                "-metadata",
                f"album_artist={performer}",
                "-metadata",
                f"track={seg['trackNum']}/{real_total}",
            ]
        )
        if year:
            cmd.extend(["-metadata", f"date={year}"])
        if genres:
            cmd.extend(["-metadata", f"genre={genres}"])
        cmd.append(str(out_file))
        subprocess.run(cmd, check=True, timeout=300)

    write_cue_and_txt(
        out_dir=out_dir,
        performer=performer,
        album_name=album_name,
        source_url=source_url,
        segments=segments,
    )

    if remove_source:
        audio_path.unlink(missing_ok=True)

    print(f"Export complete: {out_dir} ({real_total} files)")
    return out_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Export one SetCast DJ set for Plexamp")
    parser.add_argument("--db", type=Path, help="Path to read-only copy of setcast.db")
    parser.add_argument("--id", help="Tracklist ID or 1001Tracklists URL")
    parser.add_argument("--metadata-json", type=Path, help="Path to TracklistDetails JSON file")
    parser.add_argument("--audio", type=Path, help="Path to downloaded MP3/M4A source file")
    parser.add_argument("--cover", type=Path, help="Optional local cover.jpg path")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("/tmp/plex_one_set_stage"),
        help="Output root folder (creates <DJ>/<YYYY - Set>/)",
    )
    parser.add_argument(
        "--list-with-timecodes",
        action="store_true",
        help="List sets in --db that have >= 2 valid timecodes",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print plan without cutting")
    parser.add_argument("--remove-source", action="store_true", help="Delete source audio after cut")
    args = parser.parse_args()

    if args.list_with_timecodes:
        if not args.db:
            parser.error("--list-with-timecodes requires --db")
        sets = list_sets_with_timecodes(args.db)
        if not sets:
            print("No sets with >= 2 valid timecodes found in DB.")
            return 0
        for row in sets:
            src_flag = "sources" if row["hasSources"] else "no-sources"
            print(
                f"{row['id']}\t{row['timedTracks']}/{row['totalTracks']} cues\t{src_flag}\t{row['date']}\t{row['title']}"
            )
        return 0

    metadata: dict[str, Any] | None = None
    if args.metadata_json:
        metadata = json.loads(args.metadata_json.read_text(encoding="utf-8"))
    elif args.db and args.id:
        metadata = load_set_from_db(args.db, args.id)
        if not metadata:
            print(f"Tracklist {args.id!r} not found in {args.db}", file=sys.stderr)
            return 2
    else:
        parser.error("Specify either --metadata-json or both --db and --id")

    export_set(
        metadata=metadata,
        audio_path=args.audio,
        out_root=args.out,
        cover_path=args.cover,
        dry_run=args.dry_run,
        remove_source=args.remove_source,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
