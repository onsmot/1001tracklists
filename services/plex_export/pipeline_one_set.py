#!/usr/bin/env python3
"""One-set end-to-end pipeline intended to run inside the `setcast` container.

Reads `/app/data/setcast.db` strictly read-only, downloads audio into a temp folder,
and exports a Plexamp-ready album folder to `/tmp/plex_one_set_stage/<DJ>/<YYYY - Set>/`.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path("/app")
if REPO_ROOT.exists() and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from export_one_set import (  # noqa: E402
    count_valid_cues,
    export_set,
    extract_tracklist_id,
    load_set_from_db,
    open_db_readonly,
)


def _read_proxy_from_db(db_path: Path) -> str:
    env_proxy = (os.environ.get("TRACKLISTS_PROXY_URL") or "").strip()
    if not db_path.exists():
        return env_proxy
    try:
        conn = open_db_readonly(db_path)
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'app_settings' LIMIT 1"
            ).fetchone()
            if row and row["value"]:
                import json

                parsed = json.loads(row["value"])
                ui_proxy = str(parsed.get("scraperProxyUrl") or "").strip()
                if ui_proxy:
                    return ui_proxy
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return env_proxy


def _normalize_target_url(id_or_url: str) -> tuple[str, str]:
    raw = (id_or_url or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        return extract_tracklist_id(raw), raw
    tid = extract_tracklist_id(raw)
    if not re.fullmatch(r"[a-z0-9]+", tid):
        raise ValueError(f"Invalid 1001Tracklists ID or URL: {id_or_url!r}")
    return tid, f"https://www.1001tracklists.com/tracklist/{tid}/index.html"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch, download, and split one 1001Tracklists set for Plexamp"
    )
    parser.add_argument("id_or_url", help="1001Tracklists ID or URL")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("/app/data/setcast.db"),
        help="Path to setcast.db (opened read-only)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/app/data"),
        help="Read-only location of cookies files",
    )
    parser.add_argument(
        "--stage-dir",
        type=Path,
        default=Path("/tmp/plex_one_set_stage"),
        help="Output staging folder inside the container",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path("/tmp/plex_one_set_work"),
        help="Temporary download folder (cleaned after export)",
    )
    parser.add_argument(
        "--format",
        choices=("mp3", "m4a"),
        default="mp3",
        help="Target audio format",
    )
    parser.add_argument(
        "--force-scrape",
        action="store_true",
        help="Always re-scrape 1001Tracklists instead of using cached metadata",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect metadata, timecodes, and media sources without downloading",
    )
    parser.add_argument(
        "--raw-only",
        action="store_true",
        help="Download audio + save metadata.json and cover.jpg to --stage-dir without cutting (for sets without timecodes)",
    )
    args = parser.parse_args()

    from backend.core import MediaSource
    from backend.modules.audio import (
        download_and_prepare_audio,
        search_external_media_sources,
    )
    from backend.modules.catalog import ScraperClient

    tid, target_url = _normalize_target_url(args.id_or_url)
    proxy_url = _read_proxy_from_db(args.db)

    metadata = None
    if not args.force_scrape and args.db.exists():
        metadata = load_set_from_db(args.db, tid)
        if metadata:
            print(
                f"[db] Loaded cached metadata for {tid}: "
                f"{count_valid_cues(metadata.get('tracks') or [])}/"
                f"{len(metadata.get('tracks') or [])} cues, "
                f"{len(metadata.get('mediaSources') or [])} media sources"
            )

    need_scrape = metadata is None or (
        not args.raw_only and count_valid_cues(metadata.get("tracks") or []) < 2
    )
    if metadata is not None and args.raw_only and not (metadata.get("tracks") or []):
        need_scrape = True

    if need_scrape:
        print(f"[scrape] Fetching {target_url} ...")
        scraper = ScraperClient(proxy_url=proxy_url)
        with scraper.role_scope("manual"):
            details = scraper.fetch_tracklist_details(target_url, force_refresh=True)
        metadata = details.to_dict()
        print(
            f"[scrape] Got '{details.title}': "
            f"{count_valid_cues(metadata.get('tracks') or [])}/"
            f"{len(details.tracks)} cues, {len(details.media_sources)} media sources"
        )

    assert metadata is not None
    raw_sources = metadata.get("mediaSources") or []
    media_sources = [MediaSource.from_dict(s) for s in raw_sources if isinstance(s, dict)]

    if not any(s.downloadable for s in media_sources):
        print("[search] No downloadable sources on page, searching externally...")
        found = search_external_media_sources(
            title=str(metadata.get("title") or ""),
            performer=str(metadata.get("performer") or ""),
            date=str(metadata.get("date") or ""),
            duration=str(metadata.get("duration") or ""),
            proxy_url=proxy_url,
            existing_urls={s.url for s in media_sources},
            min_score=35.0,
            max_results=5,
        )
        media_sources.extend(found)
        metadata["mediaSources"] = [s.to_dict() for s in media_sources]
        print(f"[search] Found {len(found)} external source(s)")

    print("Media sources:")
    for src in media_sources:
        print(f"  - [{src.platform}] {src.label}: {src.url}")

    if args.dry_run:
        if args.raw_only or count_valid_cues(metadata.get("tracks") or []) < 2:
            tracks = metadata.get("tracks") or []
            print(f"Set:       {metadata.get('performer') or ''} — {metadata.get('title') or tid}")
            print(f"Tracks:    {len(tracks)} (valid cues: {count_valid_cues(tracks)})")
            for idx, t in enumerate(tracks[:15], 1):
                print(f"  {idx:02d}. {t.get('title') or ''}")
            if len(tracks) > 15:
                print(f"  ... and {len(tracks) - 15} more tracks")
        else:
            export_set(
                metadata=metadata,
                audio_path=None,
                out_root=args.stage_dir,
                dry_run=True,
            )
        return 0

    if args.work_dir.exists():
        shutil.rmtree(args.work_dir)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.stage_dir.mkdir(parents=True, exist_ok=True)

    yt_cookies = args.data_dir / "youtube-cookies.txt"
    mc_cookies = args.data_dir / "mixcloud-cookies.txt"

    def _on_stage(stage: str, msg: str) -> None:
        print(f"[{stage}] {msg}", flush=True)

    try:
        result = download_and_prepare_audio(
            job_id=f"plex_{tid}",
            media_sources=media_sources,
            audio_format=args.format,
            title=str(metadata.get("title") or tid),
            performer=str(metadata.get("performer") or "Various Artists"),
            album=str(metadata.get("setTitle") or metadata.get("title") or tid),
            genre=str(metadata.get("genres") or "Electronic"),
            date=str(metadata.get("date") or ""),
            artwork_url=str(metadata.get("artworkUrl") or ""),
            allow_large_mtproto=True,
            youtube_cookies_path=str(yt_cookies) if yt_cookies.exists() else None,
            mixcloud_cookies_path=str(mc_cookies) if mc_cookies.exists() else None,
            proxy_url=proxy_url,
            data_dir=args.work_dir,
            on_stage=_on_stage,
        )
        audio_path = Path(result.audio_paths[0])
        cover_path = Path(result.cover_hq_path) if result.cover_hq_path else None

        if args.raw_only:
            import json

            stage_audio = args.stage_dir / f"source{audio_path.suffix.lower()}"
            shutil.move(str(audio_path), str(stage_audio))
            if cover_path and cover_path.exists():
                shutil.copyfile(cover_path, args.stage_dir / "cover.jpg")
            meta_file = args.stage_dir / "metadata.json"
            meta_file.write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"[raw] Saved: {stage_audio}")
            print(f"[raw] Saved: {meta_file}")
            return 0

        export_set(
            metadata=metadata,
            audio_path=audio_path,
            out_root=args.stage_dir,
            cover_path=cover_path,
            dry_run=False,
            remove_source=True,
        )
    finally:
        shutil.rmtree(args.work_dir, ignore_errors=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
