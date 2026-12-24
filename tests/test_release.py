import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import boto3
from moto import mock_aws

from tests.test_music_site import JACKET, LANGUAGE, snapshot, webp
from updater import music_site, release
from updater.assets import AssetPublication
from updater.publication import ROOT, IntegrityError, Publication, encode, object_key, root_collections, version_key
from updater.scores import ScorePublication
from updater.storage import Conflict, LocalStore, S3Store


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.site = base / "store", base / "site"
        self.seed(LocalStore(self.root))

    def seed(self, store):
        self.store = store
        self.scores, self.jackets = snapshot(store)
        self.stage(ScorePublication, self.scores)
        self.stage(Publication, self.jackets)

    def stage(self, cls, scope):
        pub = cls(self.store)
        pub.activate(pub.stage({LANGUAGE: scope}))

    def change_cover(self):
        thumb = self.jackets["entries"][JACKET]["music"]
        thumb["file"] = Publication(self.store).blob(webp("blue"), "image/webp")
        self.stage(Publication, self.jackets)

    def export(self):
        return music_site.publish(self.root, LANGUAGE, self.site)

    def test_cli_pins_both_inputs_and_rollback_leaves_candidates_alone(self):
        command = [sys.executable, "-B", "-m", "updater.release", "--store", str(self.root)]
        first = json.loads(subprocess.check_output(command))
        self.assertEqual(first["generation"], 1)
        self.change_cover()
        old = self.export()
        self.assertEqual(old["inputs"], dict(first["collections"], root=first["revision"], language=LANGUAGE))
        self.assertEqual((self.site / old["siteRoot"] / "jackets/cover.webp").read_bytes(), webp("red"))
        second = release.publish(self.store)
        new = self.export()
        self.assertEqual((self.site / new["siteRoot"] / "jackets/cover.webp").read_bytes(), webp("blue"))
        self.assertEqual(new["inputs"]["root"], second["revision"])
        with patch.object(self.store, "write", side_effect=AssertionError("unexpected write")):
            self.assertFalse(release.publish(self.store)["published"])
        restored = json.loads(subprocess.check_output(command + ["--rollback", first["revision"]]))
        self.assertEqual((restored["generation"], restored["previous"]), (3, second["revision"]))
        self.assertEqual(self.export(), old)
        self.assertEqual(Publication(self.store).revision, second["collections"]["jackets"])
        self.assertTrue((self.site / new["siteRoot"]).is_dir())

    def test_interrupted_writes_and_retry(self):
        first = release.publish(self.store)
        self.change_cover()
        write = self.store.write
        for target in ("published/root/versions/", ROOT):
            def interrupt(key, data, expected=None):
                if key.startswith(target):
                    raise OSError("interrupted")
                write(key, data, expected)

            with patch.object(self.store, "write", side_effect=interrupt), self.assertRaises(OSError):
                release.publish(self.store)
            self.assertEqual(self.export()["inputs"]["root"], first["revision"])
        self.assertEqual(release.publish(self.store)["generation"], 2)

    def test_invalid_rollback_and_damaged_previous_thumbnail_leave_root_alone(self):
        first = release.publish(self.store)
        old_ref = self.jackets["entries"][JACKET]["music"]["file"]
        self.change_cover()
        release.publish(self.store)
        before = self.store.read(ROOT)
        (self.root / object_key(old_ref)).write_bytes(b"bad")
        for revision in (first["revision"], "0" * 64, "../root"):
            with self.assertRaises(IntegrityError):
                release.publish(self.store, revision)
            self.assertEqual(self.store.read(ROOT), before)
        self.assertTrue(self.export()["published"])

    def test_requires_valid_root_and_never_downgrades_existing_site(self):
        with self.assertRaises(IntegrityError):
            music_site.publish(self.root, LANGUAGE, self.site, require_root=True)
        first = release.publish(self.store)
        self.export()
        before = (self.site / "build.json").read_bytes()
        for key in (version_key(first["collections"]["scores"], "scores"), version_key(first["revision"], "root"), ROOT):
            (self.root / key).unlink()
            with self.assertRaises(IntegrityError):
                self.export()
            self.assertEqual((self.site / "build.json").read_bytes(), before)

    def test_malformed_generation_blocks_promotion_and_reads(self):
        first = release.publish(self.store)
        for generation in (True, 0, None, -1, "1"):
            data = encode(dict(revision=first["revision"], generation=generation))
            self.store.write(ROOT, data, self.store.read(ROOT)[1])
            with self.assertRaises(IntegrityError):
                release.publish(self.store)
            with self.assertRaises(IntegrityError):
                self.export()
            self.assertEqual(self.store.read(ROOT)[0], data)

    def test_new_root_during_export_cannot_replace_site(self):
        self.export()
        before = (self.site / "build.json").read_bytes()
        self.change_cover()
        immutable = music_site.immutable

        def switch(site, key, data):
            immutable(site, key, data)
            if key.endswith("/build.json"):
                release.publish(self.store)

        with patch.object(music_site, "immutable", switch), self.assertRaisesRegex(IntegrityError, "Root changed"):
            self.export()
        self.assertEqual((self.site / "build.json").read_bytes(), before)

    def test_rejects_mismatched_and_damaged_assets_and_disappearing_collection(self):
        first = release.publish(self.store)
        ref = AssetPublication(self.store).blob(b"text", "text/plain; charset=utf-8")
        asset = dict(key="Text/a", converter="text", files={"a.txt": ref})
        scope = dict(source=dict(self.jackets["source"], snapshot="c" * 64), entries={"Text/a": asset},
                     groups=[dict(converter="text", prefix="Text/", keys=["Text/a"])])
        self.stage(AssetPublication, scope)
        with self.assertRaisesRegex(IntegrityError, "catalogs"):
            release.publish(self.store)
        scope["source"] = self.jackets["source"]
        self.stage(AssetPublication, scope)
        second = release.publish(self.store)
        self.assertEqual(second["previous"], first["revision"])
        self.assertIn("assets", root_collections(self.store, second["revision"]))
        before = self.store.read(ROOT)
        (self.root / object_key(ref)).write_bytes(b"bad")
        with self.assertRaisesRegex(IntegrityError, "damaged"):
            release.publish(self.store)
        (self.root / AssetPublication.current).unlink()
        with self.assertRaisesRegex(IntegrityError, "Missing"):
            release.publish(self.store)
        self.assertEqual(self.store.read(ROOT), before)

    def test_companions_are_pinned_carried_forward_and_rollback_checked(self):
        revision = "f" * 64
        path = f"game-ui/tw/{'a' * 64}/manifest.json"
        files = {path: "b" * 64}
        metadata = dict(roots=[path], game_ui={"tw": path}, counts={"game_ui": 1}, files=1, bytes=128)
        with patch.object(release.companions, "restore", return_value=(files, metadata)):
            first = release.publish(self.store, companions_revision=revision)
            self.assertEqual(first["collections"]["companions"], revision)
            before = self.store.read(ROOT)
            reduced = dict(roots=[], game_ui={}, counts={}, files=0, bytes=0)
            def restore(_store, candidate):
                return (files, metadata) if candidate == revision else (files, reduced)
            with patch.object(release.companions, "restore", side_effect=restore):
                with self.assertRaisesRegex(IntegrityError, "Missing previously published companion"):
                    release.publish(self.store, companions_revision="e" * 64)
            self.assertEqual(self.store.read(ROOT), before)
            self.change_cover()
            second = release.publish(self.store)
            self.assertEqual(second["collections"]["companions"], revision)
            restored = release.publish(self.store, first["revision"])
            self.assertEqual(restored["collections"]["companions"], revision)
            self.assertEqual(restored["generation"], 3)

    def test_candidate_changes_during_validation(self):
        validate = release.validate

        def advance(**pubs):
            validate(**pubs)
            self.change_cover()

        with patch.object(release, "validate", advance), self.assertRaises(Conflict):
            release.publish(self.store)
        self.assertIsNone(self.store.read(ROOT))

    def test_incomplete_or_incompatible_music_never_creates_root(self):
        self.stage(Publication, dict(self.jackets, failures={JACKET: {}}))
        with self.assertRaises(IntegrityError):
            release.publish(self.store)
        self.jackets["source"]["catalog_sha256"] = "e" * 64
        self.jackets["entries"][JACKET]["source"] = self.jackets["source"]
        self.stage(Publication, self.jackets)
        with self.assertRaisesRegex(IntegrityError, "Mismatched"):
            release.publish(self.store)
        self.assertIsNone(self.store.read(ROOT))

    def check_competing_writers(self):
        first = release.publish(self.store)
        self.change_cover()
        write = self.store.write

        def race(key, data, expected=None):
            if key == ROOT:
                write(key, data, expected)
                write(key, encode(dict(revision=first["revision"], generation=3)), self.store.read(ROOT)[1])
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=race), self.assertRaises(Conflict):
            release.publish(self.store)
        self.assertEqual(json.loads(self.store.read(ROOT)[0]), dict(revision=first["revision"], generation=3))

    def test_local_stale_writer_after_rollback(self):
        self.check_competing_writers()

    @mock_aws
    def test_s3_stale_writer_after_rollback(self):
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="isolated-test")
        self.seed(S3Store(client, "isolated-test", "pilot/root"))
        self.check_competing_writers()
