"""Unit tests for standalone services/vk-sync/sync.py helpers (no network or mutagen required for pure tests)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


def _load_sync_module():
    # Provide lightweight stubs if the test runner environment lacks optional runtime packages.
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
        for name in ("APIC", "TALB", "TCON", "TDRC", "TIT2", "TPE1", "TPE2", "TRCK"):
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
    def test_genres_album_artist_and_dedup_key(self) -> None:
        text = "EP: Neon Pulse\n#trap #bass_music #new #релиз #Bass_Music #electronic@some_public"
        self.assertEqual(
            sync_mod.extract_genres_from_post(text),
            ["Trap", "Bass Music", "Electronic"],
        )
        self.assertEqual(
            sync_mod.extract_album_name(
                text, artist_group_size=4, track_title="Turn Up", year=2026
            ),
            "Neon Pulse",
        )
        self.assertEqual(
            sync_mod.extract_album_name(
                "no album line", artist_group_size=2, track_title="Turn Up", year=2026
            ),
            "Singles (2026)",
        )
        self.assertEqual(
            sync_mod.extract_album_name(
                "single post", artist_group_size=1, track_title="Miss U", year=2026
            ),
            "Miss U - Single",
        )
        self.assertEqual(sync_mod.extract_primary_artist("Dennett & Phrva"), "Dennett")
        self.assertEqual(
            sync_mod.normalize_dedup_key("Bishu & rouri404", "DISTRACTED!"),
            "bishurouri404::distracted",
        )

    def test_url_safety_and_path_traversal_guard(self) -> None:
        self.assertTrue(sync_mod.is_safe_media_url("https://cs9-12v4.vkuseraudio.net/a.mp3"))
        self.assertFalse(sync_mod.is_safe_media_url("http://127.0.0.1/secret.mp3"))
        self.assertFalse(sync_mod.is_safe_media_url("http://169.254.169.254/latest"))
        self.assertFalse(sync_mod.is_safe_media_url("file:///etc/passwd"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "VK"
            dest = sync_mod.build_track_dest_path(
                vk_root=root,
                primary_artist="../escape",
                album="Test/Album",
                artist="DJ",
                title="Track",
                track_no=1,
            )
            self.assertTrue(dest.resolve().is_relative_to(root.resolve()))
            self.assertEqual(dest.name, "01 - DJ - Track.mp3")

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
                store.mark_synced("-1_10", "dj::track", "/music/VK/DJ/Track - Single/DJ - Track.mp3")
                self.assertTrue(store.is_synced("-1_10", "other::key"))
                self.assertTrue(store.is_synced("-2_99", "dj::track"))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
