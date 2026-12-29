"""Tests for incremental ADV story site production, companion carry-over and pull-meta."""
import argparse
import copy
import gzip
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from deploy import remote, store_cache
from tests.test_companions import (recognition_tree, songs_tree, story_site_tree,
                                   synthetic_pins, write)
from tests.test_music_site import LANGUAGE, snapshot
from tests.test_production_player import synthetic_songs_js
from updater import companions, release, site
from updater.companions import CompanionError
from updater.publication import Publication, digest, encode, version_key
from updater.scores import ScorePublication
from updater.source import AssetSource
from updater.storage import LocalStore


def _same_or_gzip(left: bytes, right: bytes, relative: Path) -> bool:
    if left == right:
        return True
    if str(relative).endswith(".gz"):
        try:
            return gzip.decompress(left) == gzip.decompress(right)
        except OSError:
            return False
    return False


def merge_story_trees(root: Path, specs, *, jp: bool = True):
    """Materialize several synthetic stories into one complete story-site closure."""
    for story_id, model_id, group, asset in specs:
        with tempfile.TemporaryDirectory() as temp:
            temp_root = Path(temp)
            story_site_tree(temp_root, story_id=story_id, model_id=model_id,
                            model_group=group, asset=asset)
            if jp:
                story_site_tree(temp_root, "jp/", story_id=story_id, model_id=model_id,
                                model_group=group, asset=asset)
            for path in temp_root.rglob("*"):
                if not path.is_file():
                    continue
                relative = path.relative_to(temp_root)
                if relative.name in ("stories.json", "models.json", "charts.json"):
                    continue
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                data = path.read_bytes()
                if target.exists():
                    if not _same_or_gzip(target.read_bytes(), data, relative):
                        raise AssertionError(f"conflicting fixture file: {relative}")
                else:
                    target.write_bytes(data)
    prefixes = ("", "jp/") if jp else ("",)
    for prefix in prefixes:
        models, model_docs = [], {}
        for path in sorted((root / prefix / "models").glob("*.json")):
            doc = json.loads(path.read_bytes())
            model_id = doc["id"]
            model_docs[model_id] = doc
            size = sum(entry["size"] for entry in doc["files"].values())
            models.append({"id": model_id, "manifest": f"models/{model_id}.json", "key": doc["key"],
                           "files": len(doc["files"]), "bytes": size, **doc["model"]})
        stories = []
        for path in sorted((root / prefix / "stories").glob("*.json")):
            doc = json.loads(path.read_bytes())
            story_id = str(doc["advId"])
            groups = doc["languages"]
            model_bytes = sum(sum(entry["size"] for entry in model_docs[mid]["files"].values())
                              for mid in doc["models"])
            size = {"common": sum(entry["size"] for entry in doc["files"].values()),
                    "models": model_bytes,
                    "languages": {code: sum(entry["size"] for entry in group["files"].values())
                                  for code, group in groups.items()}}
            row = {"id": story_id, "manifest": f"stories/{story_id}.json", **doc["story"], "size": size,
                   **{key: doc[key] for key in ("regions", "audio", "audioFormat", "fonts")}}
            stories.append(row)
        (root / prefix / "stories.json").write_bytes(encode({
            "format": "ournotes.stories/1",
            "stories": sorted(stories, key=lambda row: row["manifest"]),
        }))
        (root / prefix / "models.json").write_bytes(encode({
            "format": 2,
            "models": sorted(models, key=lambda row: row["manifest"]),
        }))
        (root / prefix / "charts.json").write_bytes(encode({"format": 2, "charts": []}))


class MetadataRestoreTests(unittest.TestCase):
    def test_verify_blobs_false_checks_version_metadata_paths_hashes_and_sizes(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_root = base / "store"
        store = LocalStore(store_root)
        source = base / "source"
        source.mkdir()
        story_site_tree(source)
        revision = companions.stage(store, source)
        files, metadata = companions.verify(source)

        shutil.rmtree(store_root / "store" / "companions")
        self.assertEqual(companions.restore(store, revision, verify_blobs=False), (files, metadata))
        with self.assertRaises(CompanionError):
            companions.restore(store, revision)

        version_file = store_root / version_key(revision, "companions")
        original = version_file.read_bytes()
        version_file.write_bytes(original + b" ")
        with self.assertRaises(CompanionError):
            companions.restore(store, revision, verify_blobs=False)
        version_file.write_bytes(original)

        def forged(name, index):
            data = encode(index)
            revision2 = digest(data)
            store.write(version_key(revision2, "companions"), data)
            with self.assertRaises(CompanionError):
                companions.restore(store, revision2, verify_blobs=False)

        minimal = {"roots": [], "game_ui": {}, "counts": {}, "files": 1, "bytes": 1}
        forged("path", {"format": companions.FORMAT, "files": {"../escape": "a" * 64}, "metadata": minimal})
        forged("hash", {"format": companions.FORMAT, "files": {"stories.json": "not-a-sha"}, "metadata": minimal})
        forged("metadata", {"format": companions.FORMAT, "files": {"stories.json": "a" * 64},
                            "metadata": {"roots": []}})
        forged("counts", {"format": companions.FORMAT, "files": {"stories.json": "a" * 64},
                          "metadata": {**minimal, "counts": {"unknown": 1}}})
        forged("sizes", {"format": companions.FORMAT, "files": {"stories.json": "a" * 64}, "metadata": minimal,
                         "sizes": {"stories.json": 0}})


class PullMetaCompanionTests(unittest.TestCase):
    def make_store(self, base: Path):
        store = base / "store"
        files, sizes = {}, {}

        def add(name, data, size=None):
            sha = digest(data)
            files[name] = sha
            sizes[name] = len(data) if size is None else size
            return sha

        add("stories.json", b'{"format":"ournotes.stories/1","stories":[]}')
        add("stories/1.json", b'{"story":true}')
        add("models.json", b'{"format":2,"models":[]}')
        add("models/m.json", b'{"model":true}')
        add("assets/" + "a" * 64 + ".json", b"{}")
        add("assets/" + "b" * 64 + ".m4a", b"audio", 5_000_000)
        add("assets/" + "c" * 64 + ".png", b"png", 5_000_000)
        add("songs/index.html", b"<html>")
        add("ournotes-player.element.min.js", b"js")
        metadata = {"roots": [], "game_ui": {}, "counts": {}, "files": len(files), "bytes": sum(sizes.values())}
        version = encode({"format": companions.FORMAT, "files": files, "metadata": metadata, "sizes": sizes})
        revision = digest(version)
        write(store, f"published/companions/versions/{revision}.json", version)
        write(store, "published/companions/current.json", encode({"revision": revision}))
        return store, files, sizes

    def test_pull_meta_skips_heavy_companion_media_and_pulls_metadata_selectively(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store, files, sizes = self.make_store(base)
        expected = sorted({
            f"store/companions/{files[name][:2]}/{files[name]}"
            for name in ("stories.json", "stories/1.json", "models.json", "models/m.json",
                         "assets/" + "a" * 64 + ".json", "songs/index.html",
                         "ournotes-player.element.min.js")
        })
        self.assertEqual(store_cache._collect_companion_meta_blobs(store), expected)
        # Already present blobs are not requested again.
        present = store / expected[0]
        present.parent.mkdir(parents=True, exist_ok=True)
        present.write_bytes(b"placeholder")
        self.assertEqual(store_cache._collect_companion_meta_blobs(store), expected[1:])

        commands, file_lists = [], []

        def fake_run(command):
            commands.append(command)
            for item in command:
                if item.startswith("--files-from="):
                    file_lists.append(Path(item.split("=", 1)[1]).read_text(encoding="utf-8").splitlines())

        args = argparse.Namespace(command="pull-meta", store=store, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"),
                                  include_recognition_thumbs=False)
        with patch.object(store_cache, "_run", fake_run), patch.object(store_cache, "_try_pull_state_archive", return_value=True):
            store_cache.pull_meta(args)
        self.assertEqual(len(commands), 1)
        self.assertFalse(any("store/companions/***" in item for item in commands[0]))
        self.assertEqual(file_lists, [])  # historical blobs require an actual consumer


class IncrementalStoryCompanionTests(unittest.TestCase):
    def test_two_then_one_story_merge_release_site_and_publish_delta_hardlinks(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_root = base / "store"
        store = LocalStore(store_root)
        scores, jackets = snapshot(store)
        for publication_class, service in ((ScorePublication, scores), (Publication, jackets)):
            publication = publication_class(store)
            publication.activate(publication.stage({LANGUAGE: service}))

        batch1 = base / "batch1"
        batch1.mkdir()
        merge_story_trees(batch1, [(1, "m1", "001", "first"), (2, "m2", "002", "second")])
        songs_tree(batch1, player_commit="a" * 40)
        pins, _ = recognition_tree(batch1)
        with synthetic_pins(pins):
            revision1 = companions.stage(store, batch1)
            files1, metadata1 = companions.restore(store, revision1)
        self.assertEqual(metadata1["counts"]["stories"], 4)

        # The remote store cache keeps every original blob (it is populated by store_cache.publish).
        server = base / "server"
        server_store_cache = server / "store-cache"
        shutil.copytree(store_root / "store", server_store_cache / "store")

        # Simulate a metadata-only runner for the second batch: drop all old heavy media blobs locally.
        removed = 0
        for name, sha in files1.items():
            if name.startswith(("assets/", "jp/assets/")) and not name.endswith((".json", ".json.gz", ".json.br")):
                path = store_root / companions.blob_key(sha)
                if path.exists():
                    path.unlink()
                    removed += 1
        self.assertGreater(removed, 0)
        # Pick a real old media blob that the second batch does not recreate (model m1/m2 moc3).
        old_media_name = next(name for name in files1
                              if name.startswith("assets/") and name.endswith(".moc3"))
        old_media_blob = store_root / companions.blob_key(files1[old_media_name])

        batch2 = base / "batch2"
        batch2.mkdir()
        merge_story_trees(batch2, [(3, "m3", "003", "third")])
        songs_tree(batch2, player_commit="a" * 40)
        recognition_tree(batch2)
        with synthetic_pins(pins):
            revision2 = companions.stage_incremental(store, batch2, revision1)
            files2, metadata2 = companions.restore(store, revision2, verify_blobs=False)
        self.assertEqual(metadata2["counts"]["stories"], 6)
        self.assertEqual(metadata2["counts"]["models"], 6)
        for prefix in ("", "jp/"):
            for story_id in (1, 2, 3):
                self.assertIn(f"{prefix}stories/{story_id}.json", files2)
        self.assertEqual(files2["stories/1.json"], files1["stories/1.json"])
        self.assertEqual(files2["jp/stories/2.json"], files1["jp/stories/2.json"])
        # Old carried blobs are never rewritten or read from the metadata-only store.
        self.assertFalse(old_media_blob.exists())

        release.publish(store, companions_revision=revision2, verify_blobs=False)
        delta = base / "delta"
        marker = site.publish(store_root, delta, link_manifest=True)
        self.assertTrue((delta / marker["siteRoot"] / "index.json").is_file())
        links = json.loads((delta / site.LINKS_FILE).read_bytes())["links"]
        companion_links = {name: target for name, target in links.items()
                           if target.startswith("store/companions/")}
        self.assertTrue(any(name.endswith("/stories/1.json") for name in companion_links))
        self.assertTrue(any(name.endswith("/stories/3.json") for name in companion_links))
        self.assertTrue(any("/jp/assets/" in name for name in companion_links))

        # Push the new immutable blobs from the runner into the server store-cache, then publish-delta.
        shutil.copytree(store_root / "store", server_store_cache / "store", dirs_exist_ok=True)
        for name, target in companion_links.items():
            self.assertTrue((server_store_cache / target).is_file(), target)
        staging_id = digest((delta / site.LINKS_FILE).read_bytes() + (delta / "build.json").read_bytes())[:32]
        staging = server / "incoming" / staging_id
        shutil.copytree(delta, staging)
        result = remote.publish_delta(argparse.Namespace(
            command="publish-delta", revision=staging_id, root=server, store_cache=None,
            source="test", keep=3, max_files=100_000, max_bytes=1 << 30,
            upload_owner=None, upload_group=None, serve_group=None))
        self.assertTrue(result["published"])
        self.assertGreaterEqual(result["linked_files"], len(companion_links))
        version_root = server / "current"
        for name, target in companion_links.items():
            published = version_root / name.removeprefix(marker["siteRoot"] + "/")
            original = server_store_cache.joinpath(*target.split("/"))
            self.assertEqual(published.read_bytes(), original.read_bytes())
            self.assertEqual(published.stat().st_ino, original.stat().st_ino)

    def test_sparse_local_songs_keep_story_and_recognition_without_historical_reads(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LocalStore(base / "store")
        previous = base / "previous"
        previous.mkdir()
        merge_story_trees(previous, [(1, "m1", "001", "first")], jp=False)
        songs_tree(previous, player_commit="a" * 40)
        pins, _ = recognition_tree(previous)
        with synthetic_pins(pins):
            revision = companions.stage(store, previous)
            files, metadata = companions.restore(store, revision, verify_blobs=False)
        shutil.rmtree(base / "store/store")
        local = base / "local"
        local.mkdir()
        songs_tree(local, player_commit="b" * 40)
        with patch.dict(os.environ, MOENOTES_LAZY_STORE="1", MOENOTES_LAZY_ROOT=str(base / "store")), \
                patch.object(store_cache, "ensure_blobs", side_effect=AssertionError("unexpected history request")):
            updated = companions.stage_incremental(store, local, revision)
            new_files, new_meta = companions.restore(store, updated, verify_blobs=False)
        self.assertEqual(new_meta["songs"]["player_commit"], "b" * 40)
        self.assertEqual(new_meta["counts"], metadata["counts"])
        for name in ("stories.json", "recognition/current.json", "stories/1.json"):
            self.assertEqual(new_files[name], files[name])

    def test_sparse_recognition_rebuild_carries_story_without_reading_story_manifests(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_root = base / "store"
        store = LocalStore(store_root)
        previous = base / "previous"
        previous.mkdir()
        merge_story_trees(previous, [(1, "m1", "001", "first")], jp=False)
        songs_tree(previous, player_commit="a" * 40)
        pins, _ = recognition_tree(
            previous, mutate_models=lambda models, _pins: models.__setitem__("source", "old-source"))
        with synthetic_pins(pins):
            revision = companions.stage(store, previous)
            files, metadata = companions.restore(store, revision, verify_blobs=False)
        old_pointer = json.loads((previous / "recognition/current.json").read_bytes())
        old_bundle_path = f"assets/{old_pointer['bundle']['sha256']}.json"
        old_bundle = json.loads((previous / old_bundle_path).read_bytes())
        old_recognition_only = old_bundle["files"]["models/manifest.json"]["path"]
        old_recognition_names = {"recognition/current.json", old_bundle_path,
                                 *(record["path"] for record in old_bundle["files"].values())}
        self.assertIn(old_recognition_only, old_recognition_names)

        # Simulate a metadata-only runner: keep checkpoint manifests, drop every store body.
        blobs = {path.relative_to(store_root).as_posix(): path.read_bytes()
                 for path in (store_root / "store").rglob("*") if path.is_file()}
        shutil.rmtree(store_root / "store")

        local = base / "local"
        local.mkdir()
        songs_tree(local, player_commit="b" * 40)
        with synthetic_pins(pins):
            recognition_tree(local)
            new_pointer = json.loads((local / "recognition/current.json").read_bytes())
            new_bundle_path = f"assets/{new_pointer['bundle']['sha256']}.json"
            self.assertNotEqual(new_bundle_path, old_bundle_path)
            local_hashes = {path.relative_to(local).as_posix(): digest(path.read_bytes())
                            for path in local.rglob("*") if path.is_file()}
            self.assertNotIn(old_recognition_only, local_hashes)
            allowed = {
                companions.blob_key(files["recognition/current.json"]): "recognition/current.json",
                companions.blob_key(old_pointer["bundle"]["sha256"]): old_bundle_path,
            }
            requests = []

            def restore(root, keys, group, *, public_urls=None):
                keys = list(keys)
                requests.append((keys, dict(public_urls or {})))
                for key in keys:
                    if key not in allowed:
                        raise AssertionError(f"unexpected historical story request: {key}")
                    write(root, key, blobs[key])

            with patch.dict(os.environ, MOENOTES_LAZY_STORE="1", MOENOTES_LAZY_ROOT=str(store_root)), \
                    patch.object(store_cache, "ensure_blobs", restore):
                updated = companions.stage_incremental(store, local, revision)
                new_files, new_meta = companions.restore(store, updated, verify_blobs=False)
        # Only the pointer and bundle JSON are read; no stories.json/models.json/stories/*.json.
        self.assertEqual(len(requests), 2)
        requested = [key for keys, _ in requests for key in keys]
        self.assertEqual(set(requested), set(allowed))
        for keys, public_urls in requests:
            for key in keys:
                self.assertEqual(public_urls.get(key), allowed[key])
        # Local recognition replaces the old one cleanly without residual old bundle assets.
        self.assertEqual(new_files["recognition/current.json"], local_hashes["recognition/current.json"])
        self.assertIn(new_bundle_path, new_files)
        self.assertNotIn(old_bundle_path, new_files)
        self.assertNotIn(old_recognition_only, new_files)
        self.assertEqual(new_meta["counts"]["stories"], metadata["counts"]["stories"])
        self.assertEqual(new_meta["counts"]["models"], metadata["counts"]["models"])
        self.assertEqual(new_meta["families"], ["recognition", "songs", "story_site"])
        self.assertTrue(set(local_hashes) <= set(new_files))
        for name, sha in local_hashes.items():
            self.assertEqual(new_files[name], sha)
        # Every previous story closure file is retained by SHA-256 reference.
        story_files = {name: sha for name, sha in files.items()
                       if name not in old_recognition_names
                       and name not in companions._SONG_FILES
                       and not name.startswith(("songs/", "slidepuzzle/", "game-ui/"))
                       and name != "build.json"}
        self.assertTrue(story_files)
        for name, sha in story_files.items():
            self.assertEqual(new_files.get(name), sha)

    def test_skip_stories_preserves_previous_story_site_while_updating_songs_and_recognition(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store_root = base / "store"
        store = LocalStore(store_root)
        previous = base / "previous"
        previous.mkdir()
        merge_story_trees(previous, [(1, "m1", "001", "first")], jp=False)
        songs_tree(previous, player_commit="a" * 40)
        pins, _ = recognition_tree(previous)
        with synthetic_pins(pins):
            revision1 = companions.stage(store, previous)
            files1, metadata1 = companions.restore(store, revision1)
        for name, sha in files1.items():
            if name.startswith("assets/") and not name.endswith((".json", ".json.gz")):
                path = store_root / companions.blob_key(sha)
                if path.exists():
                    path.unlink()

        local = base / "local"
        local.mkdir()
        songs_tree(local, player_commit="b" * 40)
        recognition_tree(local)
        with synthetic_pins(pins):
            revision2 = companions.stage_incremental(store, local, revision1)
            files2, metadata2 = companions.restore(store, revision2, verify_blobs=False)
        self.assertEqual(metadata2["counts"]["stories"], metadata1["counts"]["stories"])
        self.assertEqual(files2["stories/1.json"], files1["stories/1.json"])
        self.assertTrue(files2["songs/index.html"] == files1["songs/index.html"])
        self.assertEqual(metadata2["songs"]["player_commit"], "b" * 40)
        self.assertIn("story_site", metadata2["families"])
        self.assertIn("songs", metadata2["families"])
        self.assertIn("recognition", metadata2["families"])


class IncrementalStoryBuildFunctionTests(unittest.TestCase):
    def test_build_incremental_stories_skips_published_ids_and_merges_new_output(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LocalStore(base / "store")
        previous = base / "previous"
        previous.mkdir()
        merge_story_trees(previous, [(1, "m1", "001", "first"), (2, "m2", "002", "second")])
        songs_tree(previous)
        pins, _ = recognition_tree(previous)
        with synthetic_pins(pins):
            revision1 = companions.stage(store, previous)

        player_source = base / "player-source"
        write(player_source, "examples/live2d/index.html", b"live2d")
        write(player_source, "examples/story-list/index.html", b"story")
        for name in sorted(companions._SONG_FILES):
            write(player_source, name.replace("songs/", "examples/songs/", 1),
                  synthetic_songs_js() if name == "songs/songs.js" else b"// song")
        for bundle in companions._PLAYER_BUNDLES:
            write(player_source, "dist/" + bundle, bundle.encode())

        story_output = base / "story-output"
        story_output.mkdir()
        merge_story_trees(story_output, [(3, "m3", "003", "third")])
        recognition = base / "recognition"
        recognition_tree(recognition)
        commit = "a" * 40
        calls = []

        class FakeSource:
            def build_stories(self, **kwargs):
                calls.append(kwargs)
                return {"path": str(story_output), "story_count": 2, "story_models": 2,
                        "story_ids": [3], "story_deferred": []}

        from updater import production_player
        with patch("subprocess.run") as run, synthetic_pins(pins):
            run.return_value = type("Result", (), {"stdout": commit})()
            revision2, report = production_player._build_incremental_stories(
                FakeSource(), store, None, player_source, commit, revision1,
                [recognition], None, 20)
            files, metadata = companions.restore(store, revision2, verify_blobs=False)
        self.assertEqual(calls, [{"story_ids": None, "story_skip_ids": [1, 2], "story_batch_limit": 20}])
        self.assertEqual(report["story_ids"], [3])
        self.assertEqual(metadata["counts"]["stories"], 6)
        self.assertIn("stories/3.json", files)
        self.assertIn("jp/stories/3.json", files)
        self.assertIn("stories/1.json", files)


class WorkflowAndSourceTests(unittest.TestCase):
    def test_workflow_inputs_are_opt_in_and_bash_syntax_is_valid(self):
        workflow = Path(".github/workflows/release-assets.yml")
        doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        triggers = doc.get("on", doc.get(True))
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["include_stories"]["default"], False)
        self.assertEqual(inputs["story_batch_limit"]["default"], "20")
        script = None
        for step in doc["jobs"]["release"]["steps"]:
            if "run" in step:
                if "prepare_masterdata" in step["run"]:
                    self.assertIn("--include-stories", step["run"])
                if "--story-batch-limit" in step["run"]:
                    script = step["run"]
        self.assertIsNotNone(script)
        try:
            result = subprocess.run(["bash", "-n"], input=script.encode("utf-8"),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.skipTest("bash is unavailable")
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_source_build_stories_serializes_snake_case_request(self):
        class Process:
            def __init__(self):
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(json.dumps({
                    "story_count": 0, "story_models": 0, "path": None,
                    "story_ids": [], "story_deferred": [7],
                }) + "\n")

        process = Process()
        result = AssetSource(process).build_stories(story_ids=[2, 1], story_skip_ids=[3],
                                                    story_batch_limit=20)
        request = json.loads(process.stdin.getvalue())
        self.assertEqual(request["action"], "player")
        self.assertTrue(request["stories_only"])
        self.assertEqual(request["story_ids"], [2, 1])
        self.assertEqual(request["story_skip_ids"], [3])
        self.assertEqual(request["story_batch_limit"], 20)
        self.assertEqual(result["story_deferred"], [7])

    def test_jp_manifest_refs_reads_prefixed_resource_descriptors(self):
        from updater.production_player import _manifest_refs

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        jp_assets = root / "jp" / "assets"
        jp_assets.mkdir(parents=True)
        descriptor_asset = "assets/" + ("a" * 64) + ".json"
        artifact_asset = "assets/" + ("b" * 64) + ".png"
        (root / "jp" / descriptor_asset).write_text(
            json.dumps({"artifacts": [{"asset": artifact_asset}]}), encoding="utf-8"
        )
        manifest_rel = "jp/stories/10000.json"
        (root / manifest_rel).parent.mkdir(parents=True, exist_ok=True)
        (root / manifest_rel).write_text(
            json.dumps({
                "files": {
                    "resources/stage/test.json": {"asset": descriptor_asset, "size": 10},
                },
                "languages": {},
            }),
            encoding="utf-8",
        )
        assets = set()
        _manifest_refs(root, manifest_rel, assets, prefix="jp/")
        self.assertEqual(assets, {descriptor_asset, artifact_asset})


if __name__ == "__main__":
    unittest.main()
