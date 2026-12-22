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
