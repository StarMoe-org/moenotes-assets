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
from updater.publication import digest, encode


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

    def test_recognition_waits_for_partial_production_and_never_fetches_missing_new_art(self):
        from deploy import prepare_recognition as rec
        key = "store/aa/" + "a" * 64 + ".webp"
        plan = [({}, key, "test")]
        write(self.root, "tmp/.prior-art.txt", b"")
        env = {"MOENOTES_LAZY_STORE": "1", "MOENOTES_ART_LANGUAGES": "zh-cn", "MOENOTES_ART_READY": ""}
        with patch.dict(os.environ, env), patch.object(rec, "_art_plan", return_value=plan), \
             patch.object(store_cache, "_pull_exact_files") as pull:
            with self.assertRaisesRegex(rec.RecognitionError, "pending"):
                rec.resolve_art([], {}, self.root)
            os.environ["MOENOTES_ART_READY"] = "zh-cn"
            with self.assertRaisesRegex(rec.RecognitionError, "newly produced"):
                rec.resolve_art([], {}, self.root)
            pull.assert_not_called()
            write(self.root, key, b"new")
            rec._require_production_complete(self.root, plan)

    def test_workflow_does_not_reprepare_languages_after_recognition(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release-assets.yml").read_text(encoding="utf-8")
        self.assertEqual(workflow.count("-m updater --scope all --language"), 1)
        self.assertEqual(workflow.count("-m updater --scope all --player-only"), 1)
        self.assertLess(workflow.index('MOENOTES_ART_READY="$INPUT_LANGUAGES"'), workflow.index("deploy.prepare_recognition"))
        self.assertLess(workflow.index("deploy.prepare_recognition"), workflow.index("--scope all --player-only"))

    def test_lazy_fetch_only_missing_distinct_keys_and_abort_on_bad_bytes(self):
        env = {"MOENOTES_LAZY_STORE": "1", "MOENOTES_LAZY_ROOT": str(self.root),
               "MOENOTES_ASSET_DEPLOY_HOST": "example.test", "MOENOTES_LAZY_HOSTS": "hosts", "MOENOTES_LAZY_KEY": "key"}
        def key(payload):
            sha = digest(payload)
            return f"store/{sha[:2]}/{sha}.webp"
        first, second, bad = (key(v) for v in (b"one", b"two", b"bad"))
        write(self.root, first, b"one")
        batches = []
        def pull(root, args, ssh, paths, **kw):
            batches.append(paths)
            for path in paths:
                write(root, path, b"two")
        with patch.dict(os.environ, env), patch.object(store_cache, "_pull_exact_files", pull):
            store_cache.ensure_blobs(self.root, [first, second, second], "music")
            store_cache.ensure_blobs(self.root, [second], "site")
            self.assertEqual(batches, [[second]])
            with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                store_cache.ensure_blobs(self.root, [bad], "test")
            with self.assertRaises(ValueError):
                store_cache.ensure_blobs(self.root, ["store/../file"], "test")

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

        with patch.object(store_cache, "_run", fake_run), patch.object(store_cache, "_rsync_file_run", return_value=False):
            store_cache.pull_meta(args(False))
        self.assertEqual(len(commands), 1)
        self.assertFalse(any("--files-from=" in item for item in commands[0]))
        for command in commands:
            self.assertEqual(command.count("--timeout=180"), 1)

        commands.clear()
        file_lists.clear()
        with patch.object(store_cache, "_run", fake_run), patch.object(store_cache, "_rsync_file_run", return_value=False):
            store_cache.pull_meta(args(True))
        self.assertEqual(len(commands), 2)
        self.assertEqual(file_lists, [expected])
        self.assertTrue(any(item.startswith("--files-from=") for item in commands[1]))
        for command in commands:
            self.assertEqual(command.count("--timeout=180"), 1)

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
        for command in commands:
            self.assertEqual(command.count("--timeout=180"), 1)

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
                if dst_rel.endswith("/") or target.is_dir():
                    target = target / src.name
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

        self.assertTrue((remote_dir / "state-archive.tar.gz").is_file())
        self.assertTrue((remote_dir / "state-archive.json").is_file())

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

    def test_ssh_cmd_sets_server_alive_options(self):
        args = argparse.Namespace(identity=Path("identity"), known_hosts=Path("known_hosts"), port=22)
        command = store_cache._ssh_cmd(args)
        self.assertIn("ConnectTimeout=30", command)
        self.assertIn("ServerAliveInterval=30", command)
        self.assertIn("ServerAliveCountMax=6", command)

    def test_with_timeout_adds_single_timeout_to_rsync_only(self):
        self.assertEqual(store_cache._with_timeout(["rsync", "-rltO", "src", "dst"]),
                         ["rsync", "--timeout=180", "-rltO", "src", "dst"])
        self.assertEqual(store_cache._with_timeout(["rsync", "--timeout=180", "-rltO", "src", "dst"]),
                         ["rsync", "--timeout=180", "-rltO", "src", "dst"])
        self.assertEqual(store_cache._with_timeout(["ssh", "host"]), ["ssh", "host"])

    def test_run_never_duplicates_timeout_and_pull_carries_transport_options(self):
        completed = store_cache.subprocess.CompletedProcess(["rsync"], 0)
        with patch.object(store_cache.subprocess, "run", return_value=completed) as run:
            store_cache._run(["rsync", "--timeout=180", "-rltO", "src", "dst"])
        self.assertEqual(run.call_args.args[0].count("--timeout=180"), 1)
        with patch.object(store_cache.subprocess, "run", return_value=completed) as run:
            store_cache._run(["rsync", "-rltO", "src", "dst"])
        self.assertEqual(run.call_args.args[0].count("--timeout=180"), 1)

        args = argparse.Namespace(command="pull", store=self.root, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"))
        commands = []
        with patch.object(store_cache, "_run", commands.append):
            store_cache.pull(args)
        self.assertEqual(len(commands), 1)
        self.assertIn("--timeout=180", commands[0])
        self.assertIn("-rltO", commands[0])
        ssh = commands[0][commands[0].index("-e") + 1]
        self.assertIn("ConnectTimeout=30", ssh)
        self.assertIn("ServerAliveInterval=30", ssh)
        self.assertIn("ServerAliveCountMax=6", ssh)

    def test_archive_errors_classify_stage_and_do_not_log_raw_stderr(self):
        for name, code, error, expected in (
            ("state-archive.json", 255, b"Permission denied", "permission-denied"),
            ("state-archive-next.tar.gz", 255, b"Connection reset", "connection-reset"),
            ("state-archive.tar.gz", 30, b"", "timeout"),
            ("state-archive.tar.gz", 23, b"No such file or directory", "missing-file"),
        ):
            result = store_cache.subprocess.CompletedProcess([], code, stderr=error + b" private-example")
            with self.subTest(name=name, error=error), patch.object(store_cache.subprocess, "run", return_value=result) as run:
                with self.assertRaises(RuntimeError) as caught:
                    store_cache._rsync_file_run(["rsync", "host:" + name, "local"])
                self.assertIn("--timeout=180", run.call_args.args[0])
                message = str(caught.exception)
                self.assertIn("archive-pointer" if name.endswith("json") else "archive-payload", message)
                self.assertIn("elapsed_s=", message)
                self.assertIn("reason=" + expected, message)
                self.assertNotIn("private-example", message)

    def test_build_state_archive_is_deterministic_across_paths_and_mtimes(self):
        write(self.root, f"state/asset/{'a' * 64}.json", b'{"identity":"' + b"a" * 64 + b'"}')
        write(self.root, "state/player-build-fingerprint.json", b'{"format":"moenotes.player-fingerprint/1"}')
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = base / "first-name.tar.gz"
        second_dir = base / "nested" / "other"
        second_dir.mkdir(parents=True)
        second = second_dir / "second-name.tar.gz"
        first_sha, first_size = store_cache._build_state_archive(self.root, first)
        for path in (self.root / "state").rglob("*"):
            if path.is_file():
                os.utime(path, (1_000_000_000, 1_000_000_000))
        second_sha, second_size = store_cache._build_state_archive(self.root, second)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual((first_sha, first_size), (second_sha, second_size))

    def test_state_member_regex_covers_updater_state_checkpoints(self):
        stages = ("asset", "unsupported", "acb", "base", "music", "score", "facts", "deck", "document",
                  "music-validation", "playeritems", "playerreceipt")
        sha = "a" * 64
        for stage in stages:
            with self.subTest(stage=stage):
                self.assertRegex(f"state/{stage}/{sha}.json", store_cache._STATE_MEMBER_RE)
        self.assertRegex("state/player-build-fingerprint.json", store_cache._STATE_MEMBER_RE)
        for bad in (f"state/unsupported/{'a' * 63}.json", f"state/unsupported/{'A' * 64}.json",
                    f"state/music_validation/{sha}.json", f"state/unsupported/sub/{sha}.json",
                    "state/unsupported/player-build-fingerprint.json", f"store/unsupported/{sha}.json",
                    "state/player-build-fingerprint.json.bak", f"state/../unsupported/{sha}.json"):
            with self.subTest(bad=bad):
                self.assertIsNone(store_cache._STATE_MEMBER_RE.match(bad))

    def test_unsupported_checkpoint_survives_state_archive_roundtrip(self):
        identity = "d" * 64
        record = {"key": "Text/unsupported", "identity": identity, "converter": "text",
                  "profile": "text-profile", "dependencies": ["e" * 64], "reason": "unsupported_input"}
        payload = encode({"record": record, "sha256": digest(encode(record))})
        write(self.root, f"state/unsupported/{identity}.json", payload)
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive = base / "state-archive.tar.gz"
        sha, size = store_cache._build_state_archive(self.root, archive)
        dest = base / "dest-store"
        dest.mkdir()
        self.assertEqual(store_cache._unpack_state_archive(dest, archive, sha, size), 1)
        self.assertEqual((dest / "state" / "unsupported" / f"{identity}.json").read_bytes(), payload)

    def test_push_state_archive_skips_unchanged_download_and_upload(self):
        write(self.root, f"state/asset/{'a' * 64}.json", b'{"identity":"' + b"a" * 64 + b'"}')
        write(self.root, "state/player-build-fingerprint.json", b'{"format":"moenotes.player-fingerprint/1"}')
        expected = Path(self.enterContext(tempfile.TemporaryDirectory())) / "expected.tar.gz"
        sha, size = store_cache._build_state_archive(self.root, expected)
        remote = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (remote / "state-archive.json").write_text(
            json.dumps({"sha256": sha, "bytes": size}) + "\n", encoding="utf-8")
        tracker = self.root / "tmp" / ".last-state-archive-sha256"
        tracker.parent.mkdir(parents=True, exist_ok=True)
        tracker.write_text(sha + "\n", encoding="utf-8")
        args = argparse.Namespace(command="push", store=self.root, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"))
        file_runs, runs = [], []

        def fake_file_run(command):
            file_runs.append(command)
            if command[-2].endswith("state-archive.json"):
                Path(command[-1]).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(remote / "state-archive.json", command[-1])
                return True
            return False

        with patch.object(store_cache, "_rsync_file_run", fake_file_run), \
             patch.object(store_cache, "_run", runs.append):
            store_cache._push_state_archive(self.root, args, "ssh")
        self.assertEqual(runs, [])
        self.assertEqual(len(file_runs), 1)
        self.assertIn("state-archive.json", file_runs[0][-2])
        self.assertEqual(tracker.read_text(encoding="utf-8").strip(), sha)

        # A changed local state uploads archive then pointer without --partial or --chmod.
        write(self.root, f"state/asset/{'b' * 64}.json", b'{"identity":"' + b"b" * 64 + b'"}')
        file_runs.clear()
        with patch.object(store_cache, "_rsync_file_run", fake_file_run), \
             patch.object(store_cache, "_run", runs.append):
            store_cache._push_state_archive(self.root, args, "ssh")
        self.assertEqual(len(runs), 2)
        arc_cmd, ptr_cmd = runs
        self.assertTrue(arc_cmd[-2].endswith("state-archive-next.tar.gz"))
        self.assertTrue(ptr_cmd[-2].endswith("state-archive.json"))
        self.assertTrue(arc_cmd[-1].endswith(":./"))
        self.assertTrue(ptr_cmd[-1].endswith(":./"))
        for command in runs:
            self.assertIn("-rltO", command)
            self.assertNotIn("--partial", command)
            self.assertNotIn("--chmod", command)
        self.assertIn("-I", arc_cmd)
        self.assertIn("-W", arc_cmd)
        self.assertNotEqual(tracker.read_text(encoding="utf-8").strip(), sha)

    def test_pull_meta_denied_published_pointer_stops_before_tracking_partial_cache(self):
        args = argparse.Namespace(store=self.root, host="example.test", user="deploy", port=22,
                                  identity=Path("key"), known_hosts=Path("hosts"))
        def partial_transfer(command, **kwargs):
            self.assertIn("--include=published/*/current.json", command)
            write(self.root, "published/root/current.json", json.dumps({"revision": "a" * 64}).encode())
            return store_cache.subprocess.CompletedProcess(command, 23, stderr=b"assets/current.json: Permission denied (13)")

        with patch.object(store_cache, "_try_pull_state_archive", return_value=True), \
             patch.object(store_cache.subprocess, "run", side_effect=partial_transfer) as run:
            with self.assertRaisesRegex(RuntimeError, "rsync failed .*exit=23"):
                store_cache.pull_meta(args)
        run.assert_called_once()
        for name in (".synced-published-versions.txt", ".synced-store-blobs.txt"):
            self.assertFalse((self.root / "tmp" / name).exists())

    def test_denied_archive_pointer_is_not_missing_or_empty(self):
        args = argparse.Namespace(store=self.root, host="example.test", user="deploy", port=22,
                                  identity=Path("key"), known_hosts=Path("hosts"))
        denied = store_cache.subprocess.CompletedProcess([], 23, stderr=b"state-archive.json: Permission denied (13)")
        with patch.dict(os.environ, {"MOENOTES_STORE_CACHE_NO_ARCHIVE": "0"}), \
             patch.object(store_cache.subprocess, "run", return_value=denied) as run:
            with self.assertRaisesRegex(RuntimeError, "state archive rsync failed .*exit=23"):
                store_cache.pull_meta(args)
        run.assert_called_once()
        self.assertTrue(run.call_args.args[0][-2].endswith("state-archive.json"))

    def test_failed_merge_never_advances_published_pointers(self):
        write(self.root, "published/root/current.json", b"{}")
        args = argparse.Namespace(store=self.root, host="example.test", user="deploy", port=22,
                                  identity=Path("key"), known_hosts=Path("hosts"))
        def fail_archive(cmd):
            if cmd[-2].endswith("state-archive.json"):
                Path(cmd[-1]).write_text(json.dumps({"sha256": "a" * 64, "bytes": 10}))
                return True
            return False
        with patch.object(store_cache, "_rsync_file_run", fail_archive), patch.object(store_cache, "_run") as run:
            with self.assertRaisesRegex(RuntimeError, "cannot merge"):
                store_cache.push(args)
            self.assertFalse(any("--include=*/current.json" in c.args[0] for c in run.call_args_list))

    def test_build_only_validates_local_site_and_exits_before_all_remote_writes(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release-assets.yml").read_text(encoding="utf-8")
        self.assertIn("BUILD_ONLY: ${{ inputs.build_only || false }}", workflow)
        before, after = workflow.split('if [ "$BUILD_ONLY" = "true" ]; then')
        branch, rest = after.split("\n          fi", 1)
        for stage in ("deploy.store_cache pull-meta", "for lang in", "updater.release"):
            self.assertIn(stage, before)
        self.assertIn("updater.site", branch)
        self.assertTrue(branch.rstrip().endswith("exit 0"))
        # The per-language push in Step 3 is guarded by BUILD_ONLY != "true"; no other push may run in build_only.
        guard_start = before.index('if [ "$BUILD_ONLY" != "true" ]; then')
        guard_end = before.index("\n              fi", guard_start)
        guarded = before[guard_start:guard_end]
        self.assertIn("deploy.store_cache push", guarded)
        unguarded = before[:guard_start] + before[guard_end:]
        self.assertNotIn("deploy.store_cache push", unguarded + branch)
        self.assertNotIn("deploy.client publish-delta", before + branch)
        self.assertIn("deploy.store_cache push", rest)
        self.assertIn("deploy.client publish-delta", rest)

    def test_release_workflow_pushes_per_language_and_after_player(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/release-assets.yml").read_text(encoding="utf-8")
        self.assertEqual(workflow.count("deploy.store_cache push"), 2)
        loop_start = workflow.index('for lang in "${LANGS[@]}"; do')
        loop_end = workflow.index("\n            done", loop_start)
        loop = workflow[loop_start:loop_end]
        self.assertEqual(loop.count("deploy.store_cache push"), 1)
        self.assertLess(loop.index('if [ "$BUILD_ONLY" != "true" ]; then'), loop.index("deploy.store_cache push"))
        last_push = workflow.rindex("deploy.store_cache push")
        self.assertGreater(last_push, workflow.index("--scope all --player-only"))
        self.assertLess(last_push, workflow.index('if [ "$SKIP_PUBLISH"'))
        self.assertIn("--force-repair", workflow)

    def test_pull_meta_pulls_only_pointer_and_active_versions(self):
        assets_doc = b'{"format":"moenotes.assets/1","languages":{}}'
        assets_rev = digest(assets_doc)
        historical_rev = "3" * 64
        root_doc = json.dumps({"format": "moenotes.root/1", "collections": {"assets": assets_rev}},
                              sort_keys=True, separators=(",", ":")).encode()
        root_rev = digest(root_doc)
        remote = Path(self.enterContext(tempfile.TemporaryDirectory())) / "remote"
        write(remote, "published/root/current.json", json.dumps({"revision": root_rev}).encode())
        write(remote, f"published/root/versions/{root_rev}.json", root_doc)
        write(remote, "published/assets/current.json", json.dumps({"revision": assets_rev}).encode())
        write(remote, f"published/assets/versions/{assets_rev}.json", assets_doc)
        write(remote, f"published/assets/versions/{historical_rev}.json", b'{"old":true}')
        commands, file_lists = [], []

        def fake_run(command):
            commands.append(command)
            files_from = [item for item in command if item.startswith("--files-from=")]
            if files_from:
                flist_path = Path(files_from[0].split("=", 1)[1])
                rels = flist_path.read_text(encoding="utf-8").splitlines()
                file_lists.append(rels)
                for rel in rels:
                    target = self.root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(remote / rel, target)
            elif "--include=published/*/current.json" in command:
                for ptr in remote.glob("published/*/current.json"):
                    target = self.root / ptr.relative_to(remote)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ptr, target)

        args = argparse.Namespace(command="pull-meta", store=self.root, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"),
                                  include_recognition_thumbs=False)
        with patch.dict("os.environ", {"MOENOTES_STORE_CACHE_NO_ARCHIVE": "1"}), \
             patch.object(store_cache, "_run", fake_run), \
             patch.object(store_cache, "_rsync_file_run", lambda cmd: False):
            store_cache.pull_meta(args)
        self.assertEqual(len(commands), 3)
        self.assertNotIn("--include=published/***", commands[0])
        self.assertIn("--include=published/", commands[0])
        self.assertIn("--include=published/*/", commands[0])
        self.assertIn("--include=published/*/current.json", commands[0])
        self.assertIn("--exclude=*", commands[0])
        self.assertEqual(file_lists, [[f"published/root/versions/{root_rev}.json"],
                                      [f"published/assets/versions/{assets_rev}.json"]])
        self.assertFalse(any(historical_rev in rel for rels in file_lists for rel in rels))
        self.assertFalse((self.root / f"published/assets/versions/{historical_rev}.json").exists())
        self.assertTrue((self.root / f"published/root/versions/{root_rev}.json").is_file())
        self.assertTrue((self.root / f"published/assets/versions/{assets_rev}.json").is_file())

    def test_push_splits_versions_before_pointers_and_skips_synced_blobs(self):
        blob1 = "store/aa/" + "a" * 64 + ".webp"
        write(self.root, blob1, b"blob-one")
        rev1 = "1" * 64
        write(self.root, f"published/assets/versions/{rev1}.json", b'{"v":1}')
        write(self.root, "published/assets/current.json", json.dumps({"revision": rev1}).encode())
        args = argparse.Namespace(command="push", store=self.root, host="example.test",
                                  user="moenotes-assets-deploy", port=22,
                                  identity=Path("identity"), known_hosts=Path("known_hosts"))

        remote_pointer = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state-archive.json"

        def pull_pointer(cmd):
            if not remote_pointer.exists():
                return False
            shutil.copyfile(remote_pointer, cmd[-1])
            return True

        def run_push():
            commands, file_lists = [], []

            def fake_run(command):
                commands.append(command)
                if command[-2].endswith("state-archive.json") and command[-1].endswith(":./"):
                    shutil.copyfile(command[-2], remote_pointer)
                for item in command:
                    if item.startswith("--files-from="):
                        path = Path(item.split("=", 1)[1])
                        file_lists.append((command, path.read_text(encoding="utf-8").splitlines()))

            with patch.object(store_cache, "_rsync_file_run", pull_pointer), \
                 patch.object(store_cache, "_run", fake_run):
                store_cache.push(args)
            return commands, file_lists

        commands, _ = run_push()
        version_index = next(i for i, c in enumerate(commands) if "--include=*/versions/*.json" in c)
        pointer_index = next(i for i, c in enumerate(commands) if "--include=*/current.json" in c)
        self.assertLess(version_index, pointer_index)
        versions_cmd = commands[version_index]
        pointer_cmd = commands[pointer_index]
        self.assertIn("-rltOz", versions_cmd)
        self.assertIn("--ignore-existing", versions_cmd)
        self.assertNotIn("--checksum", versions_cmd)
        self.assertIn("--checksum", pointer_cmd)
        self.assertNotIn("--ignore-existing", pointer_cmd)
        self.assertIn(blob1, (self.root / "tmp" / ".synced-store-blobs.txt").read_text(encoding="utf-8").splitlines())
        self.assertIn(f"published/assets/versions/{rev1}.json",
                      (self.root / "tmp" / ".synced-published-versions.txt").read_text(encoding="utf-8").splitlines())

        # Repeat push: no full store walk, no version push, only pointer + archive commands.
        commands2, file_lists2 = run_push()
        self.assertFalse(any("--exclude=published/" in c for c in commands2))
        self.assertFalse(any("--include=*/versions/*.json" in c for c in commands2))
        self.assertFalse(file_lists2)
        self.assertTrue(any("--include=*/current.json" in c for c in commands2))

        # New blob and new version: push only the newly added entries via --files-from.
        blob2 = "store/bb/" + "b" * 64 + ".png"
        write(self.root, blob2, b"blob-two")
        rev2 = "4" * 64
        write(self.root, f"published/assets/versions/{rev2}.json", b'{"v":2}')
        write(self.root, "published/assets/current.json", json.dumps({"revision": rev2}).encode())
        commands3, file_lists3 = run_push()
        self.assertEqual(len(file_lists3), 2)
        blob_cmd, blob_list = file_lists3[0]
        version_cmd, version_list = file_lists3[1]
        self.assertEqual(blob_list, [blob2])
        self.assertEqual(version_list, [f"published/assets/versions/{rev2}.json"])
        self.assertIn("-rltO", blob_cmd)
        self.assertIn("--ignore-existing", blob_cmd)
        self.assertIn("-rltOz", version_cmd)
        self.assertIn("--ignore-existing", version_cmd)
        self.assertNotIn("--checksum", version_cmd)
        synced_blobs = (self.root / "tmp" / ".synced-store-blobs.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(synced_blobs, sorted([blob1, blob2]))
        synced_versions = (self.root / "tmp" / ".synced-published-versions.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(synced_versions, sorted([f"published/assets/versions/{rev1}.json",
                                                  f"published/assets/versions/{rev2}.json"]))

    def test_companion_metadata_selection_keeps_jp_story_indexes_over_size_limit(self):
        self.assertTrue(store_cache._companion_metadata_selected("jp/stories.json", 5_000_000))
        self.assertTrue(store_cache._companion_metadata_selected("jp/models.json", 5_000_000))
        self.assertTrue(store_cache._companion_metadata_selected("jp/stories/10000.json", 5_000_000))
        self.assertFalse(store_cache._companion_metadata_selected("jp/assets/" + "a" * 64 + ".m4a", 10_000))
        self.assertFalse(store_cache._companion_metadata_selected("jp/assets/" + "a" * 64 + ".json", 5_000_000))

    def test_public_relpath_rejects_unsafe_and_allows_site_relative_paths(self):
        self.assertEqual(store_cache._safe_public_relpath("/zh-Hans/MemberCard/1/x.webp"),
                         "zh-Hans/MemberCard/1/x.webp")
        self.assertEqual(store_cache._safe_public_relpath("en/en/a.webp"), "en/en/a.webp")
        for value in (None, "", "../escape", "a/../b", "https://evil.test/x", "//evil.test/x",
                      "C:/x", "a\\b", "a?x=1", "a#frag", "a//b", "a/./b"):
            with self.subTest(value=value):
                self.assertIsNone(store_cache._safe_public_relpath(value))

    def test_ensure_blobs_prefers_public_cdn_and_falls_back_on_errors(self):
        import io
        import sys
        import urllib.error

        class FakeResponse:
            def __init__(self, data, status=200):
                self._data, self.status = data, status

            def read(self, limit=-1):
                return self._data[:limit] if limit and limit > 0 else self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def key(payload):
            sha = digest(payload)
            return f"store/{sha[:2]}/{sha}.webp"

        hit, missing, corrupt, unmapped = (key(v) for v in (b"cdn-hit", b"cdn-404", b"cdn-corrupt", b"hdd-only"))
        originals = {hit: b"cdn-hit", missing: b"cdn-404", corrupt: b"cdn-corrupt", unmapped: b"hdd-only"}
        env = {
            "MOENOTES_LAZY_STORE": "1", "MOENOTES_LAZY_ROOT": str(self.root),
            "MOENOTES_PUBLIC_CDN_BASE": "https://cdn.example.test/moenotes-assets/current/",
            "MOENOTES_ASSET_DEPLOY_HOST": "example.test", "MOENOTES_LAZY_HOSTS": "hosts",
            "MOENOTES_LAZY_KEY": "key",
        }
        requests = []

        def fake_urlopen(request, timeout=30):
            requests.append((request.full_url, request.get_header("User-agent"), timeout))
            if request.full_url.endswith("/zh-Hans/hit.webp"):
                return FakeResponse(b"cdn-hit")
            if request.full_url.endswith("/en/en/missing.webp"):
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
            if request.full_url.endswith("/kr/ko/corrupt.webp"):
                return FakeResponse(b"corrupt")
            raise AssertionError(f"unexpected URL: {request.full_url}")

        pulled = []

        def pull(root, args, ssh, paths, **kw):
            pulled.append(list(paths))
            for path in paths:
                write(root, path, originals[path])

        public_urls = {hit: "/zh-Hans/hit.webp", missing: "en/en/missing.webp",
                       corrupt: "kr/ko/corrupt.webp"}
        stderr = io.StringIO()
        with patch.dict(os.environ, env), \
                patch.object(store_cache.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(store_cache, "_pull_exact_files", pull), \
                patch.object(sys, "stderr", stderr):
            store_cache.ensure_blobs(self.root, [hit, missing, corrupt, unmapped], "test",
                                     public_urls=public_urls)
        self.assertEqual({url for url, _, _ in requests}, {
            "https://cdn.example.test/moenotes-assets/current/zh-Hans/hit.webp",
            "https://cdn.example.test/moenotes-assets/current/en/en/missing.webp",
            "https://cdn.example.test/moenotes-assets/current/kr/ko/corrupt.webp",
        })
        self.assertTrue(all(agent == "moenotes-assets-updater/1" and timeout == 30
                            for _, agent, timeout in requests))
        self.assertEqual(len(pulled), 1)
        self.assertEqual(set(pulled[0]), {missing, corrupt, unmapped})
        for rel, data in originals.items():
            self.assertEqual((self.root / rel).read_bytes(), data)
        tracker = (self.root / "tmp" / ".synced-store-blobs.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(set(tracker), set(originals))
        log = stderr.getvalue()
        self.assertIn("cdn_downloaded=1", log)
        self.assertIn(f"cdn_bytes={len(b'cdn-hit')}", log)
        self.assertIn("hdd_downloaded=3", log)
        self.assertIn(f"hdd_bytes={sum(len(v) for v in originals.values()) - len(b'cdn-hit')}", log)
        with patch.dict(os.environ, {**env, "MOENOTES_PUBLIC_CDN_BASE": "http://cdn.example.test/current"}):
            with self.assertRaisesRegex(ValueError, "https"):
                store_cache.ensure_blobs(self.root, [key(b"new-missing")], "test")

    def test_checkpoint_sparse_skips_body_verification_but_checks_metadata(self):
        from updater.publication import IntegrityError, Publication, check_record_metadata, encode, object_key
        from updater.storage import LocalStore

        store = LocalStore(self.root)
        pub = Publication(store)
        body = b"checkpoint-body"
        ref = pub.blob(body, "application/json")
        record = dict(identity="a" * 64, file=ref)
        self.assertEqual(pub.checkpoint("document", record["identity"], record), record)
        (self.root / object_key(ref)).unlink()
        env = {"MOENOTES_LAZY_STORE": "1", "MOENOTES_LAZY_ROOT": str(self.root)}
        reader = Publication(store)
        with patch.dict(os.environ, env), \
                patch.object(store_cache, "ensure_blobs", side_effect=AssertionError("unexpected history request")), \
                patch.object(Publication, "verify", side_effect=AssertionError("unexpected body verification")):
            self.assertEqual(reader.checkpoint("document", record["identity"]), record)
        # Outside sparse mode verify() still reads and hashes the body.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOENOTES_LAZY_STORE", None)
            with self.assertRaises(IntegrityError):
                Publication(store).checkpoint("document", record["identity"])
        # Metadata-only validation rejects corrupt references even with a valid checkpoint digest.
        for bad_ref in (dict(ref, bytes=0), dict(ref, media_type="image/gif"), dict(ref, sha256="bad")):
            bad = dict(identity=record["identity"], file=bad_ref)
            key = f"state/document/{record['identity']}.json"
            write(self.root, key, encode({"record": bad, "sha256": digest(encode(bad))}))
            with patch.dict(os.environ, env), \
                    patch.object(store_cache, "ensure_blobs", side_effect=AssertionError("unexpected history request")):
                with self.assertRaises(IntegrityError):
                    Publication(store).checkpoint("document", record["identity"])
        # files/raw/music_texture references are checked purely from metadata.
        base = dict(sha256="b" * 64, bytes=3, media_type="image/webp")
        png = dict(sha256="c" * 64, bytes=3, media_type="image/png")
        self.assertEqual(check_record_metadata({"files": {"cover.webp": base}}), {"files": {"cover.webp": base}})
        self.assertEqual(check_record_metadata({"file": base, "texture": "c" * 64, "music_texture": png}),
                         {"file": base, "texture": "c" * 64, "music_texture": png})
        for bad_record in ({"files": {"cover.webp": dict(base, bytes=0)}},
                           {"file": base, "raw": dict(base, media_type="bad")},
                           {"file": base, "texture": "c" * 64,
                            "music_texture": dict(png, media_type="bad")}):
            with self.subTest(record=bad_record), self.assertRaises(IntegrityError):
                check_record_metadata(bad_record)


if __name__ == "__main__":
    unittest.main()
