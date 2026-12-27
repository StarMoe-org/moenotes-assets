"""Unit tests for `deploy.prepare_slidepuzzle` and GHA publish workflow wiring."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from deploy.prepare_slidepuzzle import PuzzleError, main, prepare
from updater import companions
from updater.storage import LocalStore

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _make_repo(root: Path, files: dict[str, bytes]) -> tuple[Path, str]:
    repo = root / "producer"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    for rel, data in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add slidepuzzle dist")
    return repo, _git(repo, "rev-parse", "HEAD")


def _sample_dist() -> dict[str, bytes]:
    return {
        "dist/index.jsonl": b'{"musicId":100001,"grid":3,"file":"100001_3.jsonl"}\n',
        "dist/100001_3.jsonl": b'{"type":"meta","musicId":100001}\n{"type":"step","index":1,"move":"D"}\n',
        "dist/main.js": b"console.log('slidepuzzle');\n",
        "dist/piece.png": b"\x89PNG\r\n\x1a\nsynthetic",
    }


class PrepareSlidepuzzleTests(unittest.TestCase):
    def test_prepare_output_passes_companions_validator_stage_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, expected_commit = _make_repo(base, _sample_dist())
            out = base / "out"
            summary = prepare(repo.as_uri(), "master", out)

            self.assertEqual(summary["format"], "moenotes.slidepuzzle-build/1")
            self.assertEqual(summary["producer_commit"], expected_commit)
            self.assertEqual(summary["files"], 4)

            manifest = json.loads((out / "slidepuzzle" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["format"], "moenotes.slidepuzzle/1")
            self.assertIn("dist/index.jsonl", manifest["files"])
            record = manifest["files"]["dist/index.jsonl"]
            self.assertEqual(set(record), {"sha256", "bytes", "mime"})
            self.assertEqual(record["mime"], "application/json")
            self.assertEqual(record["bytes"], len((out / "slidepuzzle" / "dist" / "index.jsonl").read_bytes()))
            self.assertEqual(manifest["files"]["dist/main.js"]["mime"], "text/javascript")

            hashes, metadata = companions.verify(out)
            self.assertEqual(metadata["slidepuzzle"], {"files": 4})
            self.assertIn("slidepuzzle", metadata["families"])
            self.assertIn("slidepuzzle/dist/index.jsonl", hashes)

            store = LocalStore(base / "store")
            revision = companions.stage(store, out)
            restored_hashes, restored_metadata = companions.restore(store, revision)
            self.assertEqual(restored_hashes, hashes)
            self.assertEqual(restored_metadata["slidepuzzle"], {"files": 4})

    def test_main_cli_defaults_and_invalid_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo, commit = _make_repo(base, {"dist/index.jsonl": b"{}\n"})
            out = base / "cli-out"
            import contextlib, io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["--repository", repo.as_uri(), "--ref", commit, "--output", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["producer_commit"], commit)

            # Non-empty output directory is refused.
            self.assertEqual(main(["--repository", repo.as_uri(), "--ref", "master", "--output", str(out)]), 2)
            self.assertEqual(main(["--repository", "not-a-url", "--ref", "master", "--output", str(base / "o2")]), 2)
            self.assertEqual(main(["--repository", repo.as_uri(), "--ref=-rf", "--output", str(base / "o3")]), 2)

    def test_unreviewed_extension_external_url_and_missing_dist_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bad_ext_repo, _ = _make_repo(base / "a", {"dist/payload.gz": b"\x1f\x8b..."})
            bad_out = base / "bad-ext-out"
            with self.assertRaises(PuzzleError):
                prepare(bad_ext_repo.as_uri(), "master", bad_out)
            self.assertFalse((bad_out / "slidepuzzle").exists())

            bad_url_repo, _ = _make_repo(base / "b", {"dist/main.js": b"fetch('https://evil.invalid/x')"})
            with self.assertRaises(PuzzleError):
                prepare(bad_url_repo.as_uri(), "master", base / "bad-url-out")

            no_dist_repo, _ = _make_repo(base / "c", {"README.md": b"no dist"})
            with self.assertRaises(PuzzleError):
                prepare(no_dist_repo.as_uri(), "master", base / "no-dist-out")


@unittest.skipIf(yaml is None, "PyYAML is required")
class SlidepuzzleWorkflowWiringTests(unittest.TestCase):
    def test_release_assets_workflow_stages_and_merges_slidepuzzle(self):
        workflow_path = WORKTREE_ROOT / ".github" / "workflows" / "release-assets.yml"
        doc = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        inputs = doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["include_slidepuzzle"]["default"], True)

        steps = doc["jobs"]["release"]["steps"]
        run_step = next(step for step in steps if "run" in step and "--story-batch-limit" in step["run"])
        script = run_step["run"]
        self.assertIn("deploy.prepare_slidepuzzle", script)
        self.assertIn('--companions-source "$SLIDEPUZZLE"', script)
        job_env = doc["jobs"]["release"].get("env", {})
        self.assertIn("MOENOTES_SLIDEPUZZLE_REPOSITORY", job_env)
        self.assertEqual(job_env.get("MOENOTES_SLIDEPUZZLE_REF"), "master")

        # Keep publish-delta step last so `current/slidepuzzle/*` is published on every release.
        self.assertIn("publish-delta", steps[-1]["run"])
        result = subprocess.run(["bash", "-n"], input=script.encode("utf-8"), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
