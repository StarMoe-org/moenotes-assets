"""Incremental story pool rsync push tests: files-from planning, pull snapshot and metadata no-rewrite."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from updater.story_pool import (
    POOL_PULLED_DIGESTS_NAME,
    POOL_PUSHED_IMMUTABLE_NAME,
    StoryPoolError,
    atomic_write_bytes,
    build_pool_push_files_from_cmd,
    load_pulled_digests,
    load_pushed_immutable,
    plan_pool_push,
    pulled_digests_path,
    push_story_pool,
    scan_pool_digests,
    main as story_pool_main,
    sync_public_story_meta,
    validate_pool_push_rel_path,
    write_pool_push_files_from,
    write_pulled_digests_snapshot,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: str | bytes) -> str:
    payload = data.encode("utf-8") if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return _sha(payload)


def _recording_run(calls: list[dict]) -> object:
    def fake_run(command, check=False):
        files_arg = next((arg for arg in command if arg.startswith("--files-from=")), None)
        files = None
        if files_arg is not None:
            files = Path(files_arg.split("=", 1)[1]).read_text(encoding="utf-8").splitlines()
        calls.append({"command": command, "files": files})
        return mock.Mock(returncode=0)

    return fake_run


class AdvFieldMapSyncTests(unittest.TestCase):
    def test_sync_meta_does_not_rewrite_unchanged_adv_field_map(self):
        adv_cs = Path(__file__).resolve().parents[1] / "CSharp" / "AdvStory.cs"
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            target = pool_dir / "story-pool" / "meta" / "adv-field-map.json"
            with mock.patch("updater.story_pool.atomic_write_bytes", wraps=atomic_write_bytes) as write:
                summary = sync_public_story_meta(pool_dir, adv_story_cs=adv_cs)
            self.assertEqual(write.call_count, 1)
            self.assertTrue(summary["advFieldMap"])
            first_bytes = target.read_bytes()
            first_stat = target.stat()

            # Unchanged content: no disk write, no mtime bump.
            with mock.patch("updater.story_pool.atomic_write_bytes") as write2:
                summary2 = sync_public_story_meta(pool_dir, adv_story_cs=adv_cs)
            write2.assert_not_called()
            self.assertTrue(summary2["advFieldMap"])
            self.assertEqual(target.read_bytes(), first_bytes)
            self.assertEqual(target.stat().st_mtime_ns, first_stat.st_mtime_ns)

            # Stale/corrupt content is still repaired atomically.
            target.write_bytes(b"{}")
            with mock.patch("updater.story_pool.atomic_write_bytes", wraps=atomic_write_bytes) as write3:
                sync_public_story_meta(pool_dir, adv_story_cs=adv_cs)
            self.assertEqual(write3.call_count, 1)
            self.assertEqual(target.read_bytes(), first_bytes)


class PoolPushFilesFromCmdTests(unittest.TestCase):
    def test_build_files_from_cmd_flags_and_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            pool_dir.mkdir()
            list_path = Path(tmp) / "files.txt"
            asset = "story-pool/assets/" + "a" * 64 + ".json"
            manifest = "story-pool/meta/manifests/tw/1.json"
            self.assertEqual(write_pool_push_files_from(list_path, [manifest, asset, asset]), 2)
            self.assertEqual(list_path.read_text(encoding="utf-8").splitlines(), [asset, manifest])

            cmd = build_pool_push_files_from_cmd(
                pool_dir, list_path, host="109.110.170.39", user="moenotes-assets-deploy",
                identity="/secrets/deploy.key", known_hosts="/secrets/known_hosts",
            )
            self.assertEqual(cmd[0], "rsync")
            for flag in ("-rltp", "-z", "--timeout=180", "--partial", "--info=stats2", "--rsync-path=pool-push"):
                self.assertIn(flag, cmd)
            self.assertNotIn("--ignore-existing", cmd)
            self.assertFalse(any(arg.startswith("--delete") for arg in cmd))
            self.assertEqual(cmd[-1], "moenotes-assets-deploy@109.110.170.39:./")
            self.assertEqual(cmd[-2], str(pool_dir.resolve()).replace("\\", "/").rstrip("/") + "/")
            files_arg = next(arg for arg in cmd if arg.startswith("--files-from="))
            self.assertEqual(Path(files_arg.split("=", 1)[1]), list_path.resolve())
            ssh_str = cmd[cmd.index("-e") + 1]
            self.assertIn("BatchMode=yes", ssh_str)
            self.assertIn("IdentitiesOnly=yes", ssh_str)
            self.assertIn("StrictHostKeyChecking=yes", ssh_str)
            self.assertIn("ConnectTimeout=30", ssh_str)
            self.assertIn("ServerAliveInterval=30", ssh_str)
            self.assertIn("ServerAliveCountMax=6", ssh_str)
            self.assertIn("/secrets/deploy.key", ssh_str)
            self.assertIn("UserKnownHostsFile=/secrets/known_hosts", ssh_str)
            self.assertIn("GlobalKnownHostsFile=/dev/null", ssh_str)
            # --files-from before -e before local source/dest.
            self.assertLess(cmd.index(files_arg), cmd.index("-e"))
            self.assertLess(cmd.index("-e"), cmd.index(cmd[-2]))

            with_ignore = build_pool_push_files_from_cmd(
                pool_dir, list_path, host="109.110.170.39", ignore_existing=True,
            )
            self.assertIn("--ignore-existing", with_ignore)
            self.assertLess(with_ignore.index("--ignore-existing"), with_ignore.index("--info=stats2"))

    def test_rejects_escaping_and_invalid_files_from_paths(self):
        bad_paths = [
            "", "/etc/passwd", "../escape", "story-pool/../escape.json",
            "story-pool/assets/../meta/1.json", "story-pool/other/1.json",
            "./story-pool/assets/x.json", "story-pool//assets/x.json",
            "story-pool/assets/x.json?y", "story-pool/assets/x\\y.json",
            "story-pool/meta/a b.json", "C:/story-pool/assets/x.json",
            "story-pool", "story-pool/meta",
        ]
        for bad in bad_paths:
            with self.subTest(path=bad):
                with self.assertRaises(StoryPoolError):
                    validate_pool_push_rel_path(bad)

        self.assertEqual(validate_pool_push_rel_path("story-pool/internal/manifests/tw/1.json"),
                         "story-pool/internal/manifests/tw/1.json")
        with tempfile.TemporaryDirectory() as tmp:
            list_path = Path(tmp) / "bad.txt"
            with self.assertRaises(StoryPoolError):
                write_pool_push_files_from(list_path, ["story-pool/meta/ok.json", "../escape"])
            self.assertFalse(list_path.exists())
            list_path.write_text("story-pool/meta/ok.json\n../../etc/passwd\n", encoding="utf-8")
            with self.assertRaises(StoryPoolError):
                build_pool_push_files_from_cmd(Path(tmp), list_path, host="109.110.170.39")
            list_path.write_text("story-pool/meta/ok.json\n", encoding="utf-8")
            with self.assertRaises(StoryPoolError):
                build_pool_push_files_from_cmd(Path(tmp), list_path, host="bad host")


class PullMetaSnapshotTests(unittest.TestCase):
    def test_pull_meta_writes_digest_snapshot_and_failed_pull_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            pool_dir.mkdir()
            story_pool = pool_dir / "story-pool"
            expected = {
                "story-pool/models/adv_model.json": _write(story_pool / "models" / "adv_model.json", '{"id":"m"}'),
                "story-pool/meta/manifests/tw/10001.json": _write(
                    story_pool / "meta" / "manifests" / "tw" / "10001.json", '{"advId":10001}'
                ),
                "story-pool/internal/pool-ready-tw.json": _write(
                    story_pool / "internal" / "pool-ready-tw.json", '{"ready":1}'
                ),
            }
            calls: list[list[str]] = []

            def fake_run(command, check=False):
                calls.append(command)
                return mock.Mock(returncode=0)

            with mock.patch("updater.story_pool.subprocess.run", side_effect=fake_run):
                rc = story_pool_main([
                    "pull-meta", "--pool-dir", str(pool_dir), "--host", "example.invalid",
                    "--identity", "key", "--known-hosts", "kh",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertIn("--rsync-path=pool-pull", calls[0])
            self.assertIn("--exclude=/story-pool/assets/", calls[0])
            self.assertIn("--exclude=/story-pool/packs/", calls[0])

            snapshot_path = pool_dir / POOL_PULLED_DIGESTS_NAME
            self.assertEqual(snapshot_path, pulled_digests_path(pool_dir))
            self.assertTrue(snapshot_path.is_file())
            # Snapshot stays outside story-pool/ so pool-push never uploads it.
            self.assertFalse((story_pool / POOL_PULLED_DIGESTS_NAME).exists())
            self.assertEqual(json.loads(snapshot_path.read_text(encoding="utf-8")), expected)
            self.assertEqual(load_pulled_digests(pool_dir), expected)

            # rsync failure (fresh/unreachable pool): no snapshot is recorded -> push degrades safely.
            pool2 = Path(tmp) / "pool2"
            pool2.mkdir()
            _write(pool2 / "story-pool" / "models" / "m.json", "{}")
            with mock.patch(
                "updater.story_pool.subprocess.run",
                side_effect=subprocess.CalledProcessError(23, ["rsync"]),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    story_pool_main([
                        "pull-meta", "--pool-dir", str(pool2), "--host", "example.invalid",
                        "--identity", "key", "--known-hosts", "kh",
                    ])
            self.assertFalse((pool2 / POOL_PULLED_DIGESTS_NAME).exists())

    def test_corrupt_or_escaping_snapshot_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            snapshot_path = pulled_digests_path(pool_dir)
            snapshot_path.write_text("not-json", encoding="utf-8")
            self.assertIsNone(load_pulled_digests(pool_dir))
            snapshot_path.write_text(json.dumps({"../escape": "a" * 64}), encoding="utf-8")
            self.assertIsNone(load_pulled_digests(pool_dir))
            snapshot_path.write_text(json.dumps({"story-pool/assets/x.json": "a" * 64}), encoding="utf-8")
            self.assertIsNone(load_pulled_digests(pool_dir))
            snapshot_path.write_text(json.dumps({"story-pool/meta/x.json": "not-a-sha"}), encoding="utf-8")
            self.assertIsNone(load_pulled_digests(pool_dir))


class IncrementalPushTests(unittest.TestCase):
    def _make_pool(self, pool_dir: Path) -> dict[str, str]:
        files = {
            "story-pool/models/adv_model.json": '{"id":"adv_model"}',
            "story-pool/models/other.json": '{"id":"other"}',
            "story-pool/meta/pool-ready-tw.json": '{"ready":1}',
            "story-pool/meta/manifests/tw/10001.json": '{"advId":10001}',
            "story-pool/meta/manifests/tw/10200.json": '{"advId":10200}',
            "story-pool/internal/pool-ready-tw.json": '{"ready":1}',
            "story-pool/internal/manifests/tw/10001.json": '{"advId":10001}',
            "story-pool/internal/producer-state.json": '{"stories":{}}',
        }
        return {rel: _write(pool_dir / rel, data) for rel, data in files.items()}

    def test_pull_snapshot_then_push_uploads_only_changed_stages_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            initial = self._make_pool(pool_dir)
            write_pulled_digests_snapshot(pool_dir)

            # Runner produces: 2 new blobs, 1 new pack, 1 modified manifest, 1 new internal media map.
            new_assets = {
                "story-pool/assets/" + "a" * 64 + ".json": b'{"new":1}',
                "story-pool/assets/" + "b" * 64 + ".png": b"PNGDATA",
            }
            for rel, data in new_assets.items():
                _write(pool_dir / rel, data)
            pack_rel = "story-pool/packs/" + "c" * 64 + ".pack"
            _write(pool_dir / pack_rel, b"PACKDATA")
            changed_manifest = "story-pool/meta/manifests/tw/10001.json"
            _write(pool_dir / changed_manifest, '{"advId":10001,"v":2}')
            new_internal = "story-pool/internal/media-maps/tw/10001.json"
            _write(pool_dir / new_internal, '{"map":1}')

            log = io.StringIO()
            calls: list[dict] = []
            with mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)):
                summary = push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=log,
                )

            # Order: assets -> packs -> (models skipped) -> meta -> internal.
            self.assertEqual(summary["commands"], 4)
            self.assertEqual(len(calls), 4)
            self.assertEqual(calls[0]["files"], sorted(new_assets))
            self.assertEqual(calls[1]["files"], [pack_rel])
            self.assertEqual(calls[2]["files"], [changed_manifest])
            self.assertEqual(calls[3]["files"], [new_internal])
            self.assertIn("--ignore-existing", calls[0]["command"])
            self.assertIn("--ignore-existing", calls[1]["command"])
            self.assertNotIn("--ignore-existing", calls[2]["command"])
            self.assertNotIn("--ignore-existing", calls[3]["command"])
            for call in calls:
                command = call["command"]
                self.assertEqual(command[0], "rsync")
                self.assertIn("--rsync-path=pool-push", command)
                self.assertIn("--timeout=180", command)
                self.assertTrue(any(arg.startswith("--files-from=") for arg in command))
                self.assertEqual(command[-1], "moenotes-assets-deploy@example.invalid:./")
                self.assertFalse(any(arg.startswith("--delete") for arg in command))

            log_text = log.getvalue()
            self.assertIn("[story-pool] push stage=assets files=2", log_text)
            self.assertIn("[story-pool] push stage=packs files=1", log_text)
            self.assertIn("[story-pool] push stage=models unchanged; skipping", log_text)
            self.assertIn("[story-pool] push stage=meta files=1", log_text)
            self.assertIn("[story-pool] push stage=internal files=1", log_text)

            snapshot = load_pulled_digests(pool_dir)
            self.assertEqual(snapshot, scan_pool_digests(pool_dir))
            self.assertEqual(snapshot[changed_manifest], _sha(b'{"advId":10001,"v":2}'))
            self.assertIn(new_internal, snapshot)
            self.assertEqual(snapshot["story-pool/models/adv_model.json"], initial["story-pool/models/adv_model.json"])

            # Second push without any change triggers 0 rsync commands (assets/packs already tracked).
            snapshot_bytes = (pool_dir / POOL_PULLED_DIGESTS_NAME).read_bytes()
            immutable_bytes = (pool_dir / POOL_PUSHED_IMMUTABLE_NAME).read_bytes()
            log2 = io.StringIO()
            with mock.patch("updater.story_pool.subprocess.run") as run:
                summary2 = push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=log2,
                )
            run.assert_not_called()
            self.assertEqual(summary2["commands"], 0)
            self.assertEqual((pool_dir / POOL_PULLED_DIGESTS_NAME).read_bytes(), snapshot_bytes)
            self.assertEqual((pool_dir / POOL_PUSHED_IMMUTABLE_NAME).read_bytes(), immutable_bytes)
            log2_text = log2.getvalue()
            for stage in ("assets", "packs", "models", "meta", "internal"):
                self.assertIn(f"stage={stage} unchanged; skipping", log2_text)

    def test_changed_or_deleted_mutable_files_update_snapshot_after_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            self._make_pool(pool_dir)
            write_pulled_digests_snapshot(pool_dir)

            changed = "story-pool/internal/pool-ready-tw.json"
            _write(pool_dir / changed, '{"ready":2}')
            removed = "story-pool/models/other.json"
            (pool_dir / removed).unlink()

            calls: list[dict] = []
            with mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)):
                push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=io.StringIO(),
                )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["files"], [changed])
            snapshot = load_pulled_digests(pool_dir)
            self.assertEqual(snapshot, scan_pool_digests(pool_dir))
            self.assertNotIn(removed, snapshot)
            self.assertEqual(snapshot[changed], _sha(b'{"ready":2}'))

    def test_plan_without_snapshot_pushes_all_local_files_in_immutable_first_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            self._make_pool(pool_dir)
            _write(pool_dir / "story-pool" / "assets" / ("a" * 64 + ".json"), b"{}")
            _write(pool_dir / "story-pool" / "packs" / ("b" * 64 + ".pack"), b"PACK")

            plan = plan_pool_push(pool_dir)
            self.assertEqual([stage.stage for stage in plan], ["assets", "packs", "models", "meta", "internal"])
            self.assertFalse(any(stage.skipped for stage in plan))
            self.assertTrue(plan[0].ignore_existing and plan[1].ignore_existing)
            self.assertFalse(any(stage.ignore_existing for stage in plan[2:]))
            self.assertEqual(plan[0].files, ("story-pool/assets/" + "a" * 64 + ".json",))
            self.assertEqual(plan[1].files, ("story-pool/packs/" + "b" * 64 + ".pack",))
            self.assertEqual(len(plan[2].files), 2)
            self.assertEqual(len(plan[3].files), 3)
            self.assertEqual(len(plan[4].files), 3)

            calls: list[dict] = []
            with mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)):
                summary = push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=io.StringIO(),
                )
            self.assertEqual(summary["commands"], 5)
            self.assertIn("--ignore-existing", calls[0]["command"])
            self.assertIn("--ignore-existing", calls[1]["command"])
            self.assertNotIn("--ignore-existing", calls[2]["command"])
            self.assertNotIn("--ignore-existing", calls[3]["command"])
            self.assertNotIn("--ignore-existing", calls[4]["command"])
            self.assertEqual(load_pulled_digests(pool_dir), scan_pool_digests(pool_dir))
            self.assertEqual(set(load_pushed_immutable(pool_dir) or {}),
                             {"story-pool/assets/" + "a" * 64 + ".json",
                              "story-pool/packs/" + "b" * 64 + ".pack"})

            # No-op second push -> 0 rsync.
            with mock.patch("updater.story_pool.subprocess.run") as run:
                summary2 = push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=io.StringIO(),
                )
            run.assert_not_called()
            self.assertEqual(summary2["commands"], 0)

    def test_new_mutable_file_is_pushed_when_snapshot_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            self._make_pool(pool_dir)
            write_pulled_digests_snapshot(pool_dir)
            new_model = "story-pool/models/brand_new.json"
            _write(pool_dir / new_model, '{"id":"brand_new"}')
            calls: list[dict] = []
            with mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)):
                push_story_pool(
                    pool_dir, host="example.invalid", identity="key", known_hosts="kh", log_stream=io.StringIO(),
                )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["files"], [new_model])
            self.assertNotIn("--ignore-existing", calls[0]["command"])
            self.assertIn(new_model, load_pulled_digests(pool_dir))

    def test_plan_skips_all_empty_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            plan = plan_pool_push(pool_dir)
            self.assertTrue(all(stage.skipped for stage in plan))
            self.assertEqual([stage.skip_reason for stage in plan], ["empty"] * 5)


class ProducerAndSeedPushReuseTests(unittest.TestCase):
    def test_producer_push_uses_incremental_files_from_push(self):
        from updater.story_pool_producer import main as producer_main

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pool_dir = base / "pool"
            _write(pool_dir / "story-pool" / "internal" / "pool-ready-tw.json", '{"ready":1}')
            specs_path = base / "specs.json"
            specs_path.write_text("[]", encoding="utf-8")
            calls: list[dict] = []
            out = io.StringIO()
            with mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)), \
                    mock.patch("sys.stdout", out):
                rc = producer_main([
                    "--pool-dir", str(pool_dir), "--region", "tw", "--specs", str(specs_path),
                    "--push", "--host", "example.invalid", "--identity", "key", "--known-hosts", "kh",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["files"], ["story-pool/internal/pool-ready-tw.json"])
            self.assertIn("--rsync-path=pool-push", calls[0]["command"])
            self.assertTrue(any(arg.startswith("--files-from=") for arg in calls[0]["command"]))

    def test_seed_push_uses_incremental_files_from_push(self):
        from deploy import seed_story_pool as seed_module

        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp) / "pool"
            _write(pool_dir / "story-pool" / "assets" / ("d" * 64 + ".json"), b"{}")
            calls: list[dict] = []
            out = io.StringIO()
            with mock.patch.object(seed_module, "seed_story_pool", return_value={"failed": 0, "ready": 1}), \
                    mock.patch("updater.story_pool.subprocess.run", side_effect=_recording_run(calls)), \
                    mock.patch("sys.stdout", out):
                rc = seed_module.main([
                    "--source", "unused", "--pool-dir", str(pool_dir), "--region", "tw",
                    "--push", "--host", "example.invalid", "--identity", "key", "--known-hosts", "kh",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["files"], ["story-pool/assets/" + "d" * 64 + ".json"])
            self.assertIn("--ignore-existing", calls[0]["command"])
            self.assertTrue(any(arg.startswith("--files-from=") for arg in calls[0]["command"]))


if __name__ == "__main__":
    unittest.main()
