"""Synthetic tests for deploy.store_cache recognition thumbnail file lists."""
import argparse
import json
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


if __name__ == "__main__":
    unittest.main()
