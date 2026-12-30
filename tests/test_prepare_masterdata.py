import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from deploy import prepare_masterdata
from deploy.prepare_masterdata import PrepareError, REGIONS, checkout_sparse, sparse_paths, verify_version_alignment
from nnnotes import musicdata


class PrepareMasterDataTests(unittest.TestCase):
    def setUp(self):
        self.regions = {}
        for slug in REGIONS.values():
            entry = {"version": f"master-{slug}", "resource_version": "1.3.0.200"}
            if slug == "jp":
                entry["resource_hash"] = "a" * 32
            self.regions[slug] = entry
        self.document = {"schema_version": 1, "regions": self.regions}

    def test_sparse_checkout_contains_replay_tables_not_unrelated_tables(self):
        paths = sparse_paths(self.document)
        self.assertIn("/current_version.json", paths)
        self.assertIn("/hk-tw-mo/MasterManifest.json", paths)
        self.assertIn("/hk-tw-mo/MasterLiveSettings.json", paths)
        self.assertIn("/jp/MasterLiveMusic.json", paths)
        self.assertIn("/jp/MasterText.json", paths)
        self.assertNotIn("/hk-tw-mo/MasterAdv.json", paths)
        self.assertIn("/jp/MasterCharacterCostume.json", paths)
        required = set(musicdata.tables_of(True, False)) | {"MasterCharacterCostume"}
        self.assertEqual(len(paths), 1 + len(REGIONS) * (len(required) + 1))

    def test_story_tables_are_added_only_when_requested(self):
        paths = sparse_paths(self.document, include_stories=True)
        self.assertIn("/hk-tw-mo/MasterAdv.json", paths)
        self.assertIn("/hk-tw-mo/MasterAdvChat.json", paths)
        self.assertIn("/jp/MasterStoryEpisode.json", paths)
        self.assertIn("/jp/MasterStoryLiveResultEpisode.json", paths)
        self.assertIn("/jp/MasterText.json", paths)

    def test_sparse_checkout_materializes_only_selected_masterdata_files(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source"
            source.mkdir()
            regions = {}
            for slug in REGIONS.values():
                regions[slug] = {"version": f"master-{slug}", "resource_version": "1.3.0.200",
                                 "data_path": slug, "manifest_sha256": "0" * 64}
                folder = source / slug
                folder.mkdir()
                (folder / "MasterManifest.json").write_text("{}\n")
                (folder / "MasterLiveSettings.json").write_text("{}\n")
                (folder / "MasterAdv.json").write_text("{}\n")
            (source / "current_version.json").write_text(json.dumps({"schema_version": 1, "regions": regions}))
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            subprocess.run(["git", "-C", str(source), "add", "."], check=True)
            subprocess.run(["git", "-C", str(source), "-c", "user.name=fixture", "-c",
                            "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
            clone = base / "clone"
            subprocess.run(["git", "clone", "-q", "--no-checkout", str(source), str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "config", "core.autocrlf", "true"], check=True)
            checkout_sparse(clone, {"schema_version": 1, "regions": regions})
            self.assertEqual(subprocess.run(["git", "-C", str(clone), "config", "--get", "core.autocrlf"],
                                            check=True, capture_output=True, text=True).stdout.strip(), "false")
            git_manifest = subprocess.run(["git", "-C", str(clone), "show", "HEAD:hk-tw-mo/MasterManifest.json"],
                                          check=True, capture_output=True).stdout
            self.assertEqual((clone / "hk-tw-mo/MasterManifest.json").read_bytes(), git_manifest)
            self.assertTrue((clone / "current_version.json").is_file())
            self.assertTrue((clone / "hk-tw-mo/MasterManifest.json").is_file())
            self.assertTrue((clone / "hk-tw-mo/MasterLiveSettings.json").is_file())
            self.assertFalse((clone / "hk-tw-mo/MasterAdv.json").exists())

    def test_rejects_stale_cloned_version_before_catalog_extraction(self):
        public = {slug: dict(entry) for slug, entry in self.regions.items()}
        public["hk-tw-mo"]["version"] = "new-master"
        with self.assertRaisesRegex(PrepareError, "behind current metadata for hk-tw-mo"):
            verify_version_alignment(self.document, public)

    def test_checks_jp_resource_hash_as_well_as_version(self):
        public = {slug: dict(entry) for slug, entry in self.regions.items()}
        public["jp"]["resource_hash"] = "b" * 32
        with self.assertRaisesRegex(PrepareError, "behind current metadata for jp"):
            verify_version_alignment(self.document, public)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self, limit=-1):
        return self.payload if limit < 0 else self.payload[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def open(self, request, timeout=30):
        self.requests.append((request, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, int):
            raise HTTPError(request.full_url, outcome, "fixture", {}, None)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)


class ReadPublicVersionsTests(unittest.TestCase):
    URL = "https://metadata.example.test/current_version.json"
    BODY = json.dumps({"schema_version": 1, "regions": {"hk-tw-mo": {"version": "v1"}}}).encode()

    def call(self, outcomes, **options):
        opener = FakeOpener(outcomes)
        sleeps = []
        with patch.object(prepare_masterdata, "build_opener", return_value=opener), \
             patch.object(prepare_masterdata.time, "sleep", sleeps.append):
            regions = prepare_masterdata.read_public_versions(self.URL, delay=0.5, **options)
        return regions, opener, sleeps

    def test_retries_transient_http_and_transport_errors_then_succeeds(self):
        regions, opener, sleeps = self.call([522, URLError("reset"), 503, TimeoutError("slow"), self.BODY])
        self.assertEqual(regions, {"hk-tw-mo": {"version": "v1"}})
        self.assertEqual(len(opener.requests), 5)
        self.assertEqual(opener.requests[0][1], 30)
        self.assertEqual(sleeps, [0.5, 1.0, 2.0, 4.0])

        regions, opener, sleeps = self.call([429, self.BODY])
        self.assertEqual(regions, {"hk-tw-mo": {"version": "v1"}})
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(sleeps, [0.5])

    def test_does_not_retry_non_transient_http_errors(self):
        for status in (400, 403, 404, 410):
            with self.subTest(status=status):
                opener = FakeOpener([status, self.BODY])
                sleeps = []
                with patch.object(prepare_masterdata, "build_opener", return_value=opener), \
                     patch.object(prepare_masterdata.time, "sleep", sleeps.append):
                    with self.assertRaisesRegex(PrepareError, "Cannot read current public version metadata"):
                        prepare_masterdata.read_public_versions(self.URL, delay=0.5)
                self.assertEqual(len(opener.requests), 1)
                self.assertEqual(sleeps, [])

    def test_fails_cleanly_after_exhausting_bounded_retries(self):
        opener = FakeOpener([503] * 5)
        sleeps = []
        with patch.object(prepare_masterdata, "build_opener", return_value=opener), \
             patch.object(prepare_masterdata.time, "sleep", sleeps.append):
            with self.assertRaisesRegex(PrepareError, "Cannot read current public version metadata"):
                prepare_masterdata.read_public_versions(self.URL, delay=0.5)
        self.assertEqual(len(opener.requests), 5)
        self.assertEqual(sleeps, [0.5, 1.0, 2.0, 4.0])

    def test_invalid_payload_is_not_retried(self):
        opener = FakeOpener([b"[]", self.BODY])
        sleeps = []
        with patch.object(prepare_masterdata, "build_opener", return_value=opener), \
             patch.object(prepare_masterdata.time, "sleep", sleeps.append):
            with self.assertRaisesRegex(PrepareError, "Invalid document in current public version"):
                prepare_masterdata.read_public_versions(self.URL, delay=0.5)
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(sleeps, [])


class PrepareMasterDataRefreshTests(unittest.TestCase):
    def write_commit(self, source, marker):
        regions = {}
        for slug in REGIONS.values():
            entry = {"version": f"master-{slug}-{marker}", "resource_version": "1.3.0.200",
                     "data_path": slug, "manifest_sha256": "0" * 64}
            if slug == "jp":
                entry["resource_hash"] = "a" * 32
            regions[slug] = entry
        document = {"schema_version": 1, "regions": regions}
        for path in sparse_paths(document):
            relative = path.lstrip("/")
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative == "current_version.json":
                target.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")
            else:
                target.write_text(f'{{"marker":"{marker}"}}\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", f"fixture-{marker}"], check=True)
        return document

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_prepare_refresh_fetches_and_resets_existing_clone(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "source"
            source.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            subprocess.run(["git", "-C", str(source), "config", "uploadpack.allowFilter", "true"], check=True)
            first_doc = self.write_commit(source, "v1")
            clone = base / "clone"
            public = {"regions": first_doc["regions"]}
            with patch.object(prepare_masterdata, "REPOSITORY", source.as_uri()), \
                 patch.object(prepare_masterdata, "read_public_versions", lambda url: public["regions"]):
                first = prepare_masterdata.prepare(clone)
                first_revision = first["revision"]
                self.assertEqual(first_revision, self.git(source, "rev-parse", "HEAD"))
                self.assertIn("master-hk-tw-mo-v1", (clone / "current_version.json").read_text(encoding="utf-8"))

                second_doc = self.write_commit(source, "v2")
                # Without refresh the existing clone stays on its original commit.
                unchanged = prepare_masterdata.prepare(clone)
                self.assertEqual(unchanged["revision"], first_revision)

                public["regions"] = second_doc["regions"]
                refreshed = prepare_masterdata.prepare(clone, refresh=True)
                self.assertNotEqual(refreshed["revision"], first_revision)
                self.assertEqual(refreshed["revision"], self.git(source, "rev-parse", "HEAD"))
                self.assertEqual(self.git(clone, "rev-parse", "HEAD"), refreshed["revision"])
                self.assertIn("master-hk-tw-mo-v2", (clone / "current_version.json").read_text(encoding="utf-8"))
                self.assertIn('"marker":"v2"', (clone / "hk-tw-mo" / "MasterManifest.json").read_text(encoding="utf-8"))

    def test_cli_refresh_flag_is_forwarded(self):
        with patch.object(prepare_masterdata, "prepare", return_value={"root": "x"}) as prepare_mock, \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(prepare_masterdata.main(["--root", "x", "--refresh"]), 0)
        self.assertTrue(prepare_mock.call_args.kwargs["refresh"])
        self.assertFalse(prepare_mock.call_args.kwargs["include_stories"])
        with patch.object(prepare_masterdata, "prepare", return_value={"root": "x"}) as prepare_mock, \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(prepare_masterdata.main(["--root", "x"]), 0)
        self.assertFalse(prepare_mock.call_args.kwargs["refresh"])


if __name__ == "__main__":
    unittest.main()
