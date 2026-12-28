import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import client, remote
from deploy.protocol import (CURRENT_NAME, MANIFEST_NAME, ManifestError, _safe_path, build_manifest, digest, encode,
                             read_current, validate_release, write_manifest)


def make_site(root: Path, value: bytes) -> None:
    (root / "versions" / "site-hash").mkdir(parents=True, exist_ok=True)
    (root / "build.json").write_bytes(encode({"format": "moenotes.site/1", "siteRoot": "versions/site-hash"}))
    (root / "versions" / "site-hash" / "index.json").write_bytes(value)
    (root / ".storage.lock").touch()


def args(root: Path, revision: str, *, keep: int = 3, max_files: int = 10, max_bytes: int = 1024) -> argparse.Namespace:
    return argparse.Namespace(command="publish", revision=revision, root=root, keep=keep, max_files=max_files,
                               max_bytes=max_bytes, upload_owner=None, upload_group=None, serve_group=None)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "site"
        self.root.mkdir()
        (self.root / "z.json").write_bytes(b"z")
        (self.root / "build.json").write_bytes(b'{"siteRoot":"versions/abc"}')
        (self.root / "a").mkdir()
        (self.root / "a" / "one.bin").write_bytes(b"one")

    def test_manifest_is_deterministic_and_covers_site_files(self):
        first = build_manifest(self.root)
        write_manifest(self.root)
        second = json.loads((self.root / MANIFEST_NAME).read_bytes())
        self.assertEqual(first, second)
        summary = validate_release(self.root, expected_revision=first["revision"], max_files=3, max_bytes=100)
        self.assertEqual(summary["file_count"], 3)
        self.assertEqual(summary["total_bytes"], len(b"z") + len(b'{"siteRoot":"versions/abc"}') + len(b"one"))
        self.assertEqual(summary["manifest_sha256"], digest((self.root / MANIFEST_NAME).read_bytes()))
        self.assertEqual([item["path"] for item in first["files"]], ["a/one.bin", "build.json", "z.json"])

    def test_detects_mutation_missing_extra_oversize_and_wrong_revision(self):
        manifest = write_manifest(self.root)
        (self.root / "z.json").write_bytes(b"changed")
        with self.assertRaises(ManifestError):
            validate_release(self.root)
        (self.root / "z.json").write_bytes(b"z")
        (self.root / "extra").write_bytes(b"x")
        with self.assertRaisesRegex(ManifestError, "Unexpected"):
            validate_release(self.root)
        (self.root / "extra").unlink()
        with self.assertRaises(ManifestError):
            validate_release(self.root, expected_revision="0" * 64)
        with self.assertRaises(ManifestError):
            validate_release(self.root, max_bytes=1)
        self.assertEqual(manifest["revision"], json.loads((self.root / MANIFEST_NAME).read_bytes())["revision"])

    def test_rejects_symlinks_and_invalid_paths(self):
        outside = self.root.parent / "outside"
        outside.write_bytes(b"private")
        try:
            (self.root / "link").symlink_to(outside)
        except OSError as error:
            self.skipTest(f"Symlinks unavailable: {error}")
        with self.assertRaises(ManifestError):
            build_manifest(self.root)
        (self.root / "link").unlink()
        for path in ("../escape", "a//b", "a\\b", "/root/file", "CON.txt", "a/%2e%2e/b", "a/leading "):
            with self.subTest(path=path), self.assertRaises(ManifestError):
                _safe_path(path)

    def test_release_paths_accept_real_unicode_and_catalog_punctuation(self):
        for path in (
            "zh-Hans/GachaAnimation/flare_08/flare_08 (1)_0.png",
            "zh-Hans/Image/Option/軽量モード背景_0.webp",
            "zh-Hans/Stamp/illust/uika&mutsumi_001.png",
        ):
            with self.subTest(path=path):
                self.assertEqual(_safe_path(path), path)


class RemotePublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "site"
        self.source.mkdir()
        make_site(self.source, b"first")
        self.summary = client.prepare(argparse.Namespace(input=self.source, source="test", entrypoint="build.json",
                                                        max_files=10, max_bytes=1024))
        self.root = self.base / "remote"
        self.publish_local_args = argparse.Namespace(input=self.source, source="test", entrypoint="build.json",
                                                     max_files=10, max_bytes=1024, keep=3, remote_root=self.root)

    def test_publish_is_atomic_idempotent_and_rolls_back_to_retained_revision(self):
        first = client.publish_local(self.publish_local_args)["remote"]
        pointer = read_current(self.root)
        self.assertEqual(pointer["revision"], first["revision"])
        version = self.root / pointer["version_path"]
        self.assertEqual((version / "versions/site-hash/index.json").read_bytes(), b"first")
        self.assertFalse((version / ".storage.lock").exists())
        self.assertFalse((version / MANIFEST_NAME).is_symlink())
        self.assertEqual(remote.status(argparse.Namespace(root=self.root, max_files=10, max_bytes=1024))["valid"], True)

        again = client.publish_local(self.publish_local_args)["remote"]
        self.assertFalse(again["published"])
        self.assertEqual(again["generation"], 1)

        make_site(self.source, b"second")
        second = client.publish_local(self.publish_local_args)["remote"]
        self.assertTrue(second["published"])
        self.assertEqual(read_current(self.root)["generation"], 2)
        rollback = remote.publish(args(self.root, first["revision"]))
        self.assertTrue(rollback["published"])
        self.assertEqual(read_current(self.root)["revision"], first["revision"])
        self.assertEqual(read_current(self.root)["generation"], 3)

    def test_publish_delta_hardlinks_store_blobs_and_publishes_atomically(self):
        import hashlib
        store_cache = self.root / "store-cache"
        payload = b"png-bytes"
        sha = hashlib.sha256(payload).hexdigest()
        rel_blob = f"store/{sha[:2]}/{sha}.png"
        blob_path = store_cache / rel_blob
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        blob_path.write_bytes(payload)

        staging_id = "0123456789abcdef0123456789abcdef"
        staging = self.root / "incoming" / staging_id
        staging.mkdir(parents=True)
        (staging / "build.json").write_bytes(b'{"siteRoot":"versions/v1"}')
        (staging / "links.json").write_text(json.dumps({
            "format": "moenotes.site-links/1",
            "links": {
                "versions/v1/zh-Hans/Image/a.png": rel_blob,
                "versions/v1/zh-Hant/Image/a.png": rel_blob,
            },
        }), encoding="utf-8")

        delta_args = argparse.Namespace(
            command="publish-delta",
            revision=staging_id,
            root=self.root,
            store_cache=store_cache,
            source="gha:test",
            keep=3,
            max_files=10,
            max_bytes=1024,
            upload_owner=None,
            upload_group=None,
            serve_group=None,
        )
        result = remote.publish_delta(delta_args)
        self.assertTrue(result["published"])
        self.assertEqual(result["linked_files"], 2)
        version = self.root / "current"
        self.assertFalse((version / "links.json").exists())
        a = version / "zh-Hans" / "Image" / "a.png"
        b = version / "zh-Hant" / "Image" / "a.png"
        self.assertEqual(a.read_bytes(), b"png-bytes")
        self.assertEqual(a.stat().st_ino, blob_path.stat().st_ino)
        self.assertEqual(b.stat().st_ino, blob_path.stat().st_ino)
        self.assertEqual(remote.status(argparse.Namespace(root=self.root, max_files=10, max_bytes=1024))["valid"], True)

    def test_corrupt_stage_does_not_change_live_pointer_and_can_retry(self):
        client.publish_local(self.publish_local_args)
        before = (self.root / CURRENT_NAME).read_bytes()
        make_site(self.source, b"next")
        summary = client.prepare(self.publish_local_args)
        staging = self.root / "incoming" / summary["revision"]
        staging.mkdir(parents=True)
        client_path = self.source / "versions" / "site-hash" / "index.json"
        (staging / "versions" / "site-hash").mkdir(parents=True)
        (staging / "versions" / "site-hash" / "index.json").write_bytes(b"broken")
        (staging / "build.json").write_bytes((self.source / "build.json").read_bytes())
        (staging / MANIFEST_NAME).write_bytes((self.source / MANIFEST_NAME).read_bytes())
        with self.assertRaises(ManifestError):
            remote.publish(args(self.root, summary["revision"]))
        self.assertEqual((self.root / CURRENT_NAME).read_bytes(), before)
        (staging / "versions" / "site-hash" / "index.json").write_bytes(client_path.read_bytes())
        result = remote.publish(args(self.root, summary["revision"]))
        self.assertTrue(result["published"])
        self.assertEqual(read_current(self.root)["revision"], summary["revision"])

    def test_pointer_write_failure_keeps_previous_release_and_retry_is_safe(self):
        client.publish_local(self.publish_local_args)
        previous = read_current(self.root)
        make_site(self.source, b"second")
        summary = client.prepare(self.publish_local_args)
        staging = self.root / "incoming" / summary["revision"]
        staging.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copytree(self.source, staging, dirs_exist_ok=True)
        with patch.object(remote, "_atomic_write", side_effect=OSError("disk error")), self.assertRaises(OSError):
            remote.publish(args(self.root, summary["revision"]))
        self.assertEqual(read_current(self.root), previous)
        self.assertTrue((self.root / "versions" / summary["revision"]).is_dir())
        result = remote.publish(args(self.root, summary["revision"]))
        self.assertTrue(result["published"])

    def test_publish_strips_local_store_lock_before_freezing_release(self):
        client.publish_local(self.publish_local_args)
        current = read_current(self.root)
        self.assertFalse((self.root / current["version_path"] / ".storage.lock").exists())

    def test_snapshot_upload_disabled(self):
        self.assertFalse(hasattr(client, "publish"))


class StepFiveRsyncAndNginxTests(unittest.TestCase):
    def test_publish_delta_uses_compression_and_never_link_dest_outside_incoming(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "delta"
            source.mkdir()
            (source / "links.json").write_bytes(b'{"format":"moenotes.site-links/1","links":{}}')
            (source / "build.json").write_bytes(b'{"format":"moenotes.site/1","siteRoot":"versions/x"}')
            calls = []

            def fake_run(command, quiet=False):
                calls.append(command)
                return type("Result", (), {"stdout": json.dumps({"published": True, "revision": "a" * 64})})()

            with patch.object(client.shutil, "which", return_value="/usr/bin/tool"), \
                    patch.object(client, "_run", side_effect=fake_run):
                client.publish_delta(argparse.Namespace(
                    input=source, source="test", remote_root="/mnt/storage/moenotes-assets",
                    host="asset.example", user="deploy", port=22,
                    identity=Path("deploy.key"), known_hosts=Path("known_hosts"), ssh_option=[],
                ))
            self.assertTrue(calls[0][-1].startswith("check-delta "))
            rsync_cmd = calls[1]
            self.assertIn("-z", rsync_cmd)
            self.assertIn("-c", rsync_cmd)
            self.assertFalse(any(arg == "--link-dest" or arg.startswith("--link-dest=") for arg in rsync_cmd))
            self.assertFalse(any(arg.startswith("/mnt/storage/moenotes-assets/versions") for arg in rsync_cmd))

    def test_ssh_gate_keeps_rrsync_write_only_confined_to_incoming(self):
        import os
        from deploy import ssh_gate
        calls = []
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "rsync --server -logDtprze.iLsfxCIvu . /mnt/storage/moenotes-assets/incoming"}), \
                patch.object(ssh_gate, "_exec_rrsync", side_effect=lambda mode, root, rewritten_command=None: calls.append((mode, root, rewritten_command)) or 0):
            self.assertEqual(ssh_gate.main(), 0)
        self.assertEqual(calls, [(["-wo", "-no-del"], "/mnt/storage/moenotes-assets/incoming", None)])

    def test_nginx_gzip_cors_and_no_gzip_static(self):
        root = Path(__file__).resolve().parent.parent
        conf = (root / "deploy" / "moenotes-assets.nginx.conf").read_text(encoding="utf-8")
        self.assertIn("gzip on;", conf)
        self.assertIn("gzip_vary on;", conf)
        self.assertIn("gzip_types application/json application/javascript text/javascript application/wasm text/plain;", conf)
        self.assertNotIn("gzip_static on", conf)
        self.assertFalse(any(line.strip().startswith("gzip_static") for line in conf.splitlines() if not line.strip().startswith("#")))
        self.assertNotIn("application/gzip", conf)
        blocks = conf.split("location ")[1:]
        self.assertEqual(len(blocks), 14)
        public_blocks = [block for block in blocks if "/internal/" not in block.split("\n", 1)[0]]
        self.assertEqual(len(public_blocks), 12)
        for block in public_blocks:
            self.assertIn("add_header", block)
            self.assertIn('add_header Access-Control-Allow-Origin "*" always;', block)
            self.assertIn('add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges, ETag" always;', block)
            self.assertIn("autoindex off;", block)
            self.assertNotIn("Content-Encoding", block)
        current_blocks = [b for b in blocks if b.startswith("^~ /moenotes-assets/current/")]
        self.assertEqual(len(current_blocks), 5)
        self.assertTrue(any(b.startswith("^~ /moenotes-assets/current/assets/") and "gzip off;" in b and "immutable" in b for b in current_blocks))
        self.assertTrue(any(b.startswith("^~ /moenotes-assets/current/chart-site/assets/") and "gzip off;" in b and "immutable" in b for b in current_blocks))
        self.assertTrue(any(
            b.startswith("^~ /moenotes-assets/current/chart-site/packs/")
            and "gzip off;" in b and "immutable" in b
            and "default_type application/octet-stream;" in b
            and "application/gzip" not in b
            for b in current_blocks
        ))
        self.assertTrue(any(b.startswith("^~ /moenotes-assets/current/music/shared/") and "immutable" in b for b in current_blocks))
        self.assertTrue(any(b.startswith("^~ /moenotes-assets/current/ {") and '"no-cache"' in b for b in current_blocks))

        workflow = (root / ".github" / "workflows" / "release-assets.yml").read_text(encoding="utf-8")
        self.assertIn("updater.site --store \"$STORE\" --output \"$DELTA\" --link-manifest --omit-site-index-hashes --include-story-tables", workflow)


class PoolInfrastructureTests(unittest.TestCase):
    POOL_ROOT = "/mnt/storage/moenotes-assets/pool"
    NGINX_ROOT = Path(__file__).resolve().parent.parent

    def _gate(self, command: str) -> tuple[int, list]:
        import os
        from deploy import ssh_gate
        calls = []
        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": command}), \
                patch.object(ssh_gate, "_exec_rrsync", side_effect=lambda mode, root, rewritten_command=None: calls.append((mode, root, rewritten_command)) or 0):
            code = ssh_gate.main()
        return code, calls

    def test_ssh_gate_pool_push_is_write_only_and_confined_to_pool_root(self):
        original = "pool-push --server -vlogDtprze.iLsfxCIvu . /story-pool/assets/"
        code, calls = self._gate(original)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [(["-wo", "-no-del"], self.POOL_ROOT, "rsync" + original[len("pool-push"):])])
        self.assertEqual(self.POOL_ROOT, __import__("deploy.ssh_gate", fromlist=["POOL_ROOT"]).POOL_ROOT)

    def test_ssh_gate_pool_pull_is_read_only_and_confined_to_pool_root(self):
        original = "pool-pull --server --sender -logDtprze.iLsfxCIvu . /music/"
        code, calls = self._gate(original)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [(["-ro"], self.POOL_ROOT, "rsync" + original[len("pool-pull"):])])

    def test_ssh_gate_pool_rejects_sender_on_push_and_path_escape_or_malformed_commands(self):
        for command in (
            "pool-push --server --sender -logDtpr . /",
            "pool-push --server -logDtpr --sender . /",
            "pool-push ../escape",
            "pool-push --sender -logDtpr . /",
            "pool-pull ../escape",
            "pool-pull --server ../escape",
            "pool-pull --server --sender",
            "pool-push --server",
            "pool-push",
        ):
            with self.subTest(command=command):
                code, calls = self._gate(command)
                self.assertEqual(code, 126)
                self.assertEqual(calls, [])

    def test_exec_rrsync_rewrites_pool_command_and_execs_rrsync_confined_to_pool_root(self):
        import os
        from deploy import ssh_gate
        original = "pool-push --server -a . /story-pool/models/"
        exec_calls = []

        def fake_execv(path, argv):
            exec_calls.append((path, argv, os.environ["SSH_ORIGINAL_COMMAND"]))
            raise SystemExit(0)

        with patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": original}, clear=False), \
                patch.object(ssh_gate.os.path, "isfile", return_value=True), \
                patch.object(ssh_gate.shutil, "which", return_value="/usr/bin/rsync"), \
                patch.object(ssh_gate.os, "execv", side_effect=fake_execv):
            with self.assertRaises(SystemExit):
                ssh_gate.main()
        self.assertEqual(exec_calls, [(ssh_gate.RSYNC_PATH, [ssh_gate.RSYNC_PATH, "-wo", "-no-del", self.POOL_ROOT], "rsync --server -a . /story-pool/models/")])

    def test_nginx_pool_locations_enforce_internal_deny_cors_gzip_and_cache_contract(self):
        conf = (self.NGINX_ROOT / "deploy" / "moenotes-assets.nginx.conf").read_text(encoding="utf-8")
        by_location = {}
        for block in conf.split("location ")[1:]:
            selector = block.split("\n", 1)[0].rsplit("{", 1)[0].strip()
            by_location[selector] = block

        internal = [
            "^~ /moenotes-assets/pool/internal/",
            "^~ /moenotes-assets/pool/story-pool/internal/",
        ]
        for selector in internal:
            block = by_location[selector]
            self.assertIn("deny all;", block)
            self.assertIn("return 404;", block)
            self.assertIn("autoindex off;", block)
            self.assertNotIn("alias ", block)

        assets = by_location["^~ /moenotes-assets/pool/story-pool/assets/"]
        self.assertIn("alias /mnt/storage/moenotes-assets/pool/story-pool/assets/;", assets)
        self.assertIn("gzip off;", assets)
        self.assertNotIn("gzip on;", assets)
        self.assertIn('add_header Cache-Control "public, max-age=31536000, immutable" always;', assets)

        packs = by_location["^~ /moenotes-assets/pool/story-pool/packs/"]
        self.assertIn("alias /mnt/storage/moenotes-assets/pool/story-pool/packs/;", packs)
        self.assertIn("gzip off;", packs)
        self.assertNotIn("gzip on;", packs)
        self.assertIn("default_type application/octet-stream;", packs)
        self.assertIn('add_header Cache-Control "public, max-age=31536000, immutable" always;', packs)
        self.assertIn('add_header Access-Control-Allow-Origin "*" always;', packs)

        models = by_location["^~ /moenotes-assets/pool/story-pool/models/"]
        self.assertIn("alias /mnt/storage/moenotes-assets/pool/story-pool/models/;", models)
        self.assertIn("gzip on;", models)
        self.assertIn("gzip_types application/json;", models)
        self.assertIn('add_header Cache-Control "no-cache" always;', models)
        self.assertNotIn("max-age=31536000", models)

        meta = by_location["^~ /moenotes-assets/pool/story-pool/meta/"]
        self.assertIn("alias /mnt/storage/moenotes-assets/pool/story-pool/meta/;", meta)
        self.assertIn("gzip on;", meta)
        self.assertIn("gzip_vary on;", meta)
        self.assertIn("gzip_types application/json;", meta)
        self.assertNotIn("gzip off;", meta)
        self.assertNotIn("gzip_static", meta)
        self.assertIn('add_header Cache-Control "no-cache" always;', meta)
        self.assertNotIn("max-age=31536000", meta)

        music = by_location["^~ /moenotes-assets/pool/music/"]
        self.assertIn("alias /mnt/storage/moenotes-assets/pool/music/;", music)
        self.assertIn("gzip on;", music)
        self.assertIn("gzip_types application/json application/javascript text/javascript application/wasm text/plain;", music)
        self.assertIn('add_header Cache-Control "no-cache" always;', music)

        public_selectors = [
            "= /moenotes-assets/current.json",
            "^~ /moenotes-assets/versions/",
            "^~ /moenotes-assets/pool/story-pool/assets/",
            "^~ /moenotes-assets/pool/story-pool/packs/",
            "^~ /moenotes-assets/pool/story-pool/models/",
            "^~ /moenotes-assets/pool/story-pool/meta/",
            "^~ /moenotes-assets/pool/music/",
        ]
        for selector in public_selectors:
            with self.subTest(location=selector):
                block = by_location[selector]
                self.assertIn("autoindex off;", block)
                self.assertIn("limit_except GET HEAD OPTIONS { deny all; }", block)
                self.assertIn("if ($request_method = OPTIONS) {", block)
                self.assertIn("return 204;", block)
                self.assertIn('add_header Access-Control-Allow-Origin "*" always;', block)
                self.assertIn('add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges, ETag" always;', block)
                self.assertIn('add_header X-Content-Type-Options "nosniff" always;', block)
                self.assertIn("add_header Cache-Control ", block)
                self.assertNotIn("Content-Encoding", block)
                directives = [line.strip() for line in block.splitlines() if not line.strip().startswith("#")]
                self.assertFalse(any(line.startswith("gzip_static") for line in directives))

    def test_install_server_creates_public_and_restricted_pool_directories(self):
        script = (self.NGINX_ROOT / "deploy" / "install-server.sh").read_text(encoding="utf-8")
        lines = [line.strip() for line in script.splitlines() if line.strip().startswith("install -d ")]
        public_dirs = ["$root/pool", "$root/pool/story-pool", "$root/pool/story-pool/assets", "$root/pool/story-pool/packs", "$root/pool/story-pool/models", "$root/pool/story-pool/meta", "$root/pool/music"]
        internal_dirs = ["$root/pool/internal", "$root/pool/story-pool/internal"]
        writable = [line for line in lines if '-m 2775' in line and '"$root/pool"' in line]
        self.assertEqual(len(writable), 1)
        self.assertIn('-o root -g "$group" -m 2775', writable[0])
        for directory in public_dirs:
            self.assertIn(f'"{directory}"', writable[0])
        restricted = [line for line in lines if '-m 2770' in line and '"$root/pool/internal"' in line]
        self.assertEqual(len(restricted), 1)
        self.assertIn('-o root -g "$group" -m 2770', restricted[0])
        for directory in internal_dirs:
            self.assertIn(f'"{directory}"', restricted[0])
            self.assertNotIn(f'"{directory}"', writable[0])

    def test_release_story_pool_workflow_yaml_and_contract(self):
        import yaml
        root = self.NGINX_ROOT
        raw = (root / ".github" / "workflows" / "release-story-pool.yml").read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        on_block = doc.get("on") or doc.get(True)
        inputs = on_block["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["options"], ["incremental", "seed"])
        self.assertEqual(inputs["mode"]["default"], "incremental")
        self.assertEqual(inputs["regions"]["default"], "tw,jp")
        self.assertEqual(inputs["max_stories"]["default"], "50")
        self.assertEqual(inputs["workers"]["default"], "6")
        self.assertEqual(inputs["seed_tw_source"]["default"], "https://storage.bdon.moe/moenotes")
        self.assertEqual(inputs["seed_jp_source"]["default"], "https://storage.bdon.moe/moenotes/jp")
        self.assertEqual(doc["concurrency"]["group"], "moenotes-story-pool")
        job = doc["jobs"]["story-pool"]
        self.assertEqual(job["timeout-minutes"], 330)
        self.assertEqual(job["env"]["MOENOTES_ASSET_DEPLOY_HOST"], "109.110.170.39")
        self.assertIn("ssh-ed25519", job["env"]["MOENOTES_ASSET_DEPLOY_HOST_KEY"])
        self.assertIn("deploy.seed_story_pool", raw)
        self.assertIn("updater.story_pool_producer", raw)
        self.assertIn("sync-meta", raw)
        self.assertIn("pull-meta", raw)
        self.assertIn("--include-stories", raw)
        self.assertIn("pool-push", raw)
        self.assertIn("secrets.MOENOTES_ASSET_DEPLOY_KEY_B64", raw)
        self.assertIn("secrets.MOENOTES_JP_VERSION_BROKER_TOKEN", raw)

    def test_packs_rsync_ordering_ignore_existing_and_pull_meta_exclusions(self):
        from updater.story_pool import (
            POOL_PUSH_SUBDIRS,
            build_pool_pull_rsync_cmd,
            build_pool_push_rsync_cmd,
            build_pool_push_rsync_commands,
        )
        self.assertEqual(
            POOL_PUSH_SUBDIRS,
            ("story-pool/assets/", "story-pool/packs/", "story-pool/models/", "story-pool/meta/", "story-pool/internal/"),
        )
        cmds = build_pool_push_rsync_commands(Path("/srv/pool"), host="109.110.170.39", identity="k", known_hosts="kh")
        pack_cmds = [c for c in cmds if c[-1].endswith(":./story-pool/packs/")]
        self.assertEqual(len(pack_cmds), 1)
        self.assertIn("--ignore-existing", pack_cmds[0])
        self.assertLess(cmds.index(pack_cmds[0]), next(i for i, c in enumerate(cmds) if c[-1].endswith(":./story-pool/meta/")))
        single = build_pool_push_rsync_cmd(Path("/srv/pool"), "story-pool/packs/", host="109.110.170.39")
        self.assertIn("--ignore-existing", single)

        pull = build_pool_pull_rsync_cmd(Path("/srv/pool"), host="109.110.170.39")
        self.assertIn("--exclude=/story-pool/assets/", pull)
        self.assertIn("--exclude=/story-pool/packs/", pull)
        pull_all = build_pool_pull_rsync_cmd(Path("/srv/pool"), host="109.110.170.39", exclude_assets=False)
        self.assertNotIn("--exclude=/story-pool/assets/", pull_all)
        self.assertIn("--exclude=/story-pool/packs/", pull_all)

    def test_update_current_symlink_tracks_active_site_root_and_rejects_escape(self):
        import os
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rev = "a" * 64
            site_dir = root / "versions" / rev / "versions" / ("b" * 64)
            site_dir.mkdir(parents=True)
            (root / "versions" / rev / "build.json").write_text(
                json.dumps({"format": "moenotes.site/1", "siteRoot": f"versions/{'b' * 64}"}),
                encoding="utf-8",
            )
            target = remote._update_current_symlink(root, rev)
            if os.name != "nt" or target is not None:
                self.assertEqual(target, f"versions/{rev}/versions/{'b' * 64}")
                self.assertTrue((root / "current").is_symlink())
                self.assertEqual(os.readlink(root / "current"), target)
            # Traversal in siteRoot must be rejected by _safe_path.
            (root / "versions" / rev / "build.json").write_text(
                json.dumps({"format": "moenotes.site/1", "siteRoot": "../../etc"}),
                encoding="utf-8",
            )
            with self.assertRaises(ManifestError):
                remote._update_current_symlink(root, rev)


if __name__ == "__main__":
    unittest.main()


class LivePublishDeltaTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.enterContext = getattr(self, "enterContext", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_delta(self, staging_id, links_map, nonlinks_map):
        import hashlib, json
        from unittest.mock import patch
        store_cache = self.root / "store-cache"
        staging = self.root / "incoming" / staging_id
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "build.json").write_text(json.dumps({"siteRoot": "versions/index1"}), encoding="utf-8")
        links = {}
        for rel, data in links_map.items():
            sha = hashlib.sha256(data).hexdigest()
            src_rel = f"store/{sha[:2]}/{sha}.bin"
            blob = store_cache / src_rel
            blob.parent.mkdir(parents=True, exist_ok=True)
            if not blob.exists():
                blob.write_bytes(data)
            links[f"versions/index1/{rel}"] = src_rel
        for rel, data in nonlinks_map.items():
            p = staging / "versions" / "index1" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(data, encoding="utf-8")
        (staging / "links.json").write_text(json.dumps({"format": "moenotes.site-links/1", "links": links}), encoding="utf-8")
        args = argparse.Namespace(command="publish-delta", revision=staging_id, root=self.root, store_cache=store_cache,
                                  source="test", keep=3, max_files=100, max_bytes=1 << 20,
                                  upload_owner=None, upload_group=None, serve_group=None)
        return remote.publish_delta(args)

    def test_live_publish_updates_in_place_prunes_removed_and_reuses_unchanged_inodes(self):
        r1 = self.run_delta("a" * 32, {"a/1.mp4": b"v1"}, {"browser/index.json": '{"v":1}'})
        self.assertTrue(r1["published"])
        self.assertTrue((self.root / "current").is_dir() and not (self.root / "current").is_symlink())
        self.assertEqual((self.root / "current" / "a" / "1.mp4").read_bytes(), b"v1")
        first_inode = (self.root / "current" / "a" / "1.mp4").stat().st_ino
        self.assertEqual(read_current(self.root)["version_path"], "current")
        self.assertEqual(remote.status(argparse.Namespace(root=self.root, max_files=100, max_bytes=1 << 20))["valid"], True)

        r2 = self.run_delta("b" * 32, {"a/1.mp4": b"v2"}, {"browser/index.json": '{"v":2}'})
        self.assertEqual((self.root / "current" / "a" / "1.mp4").read_bytes(), b"v2")
        self.assertNotEqual((self.root / "current" / "a" / "1.mp4").stat().st_ino, first_inode)
        self.assertEqual(r2["generation"], 2)
        self.assertFalse((self.root / "versions" / r1["revision"]).exists())

        r3 = self.run_delta("c" * 32, {}, {"browser/index.json": '{"v":3}'})
        self.assertFalse((self.root / "current" / "a" / "1.mp4").exists())
        self.assertFalse((self.root / "current" / "a").exists())
        self.assertEqual(r3["removed"], 1)


class StageOneDeploymentContractTests(unittest.TestCase):
    REPO_ROOT = Path(__file__).resolve().parent.parent

    def test_default_max_files_is_two_million_in_remote_and_client(self):
        self.assertEqual(remote.DEFAULT_MAX_FILES, 2_000_000)
        self.assertEqual(client.DEFAULT_MAX_FILES, 2_000_000)

    def test_sudoers_allows_publish_delta_with_expected_arguments(self):
        sudoers = (self.REPO_ROOT / "deploy" / "moenotes-assets.sudoers").read_text(encoding="utf-8")
        self.assertIn(
            "moenotes-assets-deploy ALL=(root) NOPASSWD: /usr/local/sbin/moenotes-assets-publish "
            "publish-delta * --source * --upload-owner moenotes-assets-deploy "
            "--upload-group moenotes-assets-upload --serve-group www-data",
            sudoers,
        )

    def test_install_server_creates_store_cache_directory(self):
        script = (self.REPO_ROOT / "deploy" / "install-server.sh").read_text(encoding="utf-8")
        lines = [line.strip() for line in script.splitlines()]
        self.assertIn('install -d -o "$user" -g "$group" -m 2775 "$root/store-cache"', lines)

    def test_read_current_validates_live_manifest_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pointer = {
                "format": "moenotes.static-current/1",
                "revision": "a" * 64,
                "generation": 1,
                "version_path": "current",
                "manifest_path": "../escape.json",
                "manifest_sha256": "b" * 64,
                "file_count": 1,
                "total_bytes": 1,
            }
            (root / CURRENT_NAME).write_text(json.dumps(pointer), encoding="utf-8")
            with self.assertRaises(ManifestError):
                read_current(root)

