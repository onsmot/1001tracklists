"""End-to-end unit tests for services/mix-splitter using ffmpeg-synthesized mixes."""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def _load_splitter():
    path = Path(__file__).resolve().parent / "splitter.py"
    spec = importlib.util.spec_from_file_location("mix_splitter_mod", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mix_splitter_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


ms = _load_splitter()


def _synth_three_track_mix(out_mp3: Path, *, seg_sec: int = 24) -> tuple[float, float]:
    """Build a real 3-track MP3 with distinct bass/mid/high profiles.

    Track 1 (0..24s): deep sub bass (55 Hz) + warm tone (220 Hz)
    Track 2 (24..48s): punchy mid-high lead (660 Hz + 1980 Hz), no sub bass
    Track 3 (48..72s): heavy bass swap (82 Hz) + crisp highs (3200 Hz)
    """
    filter_complex = (
        f"sine=frequency=55:duration={seg_sec}:sample_rate=44100[s1a];"
        f"sine=frequency=220:duration={seg_sec}:sample_rate=44100[s1b];"
        f"[s1a][s1b]amix=inputs=2:weights='0.8 0.3'[t1];"
        f"sine=frequency=660:duration={seg_sec}:sample_rate=44100[s2a];"
        f"sine=frequency=1980:duration={seg_sec}:sample_rate=44100[s2b];"
        f"[s2a][s2b]amix=inputs=2:weights='0.6 0.4'[t2];"
        f"sine=frequency=82:duration={seg_sec}:sample_rate=44100[s3a];"
        f"sine=frequency=3200:duration={seg_sec}:sample_rate=44100[s3b];"
        f"[s3a][s3b]amix=inputs=2:weights='0.9 0.4'[t3];"
        f"[t1][t2][t3]concat=n=3:v=0:a=1[out]"
    )
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-filter_complex", filter_complex,
        "-map", "[out]",
        "-acodec", "libmp3lame", "-b:a", "128k",
        str(out_mp3),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return float(seg_sec), float(seg_sec * 2)


class MixSplitterTests(unittest.TestCase):
    def test_parse_tracklist_and_cue_formatting(self) -> None:
        raw = (
            "Tracklist:\n"
            "01. Artist One - Intro Track [Label A]\n"
            "[12:10] Artist Two — Second Track\n"
            "01:02:30 - Artist Three - Finale\n"
        )
        entries = ms.parse_tracklist_text(raw)
        self.assertEqual(len(entries), 3)
        self.assertEqual((entries[0].artist, entries[0].title, entries[0].hint_sec), ("Artist One", "Intro Track", None))
        self.assertEqual((entries[1].artist, entries[1].title, entries[1].hint_sec), ("Artist Two", "Second Track", 730.0))
        self.assertEqual((entries[2].artist, entries[2].title, entries[2].hint_sec), ("Artist Three", "Finale", 3750.0))

        self.assertEqual(ms.format_cue_time(0.0), "00:00:00")
        self.assertEqual(ms.format_cue_time(730.4), "12:10:30")
        self.assertEqual(ms.format_timestamp(3750.0), "01:02:30")

    def test_folder_sidecar_discovery_and_cue_lrc_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            mix = d / "Urbana 766.mp3"
            mix.write_bytes(b"fake")
            (d / "readme.txt").write_text("ignore me", encoding="utf-8")
            (d / "mix.cue").write_text(
                'PERFORMER "DJ"\n'
                'TITLE "Urbana 766"\n'
                'FILE "Urbana 766.mp3" MP3\n'
                "  TRACK 01 AUDIO\n"
                '    TITLE "Intro"\n'
                '    PERFORMER "Alpha"\n'
                "    INDEX 01 00:00:00\n"
                "  TRACK 02 AUDIO\n"
                '    TITLE "Peak"\n'
                '    PERFORMER "Beta"\n'
                "    INDEX 01 65:12:30\n",
                encoding="utf-8",
            )
            (d / "Urbana 766.lrc").write_text(
                "[ar:DJ]\n[ti:Urbana 766]\n[00:00.00] Alpha - Intro\n[04:15.50] Beta - Peak\n",
                encoding="utf-8",
            )
            (d / "tracklist.txt").write_text("01. Alpha - Intro\n02. Beta - Peak\n", encoding="utf-8")

            found = ms.find_folder_tracklists(mix)
            self.assertEqual([p.name for p in found], ["tracklist.txt", "mix.cue", "Urbana 766.lrc"])

            cue_txt = ms.read_sidecar_tracklist(d / "mix.cue")
            self.assertIn("00:00:00 Alpha - Intro", cue_txt)
            self.assertIn("01:05:12 Beta - Peak", cue_txt)

            lrc_txt = ms.read_sidecar_tracklist(d / "Urbana 766.lrc")
            self.assertNotIn("[ar:", lrc_txt)
            self.assertEqual(len(ms.parse_tracklist_text(lrc_txt)), 2)

    def test_features_beats_sse_and_smart_shazam_points(self) -> None:
        sr = ms.ANALYSIS_SR
        samples = [0.6 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(sr * 2)]
        feats = ms.extract_frame_features(samples, sample_rate=sr)
        self.assertGreater(len(feats.bands), 10)
        self.assertEqual(len(feats.bands[0]), ms.NUM_BANDS)
        self.assertEqual(len(feats.mfcc[0]), ms.NUM_MFCC)
        self.assertEqual(len(feats.chroma[0]), ms.NUM_CHROMA)
        self.assertEqual(len(feats.combined_vectors()[0]), 12 + 12 + 3)

        # Synthetic 120 BPM onset impulse train (~0.5s period)
        step = 0.05
        env = [1.0 if (i % 10 == 0) else 0.05 for i in range(160)]
        bpm, beats = ms.estimate_beats(env, step, bpm_min=90.0, bpm_max=160.0)
        self.assertTrue(114.0 <= bpm <= 126.0, f"unexpected bpm={bpm}")
        self.assertGreater(len(beats), 8)

        # Optimal SSE segmentation finds exact step changes between 3 constant regions
        vecs = [[1.0, 0.0]] * 15 + [[0.0, 1.0]] * 15 + [[-1.0, 0.0]] * 15
        cuts = ms.segment_mix_optimal_sse(vecs, frame_step=1.0, num_segments=3, block_sec=1.0)
        self.assertEqual(len(cuts), 2)
        self.assertAlmostEqual(cuts[0], 15.0, delta=1.5)
        self.assertAlmostEqual(cuts[1], 30.0, delta=1.5)

        pts = ms.build_smart_sample_points([(0.0, 120.0), (120.0, 420.0)], 420.0, clip_sec=12.0)
        self.assertEqual(len(pts), 3)
        self.assertTrue(all(0.0 <= p <= 408.0 for p in pts))
        self.assertTrue(40.0 <= pts[0] <= 70.0)

    def test_anchor_alignment_rejects_out_of_order_shazam_noise(self) -> None:
        entries = ms.parse_tracklist_text(
            "01. Alpha - One\n02. Beta - Two\n03. Gamma - Three\n04. Delta - Four"
        )
        anchors = [
            ms.AnchorHit(20.0, "Alpha", "One", "Alpha - One"),
            ms.AnchorHit(120.0, "Delta", "Four", "Delta - Four"),  # false early spike
            ms.AnchorHit(180.0, "Beta", "Two", "Beta - Two"),
            ms.AnchorHit(300.0, "Gamma", "Three", "Gamma - Three"),
            ms.AnchorHit(420.0, "Delta", "Four", "Delta - Four"),
        ]
        spans = ms.align_anchors_to_tracklist(anchors, entries)
        self.assertEqual(sorted(spans.keys()), [0, 1, 2, 3])
        self.assertEqual(spans[3], (420.0, 420.0))  # false early hit filtered out

    def test_real_audio_window_sse_split_cue_and_cut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mix_path = Path(tmp) / "test_mix.mp3"
            t1, t2 = _synth_three_track_mix(mix_path, seg_sec=24)

            # 1. Exact window transition detection (around 24.0s)
            win_res = ms.find_exact_transition(
                mix_path, 14.0, 34.0, profile="techno_long", total_duration_sec=72.0
            )
            self.assertLess(abs(win_res.time_sec - t1), 2.5, f"got {win_res.time_sec}, expected ~{t1}")
            self.assertGreater(win_res.confidence, 0.3)

            # 2. Full mix split with NO timestamps (spectral_sse) + cut MP3s
            tl = (
                "01. Sub Lead - Warm Intro\n"
                "02. Synth Lead - Mid Shift\n"
                "03. Bass Return - Heavy Outro\n"
            )
            cut_dir = Path(tmp) / "tracks"
            result = ms.analyze_mix(
                mix_path,
                tl,
                profile="auto",
                cut_output_dir=cut_dir,
            )
            self.assertEqual(result.mode, "novelty_dp")
            self.assertEqual(len(result.tracks), 3)
            self.assertLess(abs(result.transitions[0].time_sec - t1), 2.5)
            self.assertLess(abs(result.transitions[1].time_sec - t2), 2.5)
            self.assertIn('INDEX 01 00:00:00', result.cue_content)
            self.assertIn('FILE "test_mix.mp3" MP3', result.cue_content)
            self.assertEqual(len(list(cut_dir.glob("*.mp3"))), 3)

            # 3. Shazam-style anchor override mode
            anchors = [
                ms.AnchorHit(8.0, "Sub Lead", "Warm Intro", "Sub Lead - Warm Intro"),
                ms.AnchorHit(36.0, "Synth Lead", "Mid Shift", "Synth Lead - Mid Shift"),
                ms.AnchorHit(62.0, "Bass Return", "Heavy Outro", "Bass Return - Heavy Outro"),
            ]
            sh_res = ms.analyze_mix(
                mix_path,
                tl,
                profile="bass_breaks",
                anchors_override=anchors,
            )
            self.assertEqual(sh_res.mode, "shazam_beat_refined")
            self.assertLess(abs(sh_res.transitions[0].time_sec - t1), 2.5)
            self.assertLess(abs(sh_res.transitions[1].time_sec - t2), 2.5)

    def test_breakdown_mask_and_novelty_dp(self) -> None:
        # Simulate 3 tracks (100s each) with a deep internal breakdown drop at 60s
        # and real transition peaks at 100s and 200s.
        sub = [12.0] * 300
        for t in range(55, 65):
            sub[t] = 0.1
        mask = ms._breakdown_mask(sub, half_win=4, strength=1.0)
        self.assertLess(mask[60], 0.3)
        self.assertGreater(mask[100], 0.99)

        score = [0.2] * 300
        score[60] = 5.0 * mask[60]  # suppressed breakdown spike
        score[100] = 3.5 * mask[100]
        score[200] = 3.5 * mask[200]
        cuts = ms.segment_mix_novelty_dp(score, frame_step=1.0, num_segments=3, prior_lam=1.8, step_sec=2.0)
        self.assertEqual(len(cuts), 2)
        self.assertLess(abs(cuts[0] - 100.0), 4.0, f"got {cuts}")
        self.assertLess(abs(cuts[1] - 200.0), 4.0, f"got {cuts}")

    def test_shazam_binary_search_narrows_wide_gap(self) -> None:
        entries = ms.parse_tracklist_text("01. Alpha - One\n02. Beta - Two\n03. Gamma - Three")
        initial = {0: (20.0, 20.0), 1: (300.0, 300.0), 2: (520.0, 520.0)}
        true_cuts = (210.0, 420.0)
        called: list[float] = []

        def fake_recognize(start_sec: float):
            called.append(start_sec)
            mid = start_sec + 6.0
            if mid < true_cuts[0]:
                return ms.AnchorHit(mid, "Alpha", "One", "Alpha - One")
            if mid < true_cuts[1]:
                return ms.AnchorHit(mid, "Beta", "Two", "Beta - Two")
            return ms.AnchorHit(mid, "Gamma", "Three", "Gamma - Three")

        refined, queries, hits = ms.refine_transition_windows_shazam(
            entries,
            initial,
            600.0,
            fake_recognize,
            target_gap_sec=45.0,
            max_iters_per_gap=3,
            max_queries=10,
        )
        self.assertGreater(queries, 0)
        self.assertEqual(hits, queries)
        self.assertLessEqual(refined[1][0] - refined[0][1], 45.0)
        self.assertLessEqual(refined[2][0] - refined[1][1], 45.0)
        self.assertLessEqual(refined[0][1], true_cuts[0])
        self.assertGreaterEqual(refined[1][0], true_cuts[0])

    def test_separated_features_trained_weights_and_pipeline(self) -> None:
        import json

        sr = ms.ANALYSIS_SR
        # 12s synthetic audio spanning two distinct frequencies
        s1 = [0.6 * math.sin(2.0 * math.pi * 110.0 * i / sr) for i in range(sr * 6)]
        s2 = [0.6 * math.sin(2.0 * math.pi * 880.0 * i / sr) for i in range(sr * 6)]
        feats = ms.extract_frame_features(s1 + s2, sample_rate=sr)
        table, step = ms.extract_1s_feature_table(feats, "auto")
        self.assertGreater(step, 0.5)
        for col in ("z_mfcc", "z_chroma", "z_spec", "z_bass", "z_perc", "bd_mask"):
            self.assertIn(col, table)
            self.assertEqual(len(table[col]), len(table["t_sec"]))
        x_mat = ms.build_ml_feature_vectors(table)
        self.assertEqual(len(x_mat[0]), len(ms.ML_FEATURE_NAMES))

        # Verify optional trained_weights.json overrides Stage-1 score cleanly
        with tempfile.TemporaryDirectory() as tmp:
            wp = Path(tmp) / "trained_weights.json"
            w = [0.0] * len(ms.ML_FEATURE_NAMES)
            w[0] = 1.5
            wp.write_text(
                json.dumps(
                    {
                        "feature_names": list(ms.ML_FEATURE_NAMES),
                        "models": {"global": {"weights": w, "bias": -0.5, "prior_lam": 2.1}},
                    }
                ),
                encoding="utf-8",
            )
            loaded = ms.load_trained_weights(wp)
            self.assertIsNotNone(loaded)
            sc, _ = ms.compute_stage1_novelty_score(feats, "techno_long", weights_override=loaded)
            self.assertEqual(len(sc), len(table["t_sec"]))

        # Verify train_pipeline logistic regression + genre mapping
        tp_path = Path(__file__).resolve().parent / "train_pipeline.py"
        tp_spec = importlib.util.spec_from_file_location("mix_splitter_tp_mod", tp_path)
        assert tp_spec and tp_spec.loader
        tp = importlib.util.module_from_spec(tp_spec)
        sys.modules["mix_splitter_tp_mod"] = tp
        tp_spec.loader.exec_module(tp)

        self.assertEqual(tp.genre_to_profile("Drum & Bass"), "bass_breaks")
        self.assertEqual(tp.genre_to_profile("Melodic House/Techno"), "techno_long")
        self.assertEqual(tp.genre_to_profile("Progressive House"), "four_on_floor")

        d = len(ms.ML_FEATURE_NAMES)
        x_syn = [[1.5 if j == 0 else 0.0 for j in range(d)]] * 20 + [[0.0] * d] * 20
        y_syn = [1] * 20 + [0] * 20
        w_fit, _ = tp.fit_logistic_regression(x_syn, y_syn, l2=1.0, lr=0.15, epochs=40)
        self.assertGreater(w_fit[0], 0.0)

    def test_sanitize_filename_blocks_traversal(self) -> None:
        safe = ms.sanitize_filename("../evil/track:name?.mp3")
        self.assertNotIn("..", safe)
        self.assertNotIn("/", safe)
        self.assertNotIn(":", safe)

    def test_parse_tracklist_skips_mashup_overlays(self) -> None:
        tl = "\n".join(
            [
                "01. Curbi - Caliente",
                "02. W/O You - Track",
                "03. Artist w/ Guest - Collab",
                "24. Vluarr - ID",
                "w/. Rihanna ft. Calvin Harris - We Found Love (Acappella)",
                "w/ Mike Williams & Firebeatz - Womp",
                "12:34 w/. Lady GaGa - Just Dance",
                "W/. Black Eyed Peas - Rock That Body (Acappella)",
            ]
        )
        parsed = ms.parse_tracklist_text(tl)
        self.assertEqual(len(parsed), 4)
        self.assertEqual([e.artist for e in parsed], ["Curbi", "W/O You", "Artist w/ Guest", "Vluarr"])

    def test_cut_tracks_m4a_stream_copy_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "mix.m4a"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                    "-c:a", "aac", "-b:a", "128k",
                    str(src),
                ],
                check=True,
                timeout=30,
            )
            segs = [
                ms.SplitSegment(1, "Carista", "Track One", 0.0, 3.0, 1.0, "test"),
                ms.SplitSegment(2, "Solomun", "Track Two", 3.0, 6.0, 1.0, "test"),
            ]
            out_dir = Path(tmp) / "cuts"
            updated = ms.cut_tracks(src, segs, out_dir, mix_title="The Lot Radio", stream_copy=True)
            self.assertEqual(len(updated), 2)
            self.assertTrue(all(s.output_file.endswith(".m4a") for s in updated))
            first = out_dir / updated[0].output_file
            self.assertTrue(first.is_file())
            probe = json.loads(
                subprocess.check_output(
                    [
                        "ffprobe", "-v", "error",
                        "-show_entries", "format_tags=title,artist,album:stream=codec_name",
                        "-of", "json", str(first),
                    ],
                    text=True,
                    timeout=15,
                )
            )
            self.assertEqual(probe["streams"][0]["codec_name"], "aac")
            tags = {k.lower(): v for k, v in (probe.get("format", {}).get("tags") or {}).items()}
            self.assertEqual(tags.get("artist"), "Carista")
            self.assertEqual(tags.get("title"), "Track One")
            self.assertEqual(tags.get("album"), "The Lot Radio")

    def test_force_mp3_and_send_to_plex_helpers(self) -> None:
        import os
        import types
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            media_dir = root / "sets"
            album_dir = media_dir / "Carista" / "2026-12-20 - The Lot Radio"
            album_dir.mkdir(parents=True)
            full_m4a = album_dir / "The Lot Radio.m4a"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                    "-c:a", "aac", "-b:a", "128k",
                    str(full_m4a),
                ],
                check=True,
                timeout=30,
            )

            # 1. force_mp3 transcodes M4A -> MP3 even when stream_copy=True
            segs = [
                ms.SplitSegment(1, "Carista", "Track One", 0.0, 3.0, 1.0, "test"),
                ms.SplitSegment(2, "Solomun", "Track Two", 3.0, 6.0, 1.0, "test"),
            ]
            mp3_dir = root / "mp3_out"
            updated = ms.cut_tracks(
                full_m4a,
                segs,
                mp3_dir,
                mix_title="The Lot Radio",
                stream_copy=True,
                force_mp3=True,
                album_artist="Carista",
            )
            self.assertTrue(all(s.output_file.endswith(".mp3") for s in updated))
            self.assertEqual(len(list(mp3_dir.glob("*.mp3"))), 2)

            # 2. Load server.py (stubbing fastapi/pydantic if absent in bare test env)
            injected: list[str] = []
            if "fastapi" not in sys.modules:
                try:
                    import fastapi  # noqa: F401
                except ImportError:
                    fa = types.ModuleType("fastapi")
                    fr = types.ModuleType("fastapi.responses")
                    pd = types.ModuleType("pydantic")

                    class _App:
                        def __init__(self, **_kw):
                            pass

                        def get(self, *_a, **_kw):
                            return lambda fn: fn

                        def post(self, *_a, **_kw):
                            return lambda fn: fn

                    class _HTTPException(Exception):
                        def __init__(self, status_code=500, detail=""):
                            super().__init__(detail)
                            self.status_code = status_code
                            self.detail = detail

                    fa.FastAPI = _App
                    fa.File = lambda default=None: default
                    fa.Form = lambda default=None: default
                    fa.Header = lambda default=None, **_kw: default
                    fa.HTTPException = _HTTPException
                    fa.Query = lambda default=None, **_kw: default
                    fa.UploadFile = object
                    fr.FileResponse = object
                    fr.HTMLResponse = lambda x: x
                    fr.JSONResponse = lambda x: x
                    fr.Response = object
                    fr.StreamingResponse = object
                    pd.BaseModel = object
                    pd.Field = lambda default=None, **_kw: default
                    for mod_name, mod_obj in (
                        ("fastapi", fa),
                        ("fastapi.responses", fr),
                        ("pydantic", pd),
                    ):
                        sys.modules[mod_name] = mod_obj
                        injected.append(mod_name)

            srv_dir = str(Path(__file__).resolve().parent)
            if srv_dir not in sys.path:
                sys.path.insert(0, srv_dir)
            old_splitter_mod = sys.modules.get("splitter")
            sys.modules["splitter"] = ms
            try:
                with patch.dict(
                    os.environ,
                    {
                        "MIX_SPLITTER_DATA_DIR": str(data_dir),
                        "MIX_SPLITTER_MEDIA_DIR": str(media_dir),
                        "PLEX_URL": "http://127.0.0.1:32400",
                        "PLEX_TOKEN": "tok",
                        "PLEX_SETS_SECTION_ID": "9",
                        "PLEX_SETS_MOUNT_PATH": "/music/sets",
                        "RCLONE_RC_URL": "",
                    },
                ):
                    srv_path = Path(__file__).resolve().parent / "server.py"
                    spec = importlib.util.spec_from_file_location("mix_splitter_srv_mod", srv_path)
                    assert spec and spec.loader
                    srv = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(srv)
            finally:
                if old_splitter_mod is None:
                    sys.modules.pop("splitter", None)
                else:
                    sys.modules["splitter"] = old_splitter_mod
                for mod_name in injected:
                    sys.modules.pop(mod_name, None)

            job_id = "0123456789abcdef"
            job_dir = srv.JOBS_DIR / job_id
            job_dir.mkdir(parents=True)
            result_payload = {
                "job_id": job_id,
                "input_name": full_m4a.name,
                "media_rel": "Carista/2026-12-20 - The Lot Radio/The Lot Radio.m4a",
                "duration_sec": 6.0,
                "has_zip": False,
                "tracks": [
                    {"index": 1, "artist": "Carista", "title": "Track One", "start_sec": 0.0, "end_sec": 3.0, "confidence": 1.0, "source": "manual"},
                    {"index": 2, "artist": "Solomun", "title": "Track Two", "start_sec": 3.0, "end_sec": 6.0, "confidence": 1.0, "source": "manual"},
                ],
            }
            (job_dir / "result.json").write_text(json.dumps(result_payload), encoding="utf-8")

            # Split endpoint helper creates 2 MP3s + tracks.zip, then reuses cache
            cut1 = srv._cut_job_to_mp3(job_id)
            self.assertEqual((cut1["track_count"], cut1["has_zip"], cut1["reused"]), (2, True, False))
            cut2 = srv._cut_job_to_mp3(job_id)
            self.assertTrue(cut2["reused"])

            # Find folder works both via media_rel and by uploaded filename matching
            self.assertEqual(srv._find_plex_set_folder(result_payload), album_dir.resolve())
            self.assertEqual(
                srv._find_plex_set_folder({"input_name": "The Lot Radio.m4a"}),
                album_dir.resolve(),
            )

            seen_urls: list[str] = []

            class _FakeHttpResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            def _fake_urlopen(req, timeout=15.0):
                seen_urls.append(req.full_url)
                return _FakeHttpResp()

            with patch.object(srv.urllib.request, "urlopen", side_effect=_fake_urlopen):
                pub = srv._publish_cut_mp3_to_plex(job_id)

            self.assertTrue(pub["ok"])
            self.assertEqual(pub["copied_count"], 2)
            self.assertTrue(pub["plex_refreshed"])
            self.assertTrue(full_m4a.is_file())  # original full set preserved
            self.assertEqual(len(list(album_dir.glob("*.mp3"))), 2)
            self.assertTrue((album_dir / "tracklist.txt").is_file())
            self.assertTrue((album_dir / "mix.cue").is_file())
            self.assertTrue((album_dir / "The Lot Radio.lrc").is_file())
            self.assertEqual(len(seen_urls), 1)
            self.assertIn("/library/sections/9/refresh", seen_urls[0])
            self.assertIn("Carista%2F2026-12-20", seen_urls[0])


if __name__ == "__main__":
    unittest.main()
