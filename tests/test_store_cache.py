"""Synthetic tests for deploy.store_cache recognition thumbnail file lists."""
import argparse
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import store_cache
from updater.publication import digest


def write(root, name, data):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_assets_store(root, entries):
    version = json.dumps({"format": "moenotes.assets/1", "languages": {"zh-cn": {"entries": entries}}},
                         sort_keys=True, separators=(",", ":")).encode()
    revision = digest(version)
    write(root, f"published/assets/versions/{revision}.json", version)
    write(root, "published/assets/current.json", json.dumps({"revision": revision}).encode())
    return revision


class StoreCacheRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store"
        self.root.mkdir()

    def blob_ref(self, data):
        return {"sha256": digest(data), "bytes": len(data), "media_type": "image/webp"}

    def test_collect_recognition_blobs_only_reads_exact_card_thumbnails(self):
        member = b"member-square"
        snap = b"snap-thumb"
        other = b"member-full"
        entries = {
            "MemberCard/1/member_thumbnail": {"converter": "image", "files": {
                "square.webp": self.blob_ref(member), "square.png": {
                    "sha256": digest(b"png"), "bytes": 3, "media_type": "image/png"}}},
            "SupportCard/1/snap_thumbnail": {"converter": "image", "files": {
                "snap_thumbnail.webp": self.blob_ref(snap)}},
            "MemberCard/1/member_full": {"converter": "image", "files": {
                "member_full.webp": self.blob_ref(other)}},
            "Image/Background/bg": {"converter": "image", "files": {"bg.webp": self.blob_ref(b"bg")}},
        }
        make_assets_store(self.root, entries)
        expected = sorted([f"store/{digest(member)[:2]}/{digest(member)}.webp",
                           f"store/{digest(snap)[:2]}/{digest(snap)}.webp"])
        self.assertEqual(store_cache._collect_recognition_blobs(self.root), expected)
        # An already present blob is not requested again.
        present = self.root / expected[0]
        present.parent.mkdir(parents=True, exist_ok=True)
        present.write_bytes(member)
        self.assertEqual(store_cache._collect_recognition_blobs(self.root), [expected[1]])

    def test_collect_recognition_blobs_rejects_corrupt_pointer_and_version(self):
        write(self.root, "published/assets/current.json", b'{"revision":"bad"}')
        with self.assertRaises(RuntimeError):
            store_cache._collect_recognition_blobs(self.root)
        revision = make_assets_store(self.root, {})
        version = self.root / "published/assets/versions" / f"{revision}.json"
        version.write_bytes(version.read_bytes() + b" ")
        with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
            store_cache._collect_recognition_blobs(self.root)

    def test_pull_meta_include_recognition_thumbs_uses_exact_files_from(self):
        member = b"member-square"
        snap = b"snap-thumb"
        make_assets_store(self.root, {
            "MemberCard/1/member_thumbnail": {"converter": "image", "files": {"square.webp": self.blob_ref(member)}},
            "SupportCard/1/snap_thumbnail": {"converter": "image", "files": {"snap_thumbnail.webp": self.blob_ref(snap)}},
            "MemberCard/1/member_full": {"converter": "image", "files": {"member_full.webp": self.blob_ref(b"other")}},
        })
        expected = sorted([f"store/{digest(member)[:2]}/{digest(member)}.webp",
                           f"store/{digest(snap)[:2]}/{digest(snap)}.webp"])
        commands, file_lists = [], []

        def fake_run(command):
            commands.append(command)
            for item in command:
                if item.startswith("--files-from="):
                    path = Path(item.split("=", 1)[1])
                    file_lists.append(path.read_text(encoding="utf-8").splitlines())

        def args(include):
            return argparse.Namespace(command="pull-meta", store=self.root, host="example.test",
                                      user="moenotes-assets-deploy", port=22,
                                      identity=Path("identity"), known_hosts=Path("known_hosts"),
                                      include_recognition_thumbs=include)

        with patch.object(store_cache, "_run", fake_run):
            store_cache.pull_meta(args(False))
        self.assertEqual(len(commands), 1)
        self.assertFalse(any("--files-from=" in item for item in commands[0]))

        commands.clear()
        file_lists.clear()
        with patch.object(store_cache, "_run", fake_run):
            store_cache.pull_meta(args(True))
        self.assertEqual(len(commands), 2)
        self.assertEqual(file_lists, [expected])
        self.assertTrue(any(item.startswith("--files-from=") for item in commands[1]))

    def test_collect_meta_blobs_includes_deck_state_checkpoints(self):
        deck_payload = b'{"charts":[]}'
        deck_sha = digest(deck_payload)
        write(self.root, f"state/deck/{'a' * 64}.json", json.dumps({
            "record": {
                "identity": "a" * 64,
                "file": {"sha256": deck_sha, "bytes": len(deck_payload), "media_type": "application/json"},
            },
            "sha256": "b" * 64,
        }).encode())
        expected = f"store/{deck_sha[:2]}/{deck_sha}.json"
        self.assertEqual(store_cache._collect_meta_blobs(self.root), [expected])
        write(self.root, expected, deck_payload)
        self.assertEqual(store_cache._collect_meta_blobs(self.root), [])

    def test_push_syncs_player_fingerprint_in_phase_two_without_ignore_existing(self):
        write(self.root, "state/player-build-fingerprint.json", b'{"format":"moenotes.player-fingerprint/1"}')
        write(self.root, "published/root/current.json", b'{"revision":"' + b"a" * 64 + b'"}')
        commands = []
        args = argparse.Namespace(command="push", store=self.root, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"))
        with patch.dict("os.environ", {"MOENOTES_STORE_CACHE_NO_ARCHIVE": "1"}), \
             patch.object(store_cache, "_run", commands.append):
            store_cache.push(args)
        self.assertEqual(len(commands), 3)
        self.assertIn("--ignore-existing", commands[0])
        self.assertIn("--exclude=state/player-build-fingerprint.json", commands[0])
        self.assertNotIn("--ignore-existing", commands[1])
        self.assertIn("--checksum", commands[1])
        self.assertIn("--include=player-build-fingerprint.json", commands[1])
        self.assertIn("--exclude=*", commands[1])
        self.assertTrue(commands[1][-1].endswith(":state/"))
        self.assertNotIn("--ignore-existing", commands[2])
        self.assertIn("--checksum", commands[2])

    def test_push_and_pull_meta_roundtrip_via_state_archive_without_walking_loose_state(self):
        sha = "c" * 64
        record = {"identity": sha, "key": "demo"}
        payload = json.dumps({"record": record, "sha256": digest(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())}).encode()
        write(self.root, f"state/asset/{sha}.json", payload)
        write(self.root, "state/player-build-fingerprint.json", b'{"format":"moenotes.player-fingerprint/1"}')
        root_doc = b'{"format":"moenotes.root/1","collections":{}}'
        root_sha = digest(root_doc)
        write(self.root, f"published/root/versions/{root_sha}.json", root_doc)
        write(self.root, "published/root/current.json", json.dumps({"revision": root_sha}).encode())

        remote_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "remote"
        remote_dir.mkdir()

        remote_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "remote"
        remote_dir.mkdir()

        def sync_push(src: Path, dst_rel: str):
            target = remote_dir / dst_rel.lstrip("./")
            if src.is_dir():
                for item in src.rglob("*"):
                    if item.is_file():
                        t = target / item.relative_to(src)
                        t.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(item, t)
            elif src.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, target)

        def local_push(command):
            src = Path(command[-2])
            dst_rel = command[-1].split(":", 1)[1]
            sync_push(src, dst_rel)

        push_args = argparse.Namespace(command="push", store=self.root, host="example.test",
                                       user="moenotes-assets-deploy", port=22,
                                       identity=Path("identity"), known_hosts=Path("known_hosts"))
        with patch.object(store_cache, "_run", local_push),              patch.object(store_cache, "_rsync_file_run", lambda cmd: False):
            store_cache.push(push_args)

        self.assertTrue((remote_dir / "metadata" / "state-archive.tar.gz").is_file())
        self.assertTrue((remote_dir / "metadata" / "state-archive.json").is_file())

        dest_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "dest-store"

        def local_pull(command):
            src_rel = command[-2].split(":", 1)[1]
            dst = Path(command[-1])
            src_path = remote_dir / src_rel.lstrip("./")
            if not src_path.exists():
                return
            if src_path.is_dir():
                for item in src_path.rglob("*"):
                    if item.is_file():
                        t = dst / item.relative_to(src_path)
                        t.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(item, t)
            else:
                target = (dst / src_path.name) if dst.exists() and dst.is_dir() else dst
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_path, target)

        def fake_rsync_file(cmd):
            local_pull(cmd)
            # for single-file pull to non-existing target, ensure filename matches
            target = Path(cmd[-1])
            src_rel = cmd[-2].split(":", 1)[1]
            return (remote_dir / src_rel.lstrip("./")).is_file()

        pull_args = argparse.Namespace(command="pull-meta", store=dest_root, host="example.test",
                                       user="moenotes-assets-deploy", port=22,
                                       identity=Path("identity"), known_hosts=Path("known_hosts"),
                                       include_recognition_thumbs=False)
        with patch.object(store_cache, "_run", local_pull),              patch.object(store_cache, "_rsync_file_run", fake_rsync_file):
            store_cache.pull_meta(pull_args)

        restored = (dest_root / "state" / "asset" / f"{sha}.json").read_bytes()
        self.assertEqual(json.loads(restored)["record"], record)
        self.assertTrue((dest_root / "state" / "player-build-fingerprint.json").is_file())

    def test_companion_metadata_selection_keeps_jp_story_indexes_over_size_limit(self):
        self.assertTrue(store_cache._companion_metadata_selected("jp/stories.json", 5_000_000))
        self.assertTrue(store_cache._companion_metadata_selected("jp/models.json", 5_000_000))
        self.assertTrue(store_cache._companion_metadata_selected("jp/stories/10000.json", 5_000_000))
        self.assertFalse(store_cache._companion_metadata_selected("jp/assets/" + "a" * 64 + ".m4a", 10_000))
        self.assertFalse(store_cache._companion_metadata_selected("jp/assets/" + "a" * 64 + ".json", 5_000_000))


if __name__ == "__main__":
    unittest.main()
