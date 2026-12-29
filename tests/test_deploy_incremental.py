"""Tests for deploy/remote.py publish-delta short path and permission syncing."""
import argparse
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy import remote
from deploy.protocol import read_current
from updater.publication import digest


def write(root: Path, relative: str, data: bytes):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class PublishDeltaShortPathTests(unittest.TestCase):
    def make_server(self, base: Path):
        root = base / "remote"
        store_cache = root / "store-cache"
        payload = b"png-bytes"
        sha = digest(payload)
        rel_blob = f"store/{sha[:2]}/{sha}.png"
        write(store_cache, rel_blob, payload)
        return root, store_cache, rel_blob

    def stage(self, root: Path, staging_id: str, build: bytes, links: dict, index: bytes):
        staging = root / "incoming" / staging_id
        staging.mkdir(parents=True)
        (staging / "build.json").write_bytes(build)
        (staging / "links.json").write_text(json.dumps({"format": "moenotes.site-links/1", "links": links}),
                                            encoding="utf-8")
        write(staging, "versions/v1/index.json", index)
        return staging

    def args(self, root: Path, store_cache: Path, staging_id: str):
        return argparse.Namespace(
            command="publish-delta", revision=staging_id, root=root, store_cache=store_cache,
            source="test", keep=3, max_files=1000, max_bytes=1 << 20,
            upload_owner=None, upload_group=None, serve_group=None)

    def test_unchanged_delta_is_idempotent_and_byte_changes_update_in_place(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        index = json.dumps({"format": "moenotes.site/1", "files": {"zh-Hans/Image/a.png": "e" * 64}}).encode()
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])
        self.assertEqual(first["generation"], 1)
        self.assertTrue((root / "current" / "zh-Hans" / "Image" / "a.png").is_file())
        self.assertFalse((root / "versions").exists())

        # Identical re-publish is a no-op and does not bump generation.
        staging = self.stage(root, "2" * 32, build, links, index)
        second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertFalse(second["published"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["generation"], first["generation"])
        self.assertFalse(staging.exists())

        # Changing metadata updates in place and bumps generation without creating version dirs.
        self.stage(root, "3" * 32, build, links, index + b" ")
        third = remote.publish_delta(self.args(root, store_cache, "3" * 32))
        self.assertTrue(third["published"])
        self.assertEqual(third["generation"], 2)
        self.assertFalse((root / "versions").exists())
        self.assertEqual((root / "current" / "index.json").read_bytes(), index + b" ")

    def test_companions_build_json_is_preserved_and_outer_marker_is_root_site_build(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        companion = b'{"format":"moenotes.player-build/1"}'
        companion_sha = digest(companion)
        rel_companion = f"store/{companion_sha[:2]}/{companion_sha}.json"
        write(store_cache, rel_companion, companion)
        links = {
            "versions/v1/build.json": rel_companion,
            "versions/v1/zh-Hans/Image/a.png": rel_blob,
        }
        index = b'{"format":"moenotes.site/1"}'
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])
        current_build = root / "current" / "build.json"
        self.assertEqual(current_build.read_bytes(), companion)
        self.assertEqual(current_build.stat().st_ino, (store_cache / rel_companion).stat().st_ino)
        self.assertEqual((root / "site-build.json").read_bytes(), build)

        self.stage(root, "2" * 32, build, links, index)
        second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertFalse(second["published"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(current_build.read_bytes(), companion)
        self.assertEqual(current_build.stat().st_ino, (store_cache / rel_companion).stat().st_ino)
        self.assertEqual((root / "site-build.json").read_bytes(), build)

    def test_publish_state_lives_at_root_and_legacy_state_is_migrated(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        index = b'{"format":"moenotes.site/1"}'
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])
        state_path = root / ".publish-state.json"
        legacy_path = root / "current" / ".publish-state.json"
        self.assertTrue(state_path.is_file())
        self.assertFalse(legacy_path.exists())
        self.assertIn("fingerprint", json.loads(state_path.read_bytes()))

        state_path.replace(legacy_path)
        self.assertFalse(state_path.exists())
        self.assertTrue(legacy_path.is_file())

        self.stage(root, "2" * 32, build, links, index)
        second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertFalse(second["published"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["generation"], first["generation"])
        self.assertTrue(state_path.is_file())
        self.assertFalse(legacy_path.exists())

    def test_fast_path_unchanged_does_not_stat_store_cache_or_rewrite_state(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        index = b'{"format":"moenotes.site/1"}'
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])
        state_path = root / ".publish-state.json"
        state_before = state_path.stat()

        self.stage(root, "2" * 32, build, links, index)
        lstat_paths = []
        real_lstat = os.lstat

        def tracking_lstat(path, *args, **kwargs):
            lstat_paths.append(Path(path))
            return real_lstat(path, *args, **kwargs)

        with patch.object(remote.os, "lstat", side_effect=tracking_lstat), \
                patch.object(remote, "_atomic_write") as atomic_write:
            second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertFalse(second["published"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["unchanged_files"], len(links))
        self.assertFalse(atomic_write.called)
        store_root = store_cache.resolve()
        for path in lstat_paths:
            self.assertFalse(path.resolve().is_relative_to(store_root),
                             f"fast path unexpectedly stat'ed store-cache blob: {path}")
        state_after = state_path.stat()
        self.assertEqual(state_after.st_ino, state_before.st_ino)
        self.assertEqual(state_after.st_mtime_ns, state_before.st_mtime_ns)

    def test_retry_after_state_commit_and_force_missing_link_repair(self):
        root, store, blob = self.make_server(Path(self.enterContext(tempfile.TemporaryDirectory())))
        build = b'{"siteRoot":"versions/v1"}'
        links = {"versions/v1/image.png": blob}
        self.stage(root, "1" * 32, build, links, b"one")
        remote.publish_delta(self.args(root, store, "1" * 32))
        self.stage(root, "2" * 32, build, links, b"two")
        args = self.args(root, store, "2" * 32)
        write_atomic = remote._atomic_write

        def interrupt(path, data):
            if path.name == "current.json":
                raise OSError("interrupted")
            write_atomic(path, data)

        with patch.object(remote, "_atomic_write", side_effect=interrupt), self.assertRaises(OSError):
            remote.publish_delta(args)
        self.assertTrue(remote.status(args)["pending"])
        self.assertEqual(remote.publish_delta(args)["generation"], 2)
        self.assertFalse((root / ".publish-pending.json").exists())
        args.revision = read_current(root)["revision"]
        self.assertTrue(remote.check_delta(args)["unchanged"])
        target = root / "current/image.png"
        target.unlink()
        self.stage(root, args.revision, build, links, b"two")
        args.command = "repair-delta"
        self.assertEqual(remote.publish_delta(args)["linked_files"], 1)
        self.assertTrue(target.samefile(store / blob))

    def test_current_pointer_manifest_and_totals_match_live_files(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        payload2 = b"abc"
        payload2_sha = digest(payload2)
        rel_blob2 = f"store/{payload2_sha[:2]}/{payload2_sha}.json"
        write(store_cache, rel_blob2, payload2)
        links = {
            "versions/v1/zh-Hans/Image/a.png": rel_blob,
            "versions/v1/zh-Hant/Image/a.png": rel_blob,
            "versions/v1/build.json": rel_blob2,
        }
        index = b'{"format":"moenotes.site/1","files":{}}'
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        remote.publish_delta(self.args(root, store_cache, "1" * 32))
        pointer = read_current(root)
        self.assertEqual(pointer["manifest_path"], "current/index.json")
        manifest_file = root / pointer["manifest_path"]
        self.assertEqual(manifest_file.read_bytes(), index)
        self.assertEqual(pointer["manifest_sha256"], digest(manifest_file.read_bytes()))
        expected_total = len(b"png-bytes") * 2 + len(payload2) + len(index)
        self.assertEqual(pointer["total_bytes"], expected_total)

    def test_current_pointer_uses_site_build_manifest_without_index(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'
        staging = root / "incoming" / ("1" * 32)
        staging.mkdir(parents=True)
        (staging / "build.json").write_bytes(build)
        (staging / "links.json").write_text(
            json.dumps({"format": "moenotes.site-links/1", "links": links}), encoding="utf-8")

        remote.publish_delta(self.args(root, store_cache, "1" * 32))
        pointer = read_current(root)
        self.assertEqual(pointer["manifest_path"], "site-build.json")
        manifest_file = root / pointer["manifest_path"]
        self.assertEqual(manifest_file.read_bytes(), build)
        self.assertEqual(pointer["manifest_sha256"], digest(build))
        self.assertEqual(pointer["total_bytes"], len(b"png-bytes"))


class LivePermissionTests(unittest.TestCase):
    def _apply(self, directory, ids, *, mode, uid=0, gid=0, nlink=1):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = base / ("dir" if directory else "file")
        if directory:
            target.mkdir()
        else:
            target.write_bytes(b"x")
        fake = SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid, st_nlink=nlink)
        chmod_calls, chown_calls = [], []
        original_chmod = Path.chmod

        def tracked_chmod(path, value, *args, **kwargs):
            chmod_calls.append((path, value))
            return original_chmod(path, value, *args, **kwargs)

        with patch.object(Path, "lstat", return_value=fake), \
                patch.object(Path, "chmod", tracked_chmod), \
                patch.object(remote.os, "chown", lambda path, u, g: chown_calls.append((path, u, g)), create=True), \
                patch.object(remote.os, "geteuid", return_value=0, create=True):
            remote._apply_live_perm(target, directory, ids)
        return target, chmod_calls, chown_calls

    def test_shared_hardlink_keeps_upload_group_and_readable_mode(self):
        ids = (1000, 1001, 33)
        # A shared store-cache inode polluted to www-data (33) is restored to upload_group (1001), not serve_group.
        _, chmod_calls, chown_calls = self._apply(
            False, ids, mode=stat.S_IFREG | 0o600, uid=1000, gid=33, nlink=2)
        self.assertEqual([mode for _, mode in chmod_calls], [0o644])
        self.assertEqual(len(chown_calls), 1)
        self.assertEqual(chown_calls[0][1:], (1000, 1001))

    def test_shared_hardlink_with_matching_upload_owner_group_is_not_chowned(self):
        ids = (1000, 1001, 33)
        _, chmod_calls, chown_calls = self._apply(
            False, ids, mode=stat.S_IFREG | 0o644, uid=1000, gid=1001, nlink=2)
        self.assertEqual(chmod_calls, [])
        self.assertEqual(chown_calls, [])

    def test_shared_hardlink_without_upload_group_never_gets_serve_group(self):
        _, chmod_calls, chown_calls = self._apply(
            False, (1000, None, 33), mode=stat.S_IFREG | 0o644, uid=1000, gid=1001, nlink=2)
        self.assertEqual(chmod_calls, [])
        self.assertEqual(chown_calls, [])

    def test_nonlink_metadata_file_uses_serve_group_and_0644(self):
        ids = (1000, 1001, 33)
        _, chmod_calls, chown_calls = self._apply(
            False, ids, mode=stat.S_IFREG | 0o600, uid=0, gid=0, nlink=1)
        self.assertEqual([mode for _, mode in chmod_calls], [0o644])
        self.assertEqual(len(chown_calls), 1)
        self.assertEqual(chown_calls[0][1:], (1000, 33))

    def test_directory_uses_2755_and_serve_group(self):
        ids = (1000, 1001, 33)
        _, chmod_calls, chown_calls = self._apply(
            True, ids, mode=stat.S_IFDIR | 0o755, uid=0, gid=0, nlink=2)
        self.assertEqual([mode for _, mode in chmod_calls], [0o2755])
        self.assertEqual(len(chown_calls), 1)
        self.assertEqual(chown_calls[0][1:], (1000, 33))




if __name__ == "__main__":
    unittest.main()
