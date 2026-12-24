"""Synthetic end-to-end tests for multi-family companions (songs + recognition) merge and links."""
import argparse
import json
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from deploy import remote
from tests.test_companions import recognition_tree, synthetic_pins
from tests.test_music_site import LANGUAGE, snapshot
from updater import companions, production_player, release, site
from updater.publication import Publication, digest
from updater.scores import ScorePublication
from updater.storage import LocalStore


def write(root, name, data):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_songs(root, commit="a" * 40):
    for name in sorted(companions._SONG_FILES):
        write(root, name, f"// synthetic songs page: {name}\n".encode())
    write(root, "build.json", json.dumps({"format": "moenotes.player-build/1", "player_commit": commit}).encode())


class MultiCompanionTests(unittest.TestCase):
    def test_merged_songs_and_recognition_stage_restore_and_retention(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LocalStore(base / "store")
        output = base / "player-output"
        write_songs(output, "b" * 40)
        recognition = base / "recognition"
        pins, _ = recognition_tree(recognition)
        with synthetic_pins(pins):
            revision = production_player._stage_story_companions(
                store, output, skip_stories=True, extra_sources=[recognition])
            hashes, metadata = companions.restore(store, revision)
        self.assertEqual(metadata["families"], ["recognition", "songs"])
        self.assertEqual(metadata["roots"], ["recognition/current.json", "songs/index.html"])
        self.assertEqual(metadata["counts"]["recognition"], 1)
        self.assertEqual(metadata["counts"]["songs"], 1)
        self.assertIn("recognition/current.json", hashes)
        self.assertIn("songs/index.html", hashes)
        self.assertIn("build.json", hashes)
        self.assertTrue(companions._SONG_FILES <= set(hashes))

        # Without rebuilding recognition, a changed songs closure is verified but the complete
        # previously published closure is retained.
        write(output, "songs/index.html", b"// changed songs page\n")
        with synthetic_pins(pins):
            retained = production_player._stage_story_companions(
                store, output, revision, skip_stories=True)
        self.assertEqual(retained, revision)

        # Rebuilding recognition + changed songs stages a new combined immutable revision.
        with synthetic_pins(pins):
            updated = production_player._stage_story_companions(
                store, output, revision, skip_stories=True, extra_sources=[recognition])
        self.assertNotEqual(updated, revision)
        with synthetic_pins(pins):
            updated_files, updated_metadata = companions.restore(store, updated)
        self.assertEqual(updated_metadata["families"], ["recognition", "songs"])
        self.assertEqual(updated_files["songs/index.html"], digest(b"// changed songs page\n"))

    def test_missing_extra_companion_source_is_rejected(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LocalStore(base / "store")
        output = base / "player-output"
        write_songs(output)
        with self.assertRaisesRegex(production_player.PlayerBuildError, "Extra companion source"):
            production_player._stage_story_companions(
                store, output, skip_stories=True, extra_sources=[base / "missing"])

    def test_site_link_manifest_and_publish_delta_hardlink_companions(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_root = base / "store"
        store = LocalStore(store_root)
        scores, jackets = snapshot(store)
        for publication, service in ((ScorePublication(store), scores), (Publication(store), jackets)):
            publication.activate(publication.stage({LANGUAGE: service}))

        source = base / "companions"
        pins, _ = recognition_tree(source)
        write_songs(source, "c" * 40)
        with synthetic_pins(pins):
            revision = companions.stage(store, source)
            release.publish(store, companions_revision=revision)
            delta = base / "delta"
            site.publish(store_root, delta, link_manifest=True)

        links = json.loads((delta / site.LINKS_FILE).read_bytes())["links"]
        companion_links = {name: target for name, target in links.items()
                           if target.startswith("store/companions/")}
        self.assertTrue(any(name.endswith("/recognition/current.json") for name in companion_links))
        self.assertTrue(any(name.endswith("/songs/index.html") for name in companion_links))
        for name, target in companion_links.items():
            self.assertTrue((store_root / target).is_file(), target)
        recognition_target = next(target for name, target in companion_links.items()
                                  if name.endswith("/recognition/current.json"))
        self.assertEqual(recognition_target, companions.blob_key(digest((source / "recognition/current.json").read_bytes())))

        # End-to-end server-side delta publication: links.json maps companion paths to store/companions blobs.
        server = base / "server"
        store_cache = server / "store-cache"
        shutil.copytree(store_root / "store", store_cache / "store")
        links_raw = (delta / site.LINKS_FILE).read_bytes()
        staging_id = digest(links_raw + (delta / "build.json").read_bytes())[:32]
        staging = server / "incoming" / staging_id
        shutil.copytree(delta, staging)
        result = remote.publish_delta(argparse.Namespace(
            command="publish-delta", revision=staging_id, root=server, store_cache=None,
            source="test", keep=3, max_files=100_000, max_bytes=1 << 30,
            upload_owner=None, upload_group=None, serve_group=None))
        self.assertTrue(result["published"])
        self.assertGreaterEqual(result["linked_files"], len(companion_links))
        version = server / "versions" / result["revision"]
        for name, target in companion_links.items():
            published = version.joinpath(*name.split("/"))
            original = store_cache.joinpath(*target.split("/"))
            self.assertEqual(published.read_bytes(), original.read_bytes())
            self.assertEqual(published.stat().st_ino, original.stat().st_ino)
        status = remote.status(argparse.Namespace(root=server, max_files=100_000, max_bytes=1 << 30))
        self.assertTrue(status["valid"])

        # _assemble_links caches content-addressed companion inodes without re-reading their hashes.
        focused_root = base / "server-focused"
        focused_staging = focused_root / "incoming" / ("a" * 32)
        focused_staging.mkdir(parents=True)
        blob_sha = digest((source / "recognition/current.json").read_bytes())
        target_rel = companions.blob_key(blob_sha)
        (focused_staging / "links.json").write_text(json.dumps({
            "format": site.LINKS_FORMAT,
            "links": {"versions/v1/recognition/current.json": target_rel},
        }), encoding="utf-8")
        linked, inode_cache = remote._assemble_links(focused_root, focused_staging, store_cache)
        self.assertEqual(linked, 1)
        original = store_cache.joinpath(*target_rel.split("/"))
        stat_result = original.stat()
        self.assertEqual(inode_cache[(stat_result.st_dev, stat_result.st_ino)], (stat_result.st_size, blob_sha))
        destination = focused_staging / "versions/v1/recognition/current.json"
        self.assertEqual(destination.stat().st_ino, stat_result.st_ino)
        self.assertEqual(destination.read_bytes(), (source / "recognition/current.json").read_bytes())
        from deploy import protocol as deploy_protocol
        with patch("builtins.open", side_effect=AssertionError("inode cache must avoid rehashing")):
            self.assertEqual(deploy_protocol._hash_file(destination, inode_cache),
                             (stat_result.st_size, blob_sha))


if __name__ == "__main__":
    unittest.main()
