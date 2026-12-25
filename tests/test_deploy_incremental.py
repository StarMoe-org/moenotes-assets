"""Tests for deploy/remote.py publish-delta short path and permission syncing."""
import argparse
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy import remote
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

    def test_unchanged_delta_short_circuits_and_byte_changes_rebuild(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        index = json.dumps({"format": "moenotes.site/1", "files": {"zh-Hans/Image/a.png": "e" * 64}}).encode()
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])

        staging = self.stage(root, "2" * 32, build, links, index)
        with patch.object(remote, "_assemble_links", side_effect=AssertionError("assemble must be skipped")):
            second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertFalse(second["published"])
        self.assertTrue(second["unchanged"])
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(second["generation"], first["generation"])
        self.assertEqual(second["linked_files"], 0)
        self.assertEqual(second["removed"], [])
        self.assertFalse(staging.exists())

        staging = self.stage(root, "3" * 32, build + b"\n", links, index)
        wrapped = remote._assemble_links
        with patch.object(remote, "_assemble_links", wraps=wrapped) as assemble:
            third = remote.publish_delta(self.args(root, store_cache, "3" * 32))
        self.assertTrue(third["published"])
        self.assertEqual(third["generation"], first["generation"] + 1)
        self.assertEqual(assemble.call_count, 1)
        self.assertFalse(staging.exists())

        staging = self.stage(root, "4" * 32, build + b"\n", links, index + b" ")
        with patch.object(remote, "_assemble_links", wraps=wrapped) as assemble:
            fourth = remote.publish_delta(self.args(root, store_cache, "4" * 32))
        self.assertTrue(fourth["published"])
        self.assertEqual(fourth["generation"], third["generation"] + 1)
        self.assertEqual(assemble.call_count, 1)
        self.assertFalse(staging.exists())


    def test_slim_index_without_files_short_circuits_and_still_checks_counts_and_nonlinks(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, store_cache, rel_blob = self.make_server(base)
        links = {"versions/v1/zh-Hans/Image/a.png": rel_blob}
        slim_index = json.dumps({"format": "moenotes.site/1", "root": "a" * 64, "music": {}, "servers": {}}).encode()
        build = b'{"format":"moenotes.site/1","siteRoot":"versions/v1"}'

        self.stage(root, "1" * 32, build, links, slim_index)
        first = remote.publish_delta(self.args(root, store_cache, "1" * 32))
        self.assertTrue(first["published"])

        self.stage(root, "2" * 32, build, links, slim_index)
        with patch.object(remote, "_assemble_links", side_effect=AssertionError("assemble must be skipped")):
            second = remote.publish_delta(self.args(root, store_cache, "2" * 32))
        self.assertTrue(second.get("unchanged"))
        self.assertFalse(second["published"])

        # Direct _unchanged_delta checks: slim index allows absent files map, but file_count and non-link bytes still bind.
        current = remote.read_current(root)
        for label, changed_links, index_payload in (
            ("extra link breaks file_count", {**links, "versions/v1/zh-Hans/Image/b.png": rel_blob}, slim_index),
            ("legacy files key mismatch still rejected", links,
             json.dumps({"format": "moenotes.site/1", "files": {"zh-Hans/Image/a.png": "e" * 64}}).encode()),
        ):
            staging = self.stage(root, "3" * 32, build, changed_links, index_payload)
            _, staged_files = remote._tree(staging)
            with self.subTest(label=label):
                self.assertFalse(remote._unchanged_delta(
                    root, staging, current,
                    {"format": "moenotes.site-links/1", "links": changed_links},
                    build, staged_files))
            shutil.rmtree(staging)

        # A non-link byte change defeats the slim-index short path too.
        changed_index = slim_index + b" "
        staging = self.stage(root, "4" * 32, build, links, changed_index)
        _, staged_files = remote._tree(staging)
        self.assertFalse(remote._unchanged_delta(
            root, staging, current, {"format": "moenotes.site-links/1", "links": links}, build, staged_files))
        shutil.rmtree(staging)


class SetTreePermissionTests(unittest.TestCase):
    def test_skips_matching_mode_and_fixes_wrong_mode_and_owner(self):
        import stat as stat_module
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = base / "tree"
        root.mkdir()
        file_ok = write(root, "ok.bin", b"ok")
        file_new = write(root, "new.bin", b"new")
        dir_ok = root / "sub"
        dir_ok.mkdir()
        real_root_stat = root.lstat()
        real_ok_stat = file_ok.lstat()
        real_new_stat = file_new.lstat()
        real_dir_stat = dir_ok.lstat()
        modes = {
            root.resolve(): stat_module.S_IFDIR | 0o550,
            file_ok.resolve(): stat_module.S_IFREG | 0o440,
            file_new.resolve(): stat_module.S_IFREG | 0o660,
            dir_ok.resolve(): stat_module.S_IFDIR | 0o550,
        }
        real_lstat = Path.lstat
        objects = {root.resolve(): real_root_stat, file_ok.resolve(): real_ok_stat,
                   file_new.resolve(): real_new_stat, dir_ok.resolve(): real_dir_stat}

        def fake_lstat(path):
            resolved = Path(path).resolve()
            real = real_lstat(Path(path))
            mode = modes.get(resolved, real.st_mode)
            return SimpleNamespace(st_mode=mode, st_uid=real.st_uid, st_gid=real.st_gid, st_nlink=real.st_nlink)

        chmod_calls = []
        original_chmod = Path.chmod

        def tracked_chmod(path, mode, *args, **kwargs):
            chmod_calls.append((Path(path).resolve(), mode))
            return original_chmod(path, mode, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat), patch.object(Path, "chmod", tracked_chmod):
            remote._set_tree(root, frozen=True, owner=None, group=None, serve_group=None)
        self.assertEqual([item[0] for item in chmod_calls], [file_new.resolve()])
        self.assertEqual(chmod_calls[0][1], 0o440)

        # Wrong owner/group triggers chown; matching owner/group does not.
        chown_calls = []
        file_ok_stat = SimpleNamespace(st_mode=stat_module.S_IFREG | 0o440, st_uid=1000, st_gid=1000, st_nlink=1)
        file_new_stat = SimpleNamespace(st_mode=stat_module.S_IFREG | 0o440, st_uid=0, st_gid=1000, st_nlink=1)
        root_stat = SimpleNamespace(st_mode=stat_module.S_IFDIR | 0o550, st_uid=0, st_gid=1000, st_nlink=1)
        dir_stat = SimpleNamespace(st_mode=stat_module.S_IFDIR | 0o550, st_uid=0, st_gid=1000, st_nlink=1)

        def lstat_for_owner(path):
            resolved = Path(path).resolve()
            if resolved == root.resolve():
                return root_stat
            if resolved == file_ok.resolve():
                return file_ok_stat
            if resolved == file_new.resolve():
                return file_new_stat
            return dir_stat

        def fake_chown(path, uid, gid):
            chown_calls.append((Path(path).resolve(), uid, gid))

        existing_identities = remote._identities
        with patch.object(Path, "lstat", lstat_for_owner), \
                patch.object(Path, "chmod", tracked_chmod), \
                patch.object(remote.os, "chown", fake_chown, create=True), \
                patch.object(remote.os, "geteuid", return_value=0, create=True), \
                patch.object(remote, "_identities", return_value=(1000, 1000, None)):
            remote._set_tree(root, frozen=True, owner="u", group="g", serve_group=None)
        # frozen targets uid=0, gid=1000; only file_ok has a mismatched uid.
        self.assertEqual(chown_calls, [(file_ok.resolve(), 0, 1000)])




if __name__ == "__main__":
    unittest.main()
