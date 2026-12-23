"""Synthetic production player closure tests; no network or real game data is used."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from updater import companions, production_player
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


if __name__ == "__main__":
    unittest.main()
