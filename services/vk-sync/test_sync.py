"""Unit tests for standalone services/vk-sync/sync.py helpers (real post fixtures, no network)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _load_sync_module():
    if "httpx" not in sys.modules:
        httpx_mod = types.ModuleType("httpx")
        httpx_mod.Client = object
        sys.modules["httpx"] = httpx_mod
    if "mutagen" not in sys.modules:
        mutagen_mod = types.ModuleType("mutagen")
        id3_mod = types.ModuleType("mutagen.id3")

        class _Frame:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs

        class _ID3:
            def __init__(self, *_args, **_kwargs):
                self.frames = []

            def delall(self, *_args):
                pass

            def add(self, frame):
                self.frames.append(frame)

            def save(self, *_args, **_kwargs):
                pass

        id3_mod.ID3 = _ID3
        id3_mod.ID3NoHeaderError = Exception
        for name in ("APIC", "TALB", "TCON", "TDOR", "TDRC", "TIT2", "TPE1", "TPE2", "TPUB", "TRCK"):
            setattr(id3_mod, name, _Frame)
        sys.modules["mutagen"] = mutagen_mod
        sys.modules["mutagen.id3"] = id3_mod

    sync_path = Path(__file__).resolve().parent / "sync.py"
    spec = importlib.util.spec_from_file_location("vk_sync_mod", sync_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["vk_sync_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


sync_mod = _load_sync_module()


class VkSyncTests(unittest.TestCase):
    def test_parses_real_speeeedy_release_ep_and_retro_posts(self) -> None:
        # 1. Single with typo closing bracket & slashes
        ep_text = (
            "#speeeedyRelease\n\n"
            "World Exclusive: [club224912673|STMPD RCRDS  Community EP, vol. 1 ]\n\n"
            "Style: Electro House / Future Rave /  Bass House\n"
            "Label: STMPD RCRDS\n"
            "Release Date: 2026-12-25"
        )
        ep_meta = sync_mod.parse_post_metadata(ep_text, 1798200000)
        self.assertEqual(ep_meta.release_title, "STMPD RCRDS Community EP, vol. 1")
        self.assertEqual(ep_meta.genres, ["Electro House", "Future Rave", "Bass House"])
        self.assertEqual(ep_meta.label, "STMPD RCRDS")
        self.assertEqual(ep_meta.release_date, "2026-12-25")
        self.assertEqual(ep_meta.year, 2026)

        # 2. Retro post (real release year 2013 must beat post timestamp 2026)
        retro_text = (
            'Ровно тринадцать лет назад вышла оригинальная версия "Rip It Up"!\n\n'
            "[club224912673|R3hab & Lucky Date – Rip It Up]\n\n"
            "Release Date: 2013-12-23\n"
            "Label: Protocol Recordings\n"
            "Style: Progressive House"
        )
        retro_meta = sync_mod.parse_post_metadata(retro_text, 1798200000)
        self.assertEqual(retro_meta.release_artist, "R3hab & Lucky Date")
        self.assertEqual(retro_meta.release_title, "Rip It Up")
        self.assertEqual(retro_meta.release_date, "2013-12-23")
        self.assertEqual(retro_meta.year, 2013)
        self.assertEqual(retro_meta.label, "Protocol Recordings")
        self.assertEqual(retro_meta.genres, ["Progressive House"])

        # 3. Full album post with camelCase hashtags + full-album link
        alb_text = (
            "#Razihel@speeeedybass - THE 2012-2016 ERA\n"
            "Style: #Trap@speeeedybass #DrumandBass@speeeedybass #ElectroHouse@speeeedybass\n"
            "Весь альбом: https://vk.ru/wall-224082904_2649"
        )
        alb_meta = sync_mod.parse_post_metadata(alb_text, 1798200000)
        self.assertEqual(alb_meta.genres, ["Trap", "Drum & Bass", "Electro House"])
        self.assertTrue(alb_meta.has_full_album_link)

        # 4. Bracket typo repair on Remix])
        remix_text = (
            "#speeeedyRelease\n\n"
            "World Exclusive: [club224912673|Zedd & Foxes — Clarity (BUNT. Remix])\n\n"
            "Style: Deep House / Drum & Bass"
        )
        remix_meta = sync_mod.parse_post_metadata(remix_text, 1798200000)
        self.assertEqual(remix_meta.release_title, "Clarity (BUNT. Remix)")

    def test_rubric_and_numeric_hashtags_ignored(self) -> None:
        text = "#speeeedyRelease #speeeedyBass #01 #02 #15 #new #релиз"
        self.assertEqual(sync_mod.extract_genres_from_post(text), [])

    def test_exclusion_filters_extended_and_dj_sets(self) -> None:
        cfg = sync_mod.SyncConfig(
            vk_service_token="tok",
            vk_api_version="5.199",
            public_targets=["-1"],
            vk_proxy_url="",
            music_path=Path("/tmp/m"),
            vk_subdir="vk",
            plex_url="",
            plex_token="",
            plex_vk_section_id="",
            plex_vk_mount_path="/music/vk",
            rclone_rc_url="",
            data_dir=Path("/tmp/d"),
            interval_seconds=1800,
            max_tracks_per_run=20,
            min_duration_sec=60,
            max_duration_sec=1500,
            posts_per_public=20,
            skip_extended=True,
            skip_posts_with_video=False,
        )
        self.assertEqual(
            sync_mod.is_excluded_audio(
                artist="Lostly",
                title="Recall (Extended Mix)",
                duration=459,
                cfg=cfg,
                is_tracklist_post=False,
            ),
            "extended",
        )
        self.assertEqual(
            sync_mod.is_excluded_audio(
                artist="Quintino",
                title="Do You Want It Right Now (Drove Extended Remix)",
                duration=216,
                cfg=cfg,
                is_tracklist_post=False,
            ),
            "extended",
        )
        self.assertEqual(
            sync_mod.is_excluded_audio(
                artist="Charlotte de Witte",
                title="Live @ Flanders Expo Ghent, Belgium 2026",
                duration=7315,
                cfg=cfg,
                is_tracklist_post=True,
            ),
            "too_long_or_set",
        )
        self.assertIsNone(
            sync_mod.is_excluded_audio(
                artist="Underbelly",
                title="wounds",
                duration=200,
                cfg=cfg,
                is_tracklist_post=False,
            )
        )
        from datetime import datetime, timezone

        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        self.assertTrue(sync_mod.is_release_too_old("2013-12-23", 365, now_date=now))
        self.assertTrue(sync_mod.is_release_too_old("2025-12-19", 365, now_date=now))
        self.assertFalse(sync_mod.is_release_too_old("2026-12-25", 365, now_date=now))
        self.assertFalse(sync_mod.is_release_too_old("2026-03-20", 365, now_date=now))
        self.assertFalse(sync_mod.is_release_too_old("2013-12-23", 0, now_date=now))

    def test_album_name_dedup_url_safety_and_path_traversal(self) -> None:
        self.assertEqual(
            sync_mod.extract_album_name(
                "",
                artist_group_size=9,
                track_title="7PM In Hard City",
                year=2026,
                release_title="Hard City Stories EP",
            ),
            "Hard City Stories EP",
        )
        self.assertEqual(
            sync_mod.extract_album_name(
                "",
                artist_group_size=1,
                track_title="wounds",
                year=2026,
                release_title="wounds",
            ),
            "wounds - Single",
        )
        self.assertEqual(sync_mod.extract_primary_artist("Dennett & Phrva"), "Dennett")
        self.assertEqual(
            sync_mod.normalize_dedup_key("Bishu & rouri404", "DISTRACTED!"),
            "bishurouri404::distracted",
        )
        self.assertTrue(sync_mod.is_safe_media_url("https://cs9-12v4.vkuseraudio.net/a.mp3"))
        self.assertFalse(sync_mod.is_safe_media_url("http://127.0.0.1/secret.mp3"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vk"
            dest = sync_mod.build_track_dest_path(
                vk_root=root,
                primary_artist="../escape",
                album="Hard City/EP",
                artist="Lit Lords",
                title="7PM",
                track_no=1,
            )
            self.assertTrue(dest.resolve().is_relative_to(root.resolve()))
            self.assertEqual(dest.name, "01 - Lit Lords - 7PM.mp3")

    def test_pick_best_photo_and_store_dedup(self) -> None:
        attachments = [
            {
                "type": "photo",
                "photo": {
                    "sizes": [
                        {"width": 100, "height": 100, "url": "https://cdn.example/small.jpg"},
                        {"width": 1080, "height": 1080, "url": "https://cdn.example/big.jpg"},
                    ]
                },
            }
        ]
        self.assertEqual(sync_mod.pick_best_photo_url(attachments), "https://cdn.example/big.jpg")

        with tempfile.TemporaryDirectory() as tmp:
            store = sync_mod.SyncStore(Path(tmp) / "vk_sync.db")
            try:
                self.assertFalse(store.is_synced("-1_10", "dj::track"))
                store.mark_synced("-1_10", "dj::track", "/music/vk/DJ/Track - Single/DJ - Track.mp3")
                self.assertTrue(store.is_synced("-1_10", "other::key"))
                self.assertTrue(store.is_synced("-2_99", "dj::track"))
            finally:
                store.close()

    def test_playlist_url_and_wall_ref_parsing(self) -> None:
        r1 = sync_mod.parse_vk_playlist_url(
            "https://m.vk.com/audio?act=audio_playlist-224082904_135&api_view=5fef7550"
        )
        self.assertEqual(r1, sync_mod.PlaylistRef("-224082904", "135", ""))

        r2 = sync_mod.parse_vk_playlist_url(
            "https://m.vk.com/audio?act=audio_playlist-2000270409_30270409&access_hash=d776425d8d0bd17a2f&api_view=13e"
        )
        self.assertEqual(
            r2, sync_mod.PlaylistRef("-2000270409", "30270409", "d776425d8d0bd17a2f")
        )

        r3 = sync_mod.parse_vk_playlist_url(
            "https://vk.com/music/playlist/-224911943_73_abc123"
        )
        self.assertEqual(r3, sync_mod.PlaylistRef("-224911943", "73", "abc123"))
        self.assertIsNone(sync_mod.parse_vk_playlist_url("https://evil.example/music/playlist/-1_2"))
        self.assertEqual(
            sync_mod.parse_vk_wall_post_ref("https://vk.ru/wall-224082904_2649"),
            "-224082904_2649",
        )

    def test_camoucat_vk_validation_and_audio_url_decoder(self) -> None:
        from services.camoucat import service as camoucat_service

        self.assertEqual(
            camoucat_service.validate_vk_playlist_params("-224082904", "135", "d776_ab-1"),
            ("-224082904", "135", "d776_ab-1"),
        )
        for bad in (("abc", "1", ""), ("-1", "../2", ""), ("-1", "2", "bad!hash")):
            with self.assertRaises(ValueError):
                camoucat_service.validate_vk_playlist_params(*bad)

        def _enc_o(text: str) -> str:
            alpha = camoucat_service._VK_STR
            raw = text.encode("latin-1")
            out = []
            for i in range(0, len(raw), 3):
                chunk = raw[i : i + 3]
                val = 0
                for b in chunk:
                    val = (val << 8) | b
                val <<= 8 * (3 - len(chunk))
                for shift in (18, 12, 6, 0):
                    out.append(alpha[(val >> shift) & 63])
            pad = 3 - len(raw) % 3
            if pad != 3:
                out = out[:-pad]
            return "".join(out)

        target = "https://cs9-12v4.vkuseraudio.net/p1/index.m3u8"
        # Encode using v (reverse) + r (shift=7) in forward order; decoder applies reversed ops.
        encoded = _enc_o(camoucat_service._vk_r(target[::-1], 7))
        ops = _enc_o(f"v{chr(9)}r{chr(11)}-7")
        masked = f"https://vk.com/mp3/audio_api_unavailable.mp3?extra={encoded}#{ops}"
        self.assertEqual(camoucat_service.decode_vk_audio_url(masked, user_id=12345), target)
        # Non-masked URL passes through unchanged
        direct = "https://cs9-12v4.vkuseraudio.net/track.mp3"
        self.assertEqual(camoucat_service.decode_vk_audio_url(direct, user_id=12345), direct)

    def test_sync_post_expands_playlist_and_falls_back_on_401(self) -> None:
        from unittest.mock import patch

        class _FakeResp:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

            def raise_for_status(self):
                pass

        class _FakeClient:
            def __init__(self, post_resp: _FakeResp):
                self._post_resp = post_resp
                self.calls = []

            def post(self, url, json=None, headers=None, timeout=None):
                self.calls.append((url, json, headers))
                return self._post_resp

            def get(self, url, params=None):
                return _FakeResp(
                    200,
                    {
                        "response": {
                            "items": [
                                {
                                    "attachments": [
                                        {
                                            "type": "link",
                                            "link": {
                                                "url": "https://m.vk.com/audio?act=audio_playlist-224082904_135"
                                            },
                                        }
                                    ]
                                }
                            ]
                        }
                    },
                )

        post = {
            "date": 1798200000,
            "text": (
                "#speeeedyAlbum\n\n"
                "[club224082904|Various — Winter Bass Vol. 1]\n\n"
                "Style: Dubstep / Trap\n"
                "Label: Kannibalen Records\n"
                "Release Date: 2026-12-20\n"
                "Весь альбом: https://vk.ru/wall-224082904_2649"
            ),
            "attachments": [
                {
                    "type": "audio",
                    "audio": {
                        "owner_id": -1,
                        "id": 1,
                        "artist": "Artist 1",
                        "title": "Track 1",
                        "duration": 200,
                        "url": "https://cdn.example/1.mp3",
                    },
                }
            ],
        }
        pl_tracks = [
            {
                "owner_id": "-1",
                "id": str(i),
                "artist": f"Artist {i}",
                "title": f"Track {i}",
                "duration": 200,
                "url": f"https://cdn.example/{i}.m3u8",
                "is_hls": True,
            }
            for i in range(1, 13)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vk"
            root.mkdir()
            store = sync_mod.SyncStore(Path(tmp) / "vk_sync.db")
            cfg = sync_mod.SyncConfig(
                vk_service_token="tok",
                vk_api_version="5.199",
                public_targets=["-31352730"],
                vk_proxy_url="",
                music_path=Path(tmp),
                vk_subdir="vk",
                plex_url="",
                plex_token="",
                plex_vk_section_id="",
                plex_vk_mount_path="/music/vk",
                rclone_rc_url="",
                data_dir=Path(tmp),
                interval_seconds=1800,
                max_tracks_per_run=20,
                min_duration_sec=60,
                max_duration_sec=1500,
                posts_per_public=20,
                skip_extended=True,
                skip_posts_with_video=False,
                camoucat_base_url="http://127.0.0.1:8191",
                camoucat_auth_token="sec",
            )
            try:
                fake_ok = _FakeClient(
                    _FakeResp(200, {"ok": True, "title": "Winter Bass Vol. 1", "tracks": pl_tracks})
                )

                def _fake_hls(url, tmp_path, _ffmpeg):
                    tmp_path.write_bytes(b"0" * 12000)
                    return 12000

                with patch.object(sync_mod, "_download_hls_to_temp", side_effect=_fake_hls), patch.object(
                    sync_mod, "write_id3_tags"
                ):
                    count, dirs = sync_mod._sync_post(
                        client=fake_ok,
                        cfg=cfg,
                        store=store,
                        vk_root=root,
                        post=post,
                        remaining_budget=20,
                    )
                self.assertEqual(count, 12)
                self.assertEqual(len(dirs), 1)
                self.assertEqual(fake_ok.calls[0][2]["X-Camoucat-Token"], "sec")
                album_dir = next(iter(dirs))
                self.assertEqual(album_dir.name, "Winter Bass Vol. 1")
                self.assertEqual(album_dir.parent.name, "Various Artists")

                # On 401 (expired/missing QR session), falls back cleanly to attached MP3s.
                store2 = sync_mod.SyncStore(Path(tmp) / "vk_sync2.db")
                try:
                    fake_401 = _FakeClient(_FakeResp(401, {"error": "vk_not_authenticated"}))
                    with patch.object(
                        sync_mod,
                        "_download_mp3_to_temp",
                        side_effect=lambda _c, _u, p: (p.write_bytes(b"1" * 12000), 12000)[1],
                    ), patch.object(sync_mod, "write_id3_tags"):
                        fb_count, _ = sync_mod._sync_post(
                            client=fake_401,
                            cfg=cfg,
                            store=store2,
                            vk_root=root,
                            post=post,
                            remaining_budget=20,
                        )
                    self.assertEqual(fb_count, 1)
                finally:
                    store2.close()
            finally:
                store.close()


    def test_parses_fem_edm_people_bassland_and_crash_posts(self) -> None:
        # 1. FEM: Release: DD Month YYYY, [club|...] label, plain EP title, #fem_* ignored
        fem_text = (
            "#fem_release #fem_exclusive\n\n"
            "STMPD RCRDS pres. STMPD Community EP, vol. 1 (incl. Extended Mixes)\n\n"
            "Style: Future Rave / Bass Tech / Bass House\n"
            "Label: [club136612006|Future House Music]\n"
            "Release: 25 December 2026 (Rescheduled)"
        )
        fem_meta = sync_mod.parse_post_metadata(fem_text, 1798200000)
        self.assertEqual(fem_meta.release_title, "STMPD RCRDS pres. STMPD Community EP, vol. 1")
        self.assertEqual(fem_meta.genres, ["Future Rave", "Bass Tech", "Bass House"])
        self.assertEqual(fem_meta.label, "Future House Music")
        self.assertEqual(fem_meta.release_date, "2026-12-25")

        fem_no_style = "#fem_release #fem_free\n\nMR.BLACK 2026 Remixes"
        fem_ns_meta = sync_mod.parse_post_metadata(fem_no_style, 1798200000)
        self.assertEqual(fem_ns_meta.genres, [])
        self.assertEqual(fem_ns_meta.release_title, "MR.BLACK 2026 Remixes")

        # 2. EDM People: DD.MM.YYYY date + plain EP header
        edm_text = (
            "Parallel Voices - Everglow EP\n\n"
            "Release Date: 11.12.2026\n"
            "Style: Progressive House\n"
            "Label: Anjunadeep\n\n"
            "#Release@edm_people"
        )
        edm_meta = sync_mod.parse_post_metadata(edm_text, 1798200000)
        self.assertEqual(edm_meta.release_artist, "Parallel Voices")
        self.assertEqual(edm_meta.release_title, "Everglow EP")
        self.assertEqual(edm_meta.release_date, "2026-12-11")
        self.assertEqual(edm_meta.label, "Anjunadeep")
        self.assertEqual(edm_meta.genres, ["Progressive House"])

        # 3. BASSLAND: inline wall link, throwback [2016], dual date "30.10 / 20.11.2026"
        bl_inline = (
            "#ILLENIUM@thebassland - [https://vk.ru/wall-28842848_20636|ODYSSEY (Remixes)] [9/46]\n"
            "Release Date: 18.12.2026\n"
            "Genre: #Dubstep@thebassland #MelodicDubstep@thebassland"
        )
        bl_meta = sync_mod.parse_post_metadata(bl_inline, 1798200000)
        self.assertEqual(bl_meta.release_artist, "ILLENIUM")
        self.assertEqual(bl_meta.release_title, "ODYSSEY (Remixes)")
        self.assertTrue(bl_meta.has_full_album_link)
        self.assertEqual(bl_meta.genres, ["Dubstep", "Melodic Dubstep"])

        bl_old = "#TheFrim@thebassland - Party Like A Yoy Star [2016]\nGenre: #Dubstep@thebassland"
        bl_old_meta = sync_mod.parse_post_metadata(bl_old, 1798200000)
        self.assertEqual(bl_old_meta.release_date, "2016")

        bl_dual = "#yyousaf@thebassland (aka 1/2 #Krewella@thebassland) - BODIES IN THE CLUB / LAST NAME\nRelease Date: 30.10 / 20.11.2026\nGenre: #DrumandBass@thebassland"
        bl_dual_meta = sync_mod.parse_post_metadata(bl_dual, 1798200000)
        self.assertEqual(bl_dual_meta.release_date, "2026-11-20")
        self.assertEqual(bl_dual_meta.release_artist, "yyousaf")

        # 4. CRASH: Russian prose not treated as album, #crash_* stripped/cleaned, UK + Garage merged
        crash_text = (
            "Ирландский продюсер Faster Horses дебютировал со своим EP на лейбле ec2a\n\n"
            "#crash_release #crash_uk #crash_garage #crash_house"
        )
        crash_meta = sync_mod.parse_post_metadata(crash_text, 1798200000)
        self.assertEqual(crash_meta.release_title, "")
        self.assertEqual(crash_meta.genres, ["UK Garage", "House"])

        # 5. CRASH mix post skipped immediately
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vk"
            root.mkdir()
            store = sync_mod.SyncStore(Path(tmp) / "vk_sync.db")
            cfg = sync_mod.SyncConfig(
                vk_service_token="tok",
                vk_api_version="5.199",
                public_targets=["-29013286"],
                vk_proxy_url="",
                music_path=Path(tmp),
                vk_subdir="vk",
                plex_url="",
                plex_token="",
                plex_vk_section_id="",
                plex_vk_mount_path="/music/vk",
                rclone_rc_url="",
                data_dir=Path(tmp),
                interval_seconds=1800,
                max_tracks_per_run=20,
                min_duration_sec=60,
                max_duration_sec=1500,
                posts_per_public=20,
                skip_extended=True,
                skip_posts_with_video=True,
            )
            try:
                mix_post = {
                    "date": 1798200000,
                    "text": "Сет\n#crash_mix #chrash_live",
                    "attachments": [
                        {
                            "type": "audio",
                            "audio": {
                                "owner_id": -1,
                                "id": 9,
                                "artist": "DJ",
                                "title": "Short Clip",
                                "duration": 200,
                                "url": "https://cdn.example/9.mp3",
                            },
                        }
                    ],
                }
                added, dirs = sync_mod._sync_post(
                    client=object(),
                    cfg=cfg,
                    store=store,
                    vk_root=root,
                    post=mix_post,
                    remaining_budget=10,
                )
                self.assertEqual((added, dirs), (0, set()))
            finally:
                store.close()


    def test_itunes_zero_trust_strict_and_inbox_modes(self) -> None:
        from unittest.mock import patch

        class _FakeResp:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class _FakeClient:
            def __init__(self, responses: dict[str, _FakeResp]):
                self._responses = responses
                self.urls = []

            def get(self, url, timeout=10.0):
                self.urls.append(url)
                for needle, resp in self._responses.items():
                    if needle in url:
                        return resp
                return _FakeResp(200, {"results": []})

        # 1. HIT HOT DROP MIX promo cut is always excluded
        cfg_base = sync_mod.SyncConfig(
            vk_service_token="tok",
            vk_api_version="5.199",
            public_targets=["-26937382"],
            vk_proxy_url="",
            music_path=Path("/tmp/m"),
            vk_subdir="vk",
            plex_url="",
            plex_token="",
            plex_vk_section_id="",
            plex_vk_mount_path="/music/vk",
            rclone_rc_url="",
            data_dir=Path("/tmp/d"),
            interval_seconds=1800,
            max_tracks_per_run=20,
            min_duration_sec=60,
            max_duration_sec=1500,
            posts_per_public=20,
        )
        self.assertEqual(
            sync_mod.is_excluded_audio(
                artist="HIT HOT DROP MIX",
                title="Tech House Vol.31/26",
                duration=164,
                cfg=cfg_base,
                is_tracklist_post=False,
            ),
            "promo_mix",
        )

        # 2. Genre allowlist alias matching
        self.assertTrue(sync_mod.matches_allowed_genres("Jungle/Drum'n'bass", ("dnb",)))
        self.assertTrue(sync_mod.matches_allowed_genres("R&B/Soul", ("rnb",)))
        self.assertTrue(sync_mod.matches_allowed_genres("Pop", ("pop", "dnb")))
        self.assertFalse(sync_mod.matches_allowed_genres("Dubstep", ("dnb", "rnb", "pop")))
        self.assertTrue(sync_mod.matches_allowed_genres("Anything", ()))

        # 3. Duration and remix guards prevent false matches
        radio_item = {
            "artistName": "Matisse & Sadko & Aspyer",
            "trackName": "Closer",
            "trackTimeMillis": 142000,
        }
        sc_dur, _ = sync_mod._score_itunes_candidate(
            "Matisse & Sadko, Aspyer", "Closer (Extended Mix)", 213, radio_item, max_dur_diff_sec=5
        )
        self.assertLess(sc_dur, 0.0)

        # 4. US miss -> GB hit with artwork upgrade to 600x600bb + cache hit
        gb_payload = {
            "results": [
                {
                    "artistName": "Tastexperience",
                    "trackName": "Como El Sol",
                    "collectionName": "Como El Sol - Single",
                    "releaseDate": "2026-12-20T08:00:00Z",
                    "primaryGenreName": "Dance",
                    "trackTimeMillis": 182000,
                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                    "trackNumber": 1,
                    "trackCount": 1,
                }
            ]
        }
        client = _FakeClient({"country=GB": _FakeResp(200, gb_payload)})
        cache = {}
        hit = sync_mod.verify_track_itunes(
            client, artist="Tastexperience", title="Como el Sol", duration=182, cache=cache
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.country, "GB")
        self.assertEqual(hit.release_date, "2026-12-20")
        self.assertEqual(hit.genre, "Dance")
        self.assertTrue(hit.cover_url.endswith("/600x600bb.jpg"))
        self.assertEqual(len(client.urls), 2)
        hit2 = sync_mod.verify_track_itunes(
            client, artist="Tastexperience", title="Como el Sol", duration=182, cache=cache
        )
        self.assertEqual(hit2, hit)
        self.assertEqual(len(client.urls), 2)  # served from cache

        # 5. _sync_post strict mode drops promo mix, unverified, old, and disallowed genres;
        # writes ONLY verified iTunes metadata (ignoring wrong VK genre/label/cover).
        multi_payload = {
            "results": [
                {
                    "artistName": "Byron Bennett & Hybrid Minds",
                    "trackName": "Find Me (Hybrid Minds Remix)",
                    "collectionName": "Find Me - Single",
                    "releaseDate": "2026-12-18T08:00:00Z",
                    "primaryGenreName": "Jungle/Drum'n'bass",
                    "trackTimeMillis": 232000,
                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/f/100x100bb.jpg",
                    "trackNumber": 1,
                    "trackCount": 1,
                }
            ]
        }
        old_payload = {
            "results": [
                {
                    "artistName": "Prospa",
                    "trackName": "Dreams",
                    "collectionName": "Dreams - Single",
                    "releaseDate": "2024-01-01T08:00:00Z",
                    "primaryGenreName": "Dance",
                    "trackTimeMillis": 236000,
                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/p/100x100bb.jpg",
                }
            ]
        }
        dub_payload = {
            "results": [
                {
                    "artistName": "SLANDER",
                    "trackName": "Give You Love",
                    "collectionName": "Give You Love - Single",
                    "releaseDate": "2026-12-18T08:00:00Z",
                    "primaryGenreName": "Dubstep",
                    "trackTimeMillis": 175000,
                }
            ]
        }
        sync_client = _FakeClient(
            {
                "Find%20Me": _FakeResp(200, multi_payload),
                "Dreams": _FakeResp(200, old_payload),
                "Give%20You%20Love": _FakeResp(200, dub_payload),
            }
        )
        post = {
            "date": 1798200000,
            "text": (
                "Genre: Future Bass\n"
                "Label: Fake VK Label\n"
                "Release Date: 2026-12-27"
            ),
            "attachments": [
                {
                    "type": "photo",
                    "photo": {"sizes": [{"width": 1000, "height": 1000, "url": "https://cdn.example/vk_banner.jpg"}]},
                },
                {
                    "type": "audio",
                    "audio": {"owner_id": -1, "id": 1, "artist": "HIT HOT DROP MIX", "title": "Tech House Vol.31/26", "duration": 164, "url": "https://cdn.example/1.mp3"},
                },
                {
                    "type": "audio",
                    "audio": {"owner_id": -1, "id": 2, "artist": "Apashe", "title": "Track 1", "duration": 135, "url": "https://cdn.example/2.mp3"},
                },
                {
                    "type": "audio",
                    "audio": {"owner_id": -1, "id": 3, "artist": "Prospa", "title": "Dreams", "duration": 236, "url": "https://cdn.example/3.mp3"},
                },
                {
                    "type": "audio",
                    "audio": {"owner_id": -1, "id": 4, "artist": "SLANDER", "title": "Give You Love", "duration": 175, "url": "https://cdn.example/4.mp3"},
                },
                {
                    "type": "audio",
                    "audio": {"owner_id": -1, "id": 5, "artist": "Byron Bennett & Hybrid Minds", "title": "Find Me (Hybrid Minds Remix)", "duration": 232, "url": "https://cdn.example/5.mp3"},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "vk"
            root.mkdir()
            store = sync_mod.SyncStore(Path(tmp) / "vk_sync.db")
            cfg_strict = sync_mod.SyncConfig(
                vk_service_token="tok",
                vk_api_version="5.199",
                public_targets=["-26937382"],
                vk_proxy_url="",
                music_path=Path(tmp),
                vk_subdir="vk",
                plex_url="",
                plex_token="",
                plex_vk_section_id="",
                plex_vk_mount_path="/music/vk",
                rclone_rc_url="",
                data_dir=Path(tmp),
                interval_seconds=1800,
                max_tracks_per_run=20,
                min_duration_sec=60,
                max_duration_sec=1500,
                posts_per_public=20,
                max_release_age_days=180,
                verify_mode="strict",
                verify_allowed_genres=("dnb", "rnb", "pop"),
            )
            captured_tags = []
            downloaded_covers = []
            try:
                with patch.object(
                    sync_mod,
                    "_download_mp3_to_temp",
                    side_effect=lambda _c, _u, p: (p.write_bytes(b"2" * 12000), 12000)[1],
                ), patch.object(
                    sync_mod,
                    "_download_cover",
                    side_effect=lambda _c, u: (downloaded_covers.append(u), (b"img", "image/jpeg"))[1],
                ), patch.object(
                    sync_mod,
                    "write_id3_tags",
                    side_effect=lambda _p, **kw: captured_tags.append(kw),
                ):
                    added, dirs = sync_mod._sync_post(
                        client=sync_client,
                        cfg=cfg_strict,
                        store=store,
                        vk_root=root,
                        post=post,
                        remaining_budget=20,
                    )
                self.assertEqual(added, 1)
                self.assertEqual(len(dirs), 1)
                self.assertEqual(captured_tags[0]["genres"], ["Jungle/Drum'n'bass"])
                self.assertEqual(captured_tags[0]["label"], "")
                self.assertEqual(captured_tags[0]["release_date"], "2026-12-18")
                self.assertEqual(
                    downloaded_covers,
                    ["https://is1-ssl.mzstatic.com/image/thumb/f/600x600bb.jpg"],
                )
            finally:
                store.close()

            # 6. inbox mode quarantines unverified tracks without VK tags or cover
            store_in = sync_mod.SyncStore(Path(tmp) / "vk_sync_inbox.db")
            cfg_inbox = sync_mod.SyncConfig(
                vk_service_token="tok",
                vk_api_version="5.199",
                public_targets=["-26937382"],
                vk_proxy_url="",
                music_path=Path(tmp),
                vk_subdir="vk",
                plex_url="",
                plex_token="",
                plex_vk_section_id="",
                plex_vk_mount_path="/music/vk",
                rclone_rc_url="",
                data_dir=Path(tmp),
                interval_seconds=1800,
                max_tracks_per_run=20,
                min_duration_sec=60,
                max_duration_sec=1500,
                posts_per_public=20,
                verify_mode="inbox",
            )
            inbox_post = {
                "date": 1798200000,
                "text": "Genre: FakeGenre\nLabel: FakeLabel\nRelease Date: 2026-12-27",
                "attachments": [
                    {
                        "type": "photo",
                        "photo": {"sizes": [{"width": 1000, "height": 1000, "url": "https://cdn.example/vk_banner.jpg"}]},
                    },
                    {
                        "type": "audio",
                        "audio": {"owner_id": -1, "id": 99, "artist": "Mystery", "title": "Bootleg ID", "duration": 180, "url": "https://cdn.example/99.mp3"},
                    },
                ],
            }
            inbox_tags = []
            try:
                with patch.object(
                    sync_mod,
                    "_download_mp3_to_temp",
                    side_effect=lambda _c, _u, p: (p.write_bytes(b"3" * 12000), 12000)[1],
                ), patch.object(
                    sync_mod,
                    "write_id3_tags",
                    side_effect=lambda _p, **kw: inbox_tags.append(kw),
                ):
                    in_added, in_dirs = sync_mod._sync_post(
                        client=_FakeClient({}),
                        cfg=cfg_inbox,
                        store=store_in,
                        vk_root=root,
                        post=inbox_post,
                        remaining_budget=10,
                    )
                self.assertEqual(in_added, 1)
                self.assertEqual(in_dirs, set())  # NOT pushed to Plex
                self.assertEqual(inbox_tags[0]["genres"], [])
                self.assertEqual(inbox_tags[0]["label"], "")
                self.assertEqual(inbox_tags[0]["release_date"], "")
                self.assertIsNone(inbox_tags[0]["cover_bytes"])
                self.assertTrue((Path(tmp) / "_inbox" / "Mystery" / "Bootleg ID - Single" / "Mystery - Bootleg ID.mp3").exists())
            finally:
                store_in.close()

    def test_deezer_fallback_query_cleanup_and_rate_limit(self) -> None:
        class _FakeResp:
            def __init__(self, status_code: int, payload: dict, headers: dict | None = None):
                self.status_code = status_code
                self._payload = payload
                self.headers = headers or {}

            def json(self):
                return self._payload

        class _FakeClient:
            def __init__(self, handler):
                self._handler = handler
                self.urls = []

            def get(self, url, timeout=10.0):
                self.urls.append(url)
                return self._handler(url)

        # 1. Country tags and broad version suffixes stripped in fallback query
        qs = sync_mod._build_catalog_queries("Claudio Cornejo (AR)", "Novara (Dub Mix)")
        self.assertEqual(qs[0], "Claudio Cornejo Novara (Dub Mix)")
        self.assertEqual(qs[1], "Claudio Cornejo Novara")

        # 2. iTunes 429 triggers cooldown, falls back seamlessly to Deezer + album metadata
        sync_mod._ITUNES_COOLDOWN_UNTIL = 0.0
        sync_mod._DEEZER_COOLDOWN_UNTIL = 0.0

        def _handler(url: str):
            if "itunes.apple.com" in url:
                return _FakeResp(429, {}, headers={"Retry-After": "12"})
            if "api.deezer.com/search" in url:
                return _FakeResp(
                    200,
                    {
                        "data": [
                            {
                                "artist": {"name": "Claudio Cornejo"},
                                "title": "Novara",
                                "duration": 452,
                                "track_position": 2,
                                "album": {"id": 777, "title": "Novara EP", "cover_big": "https://e-cdns-images.dzcdn.net/images/cover/abc/500x500.jpg"},
                            }
                        ]
                    },
                )
            if "api.deezer.com/album/777" in url:
                return _FakeResp(
                    200,
                    {
                        "title": "Novara EP",
                        "record_type": "ep",
                        "release_date": "2026-12-10",
                        "label": "The Soundgarden",
                        "nb_tracks": 4,
                        "artist": {"name": "Claudio Cornejo"},
                        "genres": {"data": [{"name": "Progressive House"}]},
                        "cover_xl": "https://e-cdns-images.dzcdn.net/images/cover/abc/1000x1000.jpg",
                    },
                )
            return _FakeResp(200, {})

        cfg = sync_mod.SyncConfig(
            vk_service_token="tok",
            vk_api_version="5.199",
            public_targets=["-1"],
            vk_proxy_url="",
            music_path=Path("/tmp/m"),
            vk_subdir="vk",
            plex_url="",
            plex_token="",
            plex_vk_section_id="",
            plex_vk_mount_path="/music/vk",
            rclone_rc_url="",
            data_dir=Path("/tmp/d"),
            interval_seconds=1800,
            max_tracks_per_run=20,
            min_duration_sec=60,
            max_duration_sec=1500,
            posts_per_public=20,
            verify_enable_deezer=True,
            catalog_delay_sec=0.0,
        )
        cli = _FakeClient(_handler)
        cache = {}
        alb_cache = {}
        hit = sync_mod.verify_track_catalog(
            cli,
            artist="Claudio Cornejo (AR)",
            title="Novara",
            duration=452,
            cfg=cfg,
            cache=cache,
            album_cache=alb_cache,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.source, "deezer")
        self.assertEqual(hit.label, "The Soundgarden")
        self.assertEqual(hit.record_type, "ep")
        self.assertEqual(hit.genre, "Progressive House")
        self.assertEqual(hit.track_total, 4)
        self.assertGreater(sync_mod._ITUNES_COOLDOWN_UNTIL, 0.0)
        self.assertIn(777, alb_cache)
        # Reset module cooldowns so other tests stay isolated.
        sync_mod._ITUNES_COOLDOWN_UNTIL = 0.0
        sync_mod._DEEZER_COOLDOWN_UNTIL = 0.0

    def test_release_classification_and_plex_categorization(self) -> None:
        self.assertEqual(
            sync_mod.classify_release_type(album="Stay Close - Single", track_total=2, group_size=2),
            "single",
        )
        self.assertEqual(
            sync_mod.classify_release_type(album="Everglow EP", track_total=4, group_size=4),
            "ep",
        )
        self.assertEqual(
            sync_mod.classify_release_type(album="Odyssey", track_total=12, group_size=12),
            "lp",
        )
        self.assertEqual(
            sync_mod.classify_release_type(album="Random Title", track_total=None, group_size=1, record_type="ep"),
            "ep",
        )
        self.assertEqual(
            sync_mod.classify_release_type(album="Random Title", track_total=None, group_size=3),
            "ep",
        )

        class _FakeResp:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class _FakePlexClient:
            def __init__(self):
                self.puts = []
                self.posts = []

            def get(self, url, params=None, headers=None):
                if url.endswith("/identity"):
                    return _FakeResp(200, {"MediaContainer": {"machineIdentifier": "MID123"}})
                if url.endswith("/library/sections/7/all"):
                    return _FakeResp(
                        200,
                        {
                            "MediaContainer": {
                                "Metadata": [
                                    {
                                        "ratingKey": "101",
                                        "parentRatingKey": "201",
                                        "Media": [{"Part": [{"file": "/music/vk/Boris Brejcha/Stay Close - Single/01 - Boris Brejcha - Stay Close.mp3"}]}],
                                    },
                                    {
                                        "ratingKey": "102",
                                        "parentRatingKey": "201",
                                        "Media": [{"Part": [{"file": "/music/vk/Boris Brejcha/Stay Close - Single/02 - Boris Brejcha - Satellite.mp3"}]}],
                                    },
                                ]
                            }
                        },
                    )
                if url.endswith("/library/metadata/201"):
                    return _FakeResp(
                        200,
                        {
                            "MediaContainer": {
                                "Metadata": [{"Collection": [{"tag": "Favorites"}]}]
                            }
                        },
                    )
                if url.endswith("/playlists"):
                    return _FakeResp(200, {"MediaContainer": {"Metadata": []}})
                return _FakeResp(404, {})

            def put(self, url, params=None, headers=None):
                self.puts.append((url, params))
                return _FakeResp(200, {})

            def post(self, url, params=None, headers=None):
                self.posts.append((url, params))
                return _FakeResp(200, {"MediaContainer": {"Metadata": [{"ratingKey": "900"}]}})

        with tempfile.TemporaryDirectory() as tmp:
            vk_root = Path(tmp) / "vk"
            album_dir = vk_root / "Boris Brejcha" / "Stay Close - Single"
            album_dir.mkdir(parents=True)
            cfg = sync_mod.SyncConfig(
                vk_service_token="tok",
                vk_api_version="5.199",
                public_targets=["-1"],
                vk_proxy_url="",
                music_path=Path(tmp),
                vk_subdir="vk",
                plex_url="http://127.0.0.1:32400",
                plex_token="ptok",
                plex_vk_section_id="7",
                plex_vk_mount_path="/music/vk",
                rclone_rc_url="",
                data_dir=Path(tmp),
                interval_seconds=1800,
                max_tracks_per_run=20,
                min_duration_sec=60,
                max_duration_sec=1500,
                posts_per_public=20,
                plex_auto_categorize=True,
                plex_collection_single="Синглы",
                plex_playlist_single="Новые синглы",
                plex_tag_mood_from_genre=True,
            )
            fake_plex = _FakePlexClient()
            info = sync_mod.ReleaseInfo(
                album_dir=album_dir,
                album="Stay Close - Single",
                release_type="single",
                genres=["Techno"],
                label="Fckng Serious",
                track_filenames={"01 - Boris Brejcha - Stay Close.mp3", "02 - Boris Brejcha - Satellite.mp3"},
            )
            done = sync_mod._apply_plex_categorization(
                cfg,
                {album_dir: info},
                poll_delays=(0.0,),
                client=fake_plex,
            )
            self.assertEqual(done, 1)
            self.assertEqual(len(fake_plex.puts), 1)
            put_params = fake_plex.puts[0][1]
            self.assertEqual(put_params["collection[0].tag.tag"], "Favorites")
            self.assertEqual(put_params["collection[1].tag.tag"], "Синглы")
            self.assertEqual(put_params["collection.locked"], "1")
            self.assertEqual(put_params["style[0].tag.tag"], "Techno")
            self.assertEqual(put_params["label[0].tag.tag"], "Fckng Serious")
            self.assertEqual(put_params["mood[0].tag.tag"], "Techno")
            self.assertEqual(len(fake_plex.posts), 1)
            self.assertEqual(fake_plex.posts[0][1]["title"], "Новые синглы")
            self.assertIn("101,102", fake_plex.posts[0][1]["uri"])

    def test_skipped_tracks_and_camoucat_playlist_cache(self) -> None:
        class _CountingClient:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = 0

            def post(self, _url, json=None, headers=None, timeout=None):
                self.calls += 1
                status, payload = self.responses.pop(0)
                return types.SimpleNamespace(
                    status_code=status,
                    json=lambda p=payload: p,
                )

        with tempfile.TemporaryDirectory() as tmp:
            store = sync_mod.SyncStore(Path(tmp) / "vk_sync.db")
            try:
                now = 1_800_000_000.0
                # Old-track skip cache honors TTL and invalidates when max_age_days changes
                store.mark_skipped("1_10", "old:2025-01-01", 365, now_ts=now)
                self.assertTrue(store.is_skipped("1_10", 365, now_ts=now + 3600))
                self.assertFalse(store.is_skipped("1_10", 730, now_ts=now + 3600))
                self.assertFalse(store.is_skipped("1_10", 365, now_ts=now + sync_mod.SKIPPED_OLD_TTL_S + 1))

                # Syncing a previously skipped track removes its skip record
                store.mark_synced("1_10", "artist - track", "/vk/track.mp3")
                self.assertFalse(store.is_skipped("1_10", 365, now_ts=now + 3600))

                # Genre skip cache expires after SKIPPED_GENRE_TTL_S
                store.mark_skipped("1_11", "genre:Dubstep", 365, now_ts=now)
                self.assertTrue(store.is_skipped("1_11", 0, now_ts=now + 60))
                self.assertFalse(store.is_skipped("1_11", 0, now_ts=now + sync_mod.SKIPPED_GENRE_TTL_S + 1))

                cfg = sync_mod.SyncConfig(
                    vk_service_token="tok",
                    vk_api_version="5.199",
                    public_targets=["-1"],
                    vk_proxy_url="",
                    music_path=Path(tmp),
                    vk_subdir="vk",
                    plex_url="",
                    plex_token="",
                    plex_vk_section_id="",
                    plex_vk_mount_path="/music/vk",
                    rclone_rc_url="",
                    data_dir=Path(tmp),
                    interval_seconds=1800,
                    max_tracks_per_run=20,
                    min_duration_sec=60,
                    max_duration_sec=1500,
                    posts_per_public=20,
                    camoucat_base_url="http://127.0.0.1:8191",
                    max_release_age_days=365,
                )
                ref = sync_mod.PlaylistRef(owner_id=-224082904, playlist_id=126, access_hash="h")

                # Error response (502) is negative-cached for CAMOUCAT_ERROR_TTL_S
                err_client = _CountingClient([(502, {"error": "bad gateway"})])
                t, tracks = sync_mod._fetch_playlist_cached(err_client, cfg, store, ref, now_ts=now)
                self.assertEqual((t, tracks, err_client.calls), ("", [], 1))
                t, tracks = sync_mod._fetch_playlist_cached(err_client, cfg, store, ref, now_ts=now + 600)
                self.assertEqual((t, tracks, err_client.calls), ("", [], 1))

                # 401 auth errors must NOT be cached
                ref_auth = sync_mod.PlaylistRef(owner_id=-1, playlist_id=2, access_hash="")
                auth_client = _CountingClient(
                    [(401, {"error": "vk_not_authenticated"}), (401, {"error": "vk_not_authenticated"})]
                )
                sync_mod._fetch_playlist_cached(auth_client, cfg, store, ref_auth, now_ts=now)
                sync_mod._fetch_playlist_cached(auth_client, cfg, store, ref_auth, now_ts=now + 10)
                self.assertEqual(auth_client.calls, 2)

                # Resolved playlist where all tracks are already synced/skipped skips Camoucat for CAMOUCAT_DONE_TTL_S
                ref_done = sync_mod.PlaylistRef(owner_id=-1, playlist_id=99, access_hash="")
                pl_payload = {
                    "ok": True,
                    "title": "Done LP",
                    "tracks": [
                        {"owner_id": 1, "id": 10, "artist": "Artist", "title": "Track", "url": "https://cdn/1.mp3"},
                        {"owner_id": 1, "id": 11, "artist": "Artist", "title": "Old", "url": "https://cdn/2.mp3"},
                    ],
                }
                ok_client = _CountingClient([(200, pl_payload)])
                t, tracks = sync_mod._fetch_playlist_cached(ok_client, cfg, store, ref_done, now_ts=now)
                self.assertEqual((t, len(tracks), ok_client.calls), ("Done LP", 2, 1))
                # Within CAMOUCAT_DONE_TTL_S (e.g. 2 days later) Camoucat is NOT called again
                t, tracks = sync_mod._fetch_playlist_cached(ok_client, cfg, store, ref_done, now_ts=now + 48 * 3600)
                self.assertEqual((t, tracks, ok_client.calls), ("Done LP", [], 1))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
