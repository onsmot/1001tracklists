"""Command-line entry point for the standalone mix-splitter test service."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from splitter import (
    PROFILES,
    analyze_mix,
    find_exact_transition,
    find_folder_tracklists,
    format_timestamp,
    probe_duration_sec,
    read_sidecar_tracklist,
)


def _cmd_window(args: argparse.Namespace) -> int:
    audio = Path(args.input)
    if not audio.exists():
        print(f"File not found: {audio}", file=sys.stderr)
        return 1
    dur = probe_duration_sec(audio)
    res = find_exact_transition(
        audio,
        args.start,
        args.end,
        profile=args.profile,
        margin_sec=args.margin,
        total_duration_sec=dur,
    )
    print(f"Exact transition: {format_timestamp(res.time_sec)} ({res.time_sec:.2f}s)")
    beat_info = f" | bpm={res.bpm:.1f} (beat_synced={res.beat_synced})" if res.bpm > 0 else ""
    print(
        f"Confidence: {res.confidence:.3f} | bass_swap={res.bass_swap_sec:.2f}s | "
        f"harmonic={res.harmonic_shift_sec:.2f}s | perc={res.perc_peak_sec:.2f}s{beat_info}"
    )
    if res.candidates:
        alts = ", ".join(f"{c.time_sec:.2f}s ({c.score:.2f})" for c in res.candidates)
        print(f"Candidates: {alts}")
    return 0


def _cmd_split(args: argparse.Namespace) -> int:
    audio = Path(args.input)
    if not audio.exists():
        print(f"File not found: {audio}", file=sys.stderr)
        return 1
    if args.tracklist:
        tl_path = Path(args.tracklist)
        if not tl_path.exists():
            print(f"Tracklist not found: {tl_path}", file=sys.stderr)
            return 1
        tracklist_text = read_sidecar_tracklist(tl_path)
    else:
        sidecars = find_folder_tracklists(audio)
        if not sidecars:
            print(
                "No --tracklist provided and no .txt/.cue/.lrc found next to the audio file",
                file=sys.stderr,
            )
            return 1
        tl_path = sidecars[0]
        tracklist_text = read_sidecar_tracklist(tl_path)
        print(f"[mix-splitter] Loaded tracklist from folder: {tl_path.name}")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    cut_dir = (out_dir / "tracks") if args.cut else None

    result = analyze_mix(
        audio,
        tracklist_text,
        profile=args.profile,
        use_shazam=args.identify,
        shazam_step_sec=args.shazam_step,
        cut_output_dir=cut_dir,
        stream_copy=not args.reencode,
        log_fn=lambda msg: print(f"[mix-splitter] {msg}"),
    )
    (out_dir / "tracklist.txt").write_text(result.tracklist_txt, encoding="utf-8")
    (out_dir / "mix.cue").write_text(result.cue_content, encoding="utf-8")
    (out_dir / "result.json").write_text(
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("")
    bpm_str = f" | BPM: ~{result.avg_bpm:.1f}" if result.avg_bpm > 0 else ""
    sh_str = f" | Shazam queries: {result.shazam_queries}" if result.shazam_queries > 0 else ""
    print(f"Mode: {result.mode} | Profile: {result.profile} | Duration: {result.duration_sec:.1f}s{bpm_str}{sh_str}")
    print("--- TRACKLIST ---")
    print(result.tracklist_txt.rstrip())
    print(f"\nSaved to: {out_dir}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone DJ mix splitter (experimental)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_win = sub.add_parser("window", help="Find exact transition inside [start, end]")
    p_win.add_argument("--input", required=True, help="Path to mix audio file")
    p_win.add_argument("--start", type=float, required=True, help="Window start (seconds)")
    p_win.add_argument("--end", type=float, required=True, help="Window end (seconds)")
    p_win.add_argument("--margin", type=float, default=0.0, help="Ignore edge margin (seconds)")
    p_win.add_argument("--profile", choices=sorted(PROFILES.keys()), default="auto")
    p_win.set_defaults(func=_cmd_window)

    p_sp = sub.add_parser("split", help="Split full mix using a plain, timestamped, or folder tracklist")
    p_sp.add_argument("--input", required=True, help="Path to mix audio file")
    p_sp.add_argument("--tracklist", default="", help="Optional path to .txt/.cue/.lrc (auto-reads folder if omitted)")
    p_sp.add_argument("--out", default="./mix_out", help="Output directory")
    p_sp.add_argument("--profile", choices=sorted(PROFILES.keys()), default="auto")
    p_sp.add_argument("--identify", action="store_true", help="Enable optional shazamio anchor scan")
    p_sp.add_argument("--shazam-step", type=float, default=60.0, help="Shazam sample interval (s)")
    p_sp.add_argument("--cut", action="store_true", help="Cut mix into separate MP3 tracks")
    p_sp.add_argument("--reencode", action="store_true", help="Re-encode 320k MP3 instead of stream copy")
    p_sp.set_defaults(func=_cmd_split)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
