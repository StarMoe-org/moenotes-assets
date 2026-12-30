"""Synthetic tests for updater.stale and the release workflow reconcile loop."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from updater import stale
from updater.pipeline import SOURCES, ConflictDuringBuild
from updater.publication import digest
from updater.storage import LocalStore


REGIONS = {
    "zh-cn": ("tw", "zh-Hans", "hk-tw-mo"),
    "zh-tw": ("tw", "zh-Hant", "hk-tw-mo"),
    "en-us": ("en", "en", "en"),
    "ko-kr": ("kr", "ko", "kr"),
    "ja-jp": ("jp", "ja", "jp"),
}


def write_file(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_scores(root, languages):
    data = json.dumps({"format": "moenotes.scores/1", "languages": languages},
                      sort_keys=True, separators=(",", ":")).encode()
    revision = digest(data)
    write_file(Path(root) / "published/scores/versions" / f"{revision}.json", data)
    write_file(Path(root) / "published/scores/current.json", json.dumps({"revision": revision}).encode())
    return revision


def stored_scope(language, *, version="rv-1", snapshot="snap-1", probe="probe-1"):
    region, locale, metadata_region = REGIONS[language]
    return {"source": {
        "region": region, "locale": locale, "metadata_region": metadata_region,
        "resource_version": version, "snapshot": snapshot, "probe": probe,
    }}


def all_stored():
    return {language: stored_scope(language) for language in SOURCES}


def unchanged(metadata_region):
    return {"unchanged": True, "metadata_region": metadata_region}


def changed(language, *, version="rv-1", snapshot="snap-1"):
    region, locale, metadata_region = REGIONS[language]
    return {"source": {
        "region": region, "locale": locale, "metadata_region": metadata_region,
        "resource_version": version, "snapshot": snapshot, "probe": "new-probe",
    }, "items": []}


class FakeSource:
    def __init__(self, replies, stable):
        self.replies = replies
        self.stable = list(stable)
        self.calls = []
        self.finished = False

    def plan_scores(self, region, locale, known=None):
        self.calls.append((region, locale, known))
        reply = self.replies[(region, locale)]
        return reply(known) if callable(reply) else reply

    def finish(self):
        self.finished = True
        return {"stable": self.stable}


class StaleLanguageDetectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.root / "store"
        self.store.mkdir()

    def test_all_five_unchanged_returns_no_stale_languages(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): unchanged(metadata) for region, locale, metadata in REGIONS.values()}
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), [])
        self.assertTrue(source.finished)
        self.assertEqual([call[:2] for call in source.calls], list(SOURCES.values()))
        self.assertEqual([call[2] for call in source.calls], ["probe-1"] * len(SOURCES))
        # A LocalStore instance is accepted as well as a path.
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(LocalStore(self.store), source), [])

    def test_missing_or_incomplete_scores_publication_returns_all_five(self):
        valid = json.dumps({"format": "moenotes.scores/1", "languages": {}}).encode()
        valid_revision = digest(valid)
        cases = {
            "missing_pointer": lambda root: None,
            "malformed_pointer": lambda root: write_file(root / "published/scores/current.json", b"{"),
            "bad_revision": lambda root: write_file(
                root / "published/scores/current.json", b'{"revision":"not-a-digest"}'),
            "missing_version": lambda root: write_file(
                root / "published/scores/current.json", json.dumps({"revision": "a" * 64}).encode()),
            "digest_mismatch": lambda root: (
                write_file(root / "published/scores/versions" / f"{'a' * 64}.json", valid),
                write_file(root / "published/scores/current.json", json.dumps({"revision": "a" * 64}).encode()),
            ),
            "missing_languages": lambda root: (
                write_file(root / "published/scores/versions" / f"{valid_revision}.json", valid),
                write_file(root / "published/scores/current.json",
                           json.dumps({"revision": valid_revision}).encode()),
            ),
        }
        for name, setup in cases.items():
            with self.subTest(case=name):
                store = self.root / name / "store"
                store.mkdir(parents=True)
                setup(store)
                source = FakeSource({}, [])
                self.assertEqual(stale.find_stale_languages(store, source), list(SOURCES))
                self.assertEqual(source.calls, [])

    def test_partial_region_update_marks_only_changed_language_stale(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): unchanged(metadata) for region, locale, metadata in REGIONS.values()}
        replies[("en", "en")] = changed("en-us", version="rv-2", snapshot="snap-2")
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), ["en-us"])
        self.assertTrue(source.finished)

    def test_probe_miss_with_matching_identity_is_not_stale(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): changed(language) for language, (region, locale) in SOURCES.items()}
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), [])
        self.assertEqual([call[2] for call in source.calls], ["probe-1"] * len(SOURCES))

    def test_unstable_region_marks_its_languages_stale(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): unchanged(metadata) for region, locale, metadata in REGIONS.values()}
        source = FakeSource(replies, ["hk-tw-mo", "en", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), ["ko-kr"])
        source = FakeSource(replies, ["en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), ["zh-cn", "zh-tw"])

    def test_missing_or_invalid_stored_scope_is_stale_without_probe(self):
        languages = all_stored()
        del languages["ja-jp"]
        languages["ko-kr"] = {"source": {"region": "kr", "locale": "xx",
                                         "resource_version": "rv-1", "snapshot": "snap-1"}}
        languages["en-us"]["source"].pop("snapshot")
        write_scores(self.store, languages)
        replies = {("tw", "zh-Hans"): unchanged("hk-tw-mo"), ("tw", "zh-Hant"): unchanged("hk-tw-mo")}
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(stale.find_stale_languages(self.store, source), ["en-us", "ko-kr", "ja-jp"])
        self.assertEqual([call[:2] for call in source.calls], [("tw", "zh-Hans"), ("tw", "zh-Hant")])

    def test_stability_uses_changed_reply_source_metadata_region(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): changed(language) for language, (region, locale) in SOURCES.items()}
        source = FakeSource(replies, ["en", "kr", "jp"])
        # The tw languages were represented by a changed plan whose metadata_region is in source.
        self.assertEqual(stale.find_stale_languages(self.store, source), ["zh-cn", "zh-tw"])


class StaleCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.root / "store"
        self.store.mkdir()
        self.config = self.root / "config.toml"
        self.config.write_text("", encoding="utf-8")
        self.assembly = self.root / "MoenotesAssets.dll"
        self.assembly.write_bytes(b"assembly")

    def args(self):
        return ["--config", str(self.config), "--store", str(self.store), "--assembly", str(self.assembly)]

    def run_cli(self, source):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(stale, "open_source", lambda assembly, config: nullcontext(source)), \
             redirect_stdout(stdout), redirect_stderr(stderr):
            code = stale.main(self.args())
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_prints_comma_separated_stale_languages_in_source_order(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): unchanged(metadata) for region, locale, metadata in REGIONS.values()}
        replies[("jp", "ja")] = changed("ja-jp", version="rv-2")
        replies[("en", "en")] = changed("en-us", snapshot="snap-2")
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(self.run_cli(source), (0, "en-us,ja-jp\n", ""))

    def test_cli_prints_empty_line_when_all_fresh(self):
        write_scores(self.store, all_stored())
        replies = {(region, locale): unchanged(metadata) for region, locale, metadata in REGIONS.values()}
        source = FakeSource(replies, ["hk-tw-mo", "en", "kr", "jp"])
        self.assertEqual(self.run_cli(source), (0, "\n", ""))

    def test_cli_missing_inputs_exit_2_without_traceback(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = stale.main(["--config", str(self.root / "missing.toml"), "--store", str(self.store)])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Stale check aborted", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = stale.main(["--config", str(self.config), "--store", str(self.store),
                               "--assembly", str(self.root / "missing.dll")])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("C# assembly is missing", stderr.getvalue())

    def test_cli_unexpected_error_exits_2_and_conflict_exits_75(self):
        write_scores(self.store, all_stored())

        class FailingSource(FakeSource):
            def __init__(self, error):
                super().__init__({}, [])
                self.error = error

            def plan_scores(self, region, locale, known=None):
                raise self.error

        code, out, err = self.run_cli(FailingSource(RuntimeError("private details")))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Stale check aborted (RuntimeError)", err)
        self.assertNotIn("private details", err)
        self.assertNotIn("Traceback", err)

        code, out, err = self.run_cli(FailingSource(ConflictDuringBuild("source changed")))
        self.assertEqual(code, 75)
        self.assertEqual(out, "")
        self.assertIn("source changed", err)


class WorkflowReconcileWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release-assets.yml").read_text(encoding="utf-8")

    def test_workflow_wires_stale_detection_refresh_and_retry_loop(self):
        workflow = self.workflow
        self.assertIn("MAX_RECONCILE_ROUNDS=3", workflow)
        self.assertIn("PENDING_LANGUAGES", workflow)
        self.assertIn('export MOENOTES_ART_LANGUAGES="$INPUT_LANGUAGES"', workflow)
        self.assertIn('export MOENOTES_ART_READY=""', workflow)
        self.assertIn('export MOENOTES_ART_READY="$INPUT_LANGUAGES"', workflow)
        self.assertIn("updater.stale --config", workflow)
        self.assertIn('deploy.prepare_masterdata --root "$MASTER" --refresh', workflow)
        self.assertIn('deploy.prepare_masterdata --root "$MASTER" --include-stories --refresh', workflow)
        self.assertIn('rm -rf "$RECOGNITION"', workflow)
        self.assertIn('"$player_rc" -eq 75', workflow)
        self.assertIn("exit 75", workflow)
        self.assertIn('PENDING_LANGUAGES="$STALE_LANGUAGES"', workflow)
        self.assertIn('INPUT_LANGUAGES="$(merge_languages', workflow)

    def test_step3_pushes_store_cache_after_each_language_only_when_not_build_only(self):
        workflow = self.workflow
        loop_start = workflow.index('for lang in "${LANGS[@]}"; do')
        loop_end = workflow.index("\n            done", loop_start)
        loop = workflow[loop_start:loop_end]
        self.assertEqual(loop.count("deploy.store_cache push"), 1)
        guard_start = loop.index('if [ "$BUILD_ONLY" != "true" ]; then')
        guard_end = loop.index("\n              fi", guard_start)
        self.assertIn("deploy.store_cache push", loop[guard_start:guard_end])
        self.assertNotIn("deploy.store_cache push", loop[:guard_start] + loop[guard_end:])
        self.assertEqual(workflow.count("deploy.store_cache push"), 2)

    def test_workflow_shell_syntax_is_valid(self):
        import yaml
        doc = yaml.safe_load(self.workflow)
        script = next(step["run"] for step in doc["jobs"]["release"]["steps"]
                      if "run" in step and "--story-batch-limit" in step["run"])
        try:
            result = subprocess.run(["bash", "-n"], input=script.encode("utf-8"), capture_output=True)
        except FileNotFoundError:
            self.skipTest("bash is unavailable")
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
