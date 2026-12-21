import json
import subprocess
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
