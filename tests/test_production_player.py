"""Synthetic production player closure tests; no network or real game data is used."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from updater import companions, production_player
from updater.pipeline import SOURCES
from updater.storage import LocalStore


class ProductionPlayerClosureTests(unittest.TestCase):
    @staticmethod
    def _write(root: Path, relative: str, value=b"fixture"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)

    def _story_root(self, root: Path, prefix: str):
        base = root / prefix
        self._write(base, "stories.json", json.dumps({
            "format": "ournotes.stories/1",
            "stories": [{"id": "1", "advId": 1, "manifest": "stories/1.json"}],
        }).encode())
        self._write(base, "models.json", json.dumps({
            "format": 2,
            "models": [{"id": "m", "manifest": "models/m.json"}],
        }).encode())
        self._write(base, "charts.json", b'{"format":2,"charts":[]}')
        descriptor = {
            "kind": "stage",
            "artifacts": [{"asset": "assets/artifact.png"}],
        }
        self._write(base, "assets/descriptor.json", json.dumps(descriptor).encode())
        self._write(base, "assets/artifact.png")
        self._write(base, "stories/1.json", json.dumps({
            "files": {"resources/stage/main.json": {"asset": "assets/descriptor.json"}},
            "languages": {},
            "models": {"m": "models/m.json"},
        }).encode())
        self._write(base, "models/m.json", b'{"files":{}}')
        self._write(base, "story/index.html")
        self._write(base, "live2d/index.html")
        for bundle in companions._PLAYER_BUNDLES:
            self._write(base, bundle)

    def test_collects_songs_and_both_story_regions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._story_root(root, "")
            self._story_root(root, "jp")
            for name in companions._SONG_FILES:
                self._write(root, name)

            names = production_player._story_companion_source(root)

            self.assertTrue(companions._SONG_FILES <= names)
            self.assertIn("assets/descriptor.json", names)
            self.assertIn("assets/artifact.png", names)
            self.assertIn("jp/assets/descriptor.json", names)
            self.assertIn("jp/assets/artifact.png", names)
            self.assertIn("stories.json", names)
            self.assertIn("jp/stories.json", names)
            self.assertIn("jp/story/index.html", names)
            self.assertIn("jp/ournotes-player.story.element.min.js", names)

    def test_manifest_refs_decodes_gzip_resource_descriptor_and_four_tuple_parts(self):
        import gzip
        from updater.publication import digest
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw_descriptor = json.dumps({"artifacts": [{"asset": "assets/art.png"}]}).encode()
            gz_descriptor = gzip.compress(raw_descriptor, mtime=0)
            descriptor_asset = f"assets/{digest(raw_descriptor)}.json.gz"
            self._write(root, descriptor_asset, gz_descriptor)

            part_raw = b"\"a\":1"
            gz_part = gzip.compress(part_raw, mtime=0)
            gz_part_asset = f"assets/{digest(part_raw)}.json.gz"
            self._write(root, gz_part_asset, gz_part)
            model = {
                "format": 3,
                "files": {
                    "m.prefab.json": {"size": len(b"{" + part_raw + b"}"),
                                      "parts": [["a", gz_part_asset, len(part_raw), len(gz_part)]]},
                },
            }
            self._write(root, "models/m.json", json.dumps(model).encode())
            assets = set()
            production_player._manifest_refs(root, "models/m.json", assets)
            self.assertIn(gz_part_asset, assets)

            story = {"files": {"resources/stage/main.json": {
                "asset": descriptor_asset, "size": len(raw_descriptor), "stored": len(gz_descriptor),
            }}}
            self._write(root, "stories/1.json", json.dumps(story).encode())
            assets = set()
            production_player._manifest_refs(root, "stories/1.json", assets)
            self.assertIn(descriptor_asset, assets)
            self.assertIn("assets/art.png", assets)

    def test_rejects_story_output_without_songs_page(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._story_root(root, "")
            with self.assertRaisesRegex(production_player.PlayerBuildError, "songs page"):
                production_player._story_companion_source(root)

    def test_copies_shared_songs_and_story_pages_into_two_regions(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "player"
            output = base / "output"
            commit = "a" * 40
            self._write(source, "examples/story-list/index.html", b"story")
            self._write(source, "examples/live2d/index.html", b"live2d")
            self._write(source, "examples/songs/index.html", b"songs")
            self._write(source, "examples/songs/songs.js", b"songs-js")
            for bundle in companions._PLAYER_BUNDLES:
                self._write(source, f"dist/{bundle}", bundle.encode())

            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
                production_player._copy_player_pages(output, source, commit)

            self.assertEqual(b"songs", (output / "songs/index.html").read_bytes())
            self.assertEqual(b"songs-js", (output / "songs/songs.js").read_bytes())
            self.assertFalse((output / "jp/songs").exists())
            for prefix in ("", "jp/"):
                self.assertEqual(b"story", (output / f"{prefix}story/index.html").read_bytes())
                self.assertEqual(b"live2d", (output / f"{prefix}live2d/index.html").read_bytes())
                for bundle in companions._PLAYER_BUNDLES:
                    self.assertEqual(bundle.encode(), (output / f"{prefix}{bundle}").read_bytes())

    def test_non_story_stage_keeps_songs_and_does_not_touch_story_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, output = base / "player", base / "output"
            commit = "b" * 40
            self._write(source, "examples/live2d/index.html", b"live2d")
            for name in companions._SONG_FILES:
                self._write(source, "examples/" + name, name.encode())
            for kind in ("ournotes-player", "ournotes-player.live2d"):
                self._write(source, f"dist/{kind}.element.min.js")
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
                production_player._copy_player_pages(output, source, commit, skip_stories=True)
            store = LocalStore(base / "store")
            revision = production_player._stage_story_companions(store, output, skip_stories=True)
            files, metadata = companions.restore(store, revision)
            self.assertEqual(set(files), companions._SONG_FILES | {"build.json"})
            self.assertEqual(metadata["songs"]["player_commit"], commit)
            self.assertTrue((output / "live2d/index.html").is_file())
            self.assertFalse((output / "story").exists())
            self.assertFalse((output / "jp").exists())

    def test_build_accepts_existing_local_store_instance(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            player_out = base / "player-out"
            player_src = base / "player-src"
            apk_dir = base / "apk-data"
            commit = "c" * 40
            self._write(player_out, "charts.json", b'{"format":2,"charts":[]}')
            self._write(player_src, "examples/live2d/index.html", b"live2d")
            for name in companions._SONG_FILES:
                self._write(player_src, "examples/" + name, name.encode())
            for kind in ("ournotes-player", "ournotes-player.live2d"):
                self._write(player_src, f"dist/{kind}.element.min.js")
            intl_sha = "1" * 64
            jp_sha = "2" * 64
            self._write(apk_dir, "apk.json", json.dumps({"apk": {"sha256": intl_sha}}).encode())
            self._write(apk_dir, "jp/apk.json", json.dumps({"apk": {"sha256": jp_sha}}).encode())
            fake_source = SimpleNamespace(
                build_player=lambda skip_stories=False: {
                    "path": str(player_out),
                    "charts": 1,
                    "models": 1,
                    "apk_sha256": intl_sha,
                    "jp_apk_sha256": jp_sha,
                    "story_count": 0,
                    "story_models": 0,
                }
            )
            store = LocalStore(base / "store")
            fake_files = {"charts.json": "3" * 64}
            fake_counts = {"charts": 1, "models": 1, "apk_data": 4}
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)), \
                    patch("updater.production_player.player_site.verify", return_value=(fake_files, fake_counts)), \
                    patch("updater.production_player.player_site.stage", return_value="4" * 64), \
                    patch("updater.production_player.player_site.restore", return_value=(fake_files, fake_counts)):
                result = production_player.build(fake_source, store, apk_dir, player_src, commit, skip_stories=True)
            self.assertEqual(result["revision"], "4" * 64)
            self.assertEqual(result["charts"], 1)
            self.assertEqual(result["models"], 1)
            self.assertEqual(result["apk_data"], 4)


class BasePlayerFingerprintTests(unittest.TestCase):
    def test_base_fingerprint_excludes_story_tables_and_assembly_but_tracks_base_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            master = root / "master"
            apk_data = root / "apk"
            master.mkdir()
            apk_data.mkdir()
            (master / "MasterLiveMusic.json").write_bytes(b'{"music":1}')
            (master / "MasterText.json").write_bytes(b'{"text":1}')
            (master / "MasterAdv.json").write_bytes(b'{"adv":1}')
            (master / "current_version.json").write_bytes(b'{"v":1}')
            (master / "MasterManifest.json").write_bytes(b'{"m":1}')
            (apk_data / "apk.json").write_bytes(b'{"apk":"sha"}')
            catalog = [(region, locale, "r1", f"snap-{language}")
                       for language, (region, locale) in SOURCES.items()]
            commit = "a" * 40

            base = production_player.base_player_inputs_fingerprint(catalog, master, apk_data, player_commit=commit)
            full = production_player.player_inputs_fingerprint(catalog, master, apk_data, skip_stories=True,
                                                               assembly_sha256="b" * 64)
            self.assertEqual(production_player.BASE_PLAYER_RECIPE_VERSION, "moenotes.base-player/1")

            (master / "MasterAdv.json").write_bytes(b'{"adv":2}')
            (master / "MasterAdvChat.json").write_bytes(b'{"chat":1}')
            (master / "current_version.json").write_bytes(b'{"v":2}')
            (master / "MasterManifest.json").write_bytes(b'{"m":2}')
            self.assertEqual(production_player.base_player_inputs_fingerprint(catalog, master, apk_data,
                                                                              player_commit=commit), base)
            self.assertNotEqual(production_player.player_inputs_fingerprint(
                catalog, master, apk_data, skip_stories=True, assembly_sha256="b" * 64), full)
            self.assertNotEqual(production_player.player_inputs_fingerprint(
                catalog, master, apk_data, skip_stories=True, assembly_sha256="c" * 64), full)

            (master / "MasterLiveMusic.json").write_bytes(b'{"music":2}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit=commit), base)
            (master / "MasterLiveMusic.json").write_bytes(b'{"music":1}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit="d" * 40), base)
            (apk_data / "apk.json").write_bytes(b'{"apk":"other"}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit=commit), base)


if __name__ == "__main__":
    unittest.main()
