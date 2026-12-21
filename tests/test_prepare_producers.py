import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.prepare_producers import ProducerError, checkout, prepare


class PrepareProducersTests(unittest.TestCase):
    def test_checkout_refuses_existing_wrong_origin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "nnnotes"
            (root / ".git").mkdir(parents=True)
            with patch("deploy.prepare_producers.run", return_value="https://wrong.invalid/repo"):
                with self.assertRaises(ProducerError):
                    checkout("https://example.invalid/repo.git", "deadbeef", root, "nnnotes")

    def test_prepare_pins_commits_installs_requirements_and_builds_player(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "producers"
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                if command[:3] == ["git", "-C", str(root / "nnnotes")]:
                    if command[-2:] == ["remote", "get-url"]:
                        return "https://github.com/StarMoe-org/nnnotes.git"
                    return "a" * 40
                if command[:3] == ["git", "-C", str(root / "player")]:
                    return "b" * 40
                return ""

            def fake_checkout(repository, ref, destination, label):
                destination.mkdir(parents=True, exist_ok=True)
                (destination / ".git").mkdir(exist_ok=True)
                if label == "nnnotes":
                    (destination / ".github").mkdir()
                    (destination / ".github" / "nnnotes.txt").write_text("nnnotes==0")
                    return destination, "a" * 40
                (destination / "package.json").write_text("{}")
                (destination / "dist").mkdir()
                (destination / "examples" / "songs").mkdir(parents=True)
                for name in ("ournotes-player.element.min.js", "ournotes-player.story.element.min.js",
                             "ournotes-player.live2d.element.min.js"):
                    (destination / "dist" / name).write_text("")
                for name in ("index.html", "songs.js", "catalog.js", "text.js", "replay-panel.js", "replay-worker.js", "replay-preset.js"):
                    (destination / "examples" / "songs" / name).write_text("")
                return destination, "b" * 40

            with patch("deploy.prepare_producers.checkout", side_effect=fake_checkout), \
                    patch("deploy.prepare_producers.run", side_effect=fake_run), \
                    patch("deploy.prepare_producers.build_player"):
                result = prepare(root=root, nnnotes_repository="https://github.com/x/nn.git", nnnotes_ref="main",
                                 player_repository="https://github.com/x/player.git", player_ref="main", python="python")
            self.assertEqual(result["nnnotes_commit"], "a" * 40)
            self.assertEqual(result["player_commit"], "b" * 40)
            self.assertTrue(any(command[:3] == ["python", "-m", "pip"] for command in calls))

    def test_prepare_requires_empty_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "producers"
            root.mkdir()
            (root / "leftover").write_text("x")
            with self.assertRaises(ProducerError):
                prepare(root=root, nnnotes_repository="https://github.com/x/nn.git", nnnotes_ref="main",
                        player_repository="https://github.com/x/player.git", player_ref="main", python="python")


if __name__ == "__main__":
    unittest.main()
