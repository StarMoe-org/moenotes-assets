import argparse
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import client, protocol, remote
from deploy.protocol import CURRENT_NAME, MANIFEST_NAME, ManifestError, _safe_path, read_current


class PathValidationTests(unittest.TestCase):
    def test_rejects_invalid_paths(self):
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


class RemovedLegacySurfaceTests(unittest.TestCase):
    def test_snapshot_publication_surface_is_removed(self):
        self.assertFalse(hasattr(client, "publish"))
        self.assertFalse(hasattr(client, "prepare"))
        self.assertFalse(hasattr(client, "publish_local"))
        for name in ("publish", "_publish_locked", "_set_tree", "_discard_upload", "_repair_failed_upload",
                     "_prune_versions", "_update_current_symlink", "_unchanged_delta", "_assemble_links",
                     "_version_directory", "_summary", "_tree", "_identities", "_remove_store_lock",
                     "_content_addressed_sha"):
            self.assertFalse(hasattr(remote, name), name)
        for name in ("build_manifest", "write_manifest", "read_manifest", "validate_release", "current_document"):
            self.assertFalse(hasattr(protocol, name), name)


class LegacyPointerCompatibilityTests(unittest.TestCase):
    REVISION = "a" * 64

    def _write_legacy(self, root: Path) -> dict:
        manifest = json.dumps({
            "format": "moenotes.static-release/1",
            "revision": self.REVISION,
            "entrypoint": "build.json",
            "file_count": 1,
            "total_bytes": 1,
            "files": [{"path": "build.json", "bytes": 1, "sha256": "c" * 64}],
            "source": "legacy",
        }, sort_keys=True, separators=(",", ":")).encode()
        version = root / "versions" / self.REVISION
        version.mkdir(parents=True)
        (version / MANIFEST_NAME).write_bytes(manifest)
        pointer = {
            "format": "moenotes.static-current/1",
            "revision": self.REVISION,
            "generation": 1,
            "version_path": f"versions/{self.REVISION}",
            "manifest_path": f"versions/{self.REVISION}/{MANIFEST_NAME}",
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "file_count": 1,
            "total_bytes": 1,
        }
        (root / CURRENT_NAME).write_text(json.dumps(pointer), encoding="utf-8")
        return pointer

    def test_read_current_and_status_accept_legacy_versions_pointer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pointer = self._write_legacy(root)
            self.assertEqual(read_current(root), pointer)
            args = argparse.Namespace(root=root, max_files=10, max_bytes=1024)
            self.assertEqual(remote.status(args), {"published": True, **pointer, "valid": True})
            (root / "versions" / self.REVISION / MANIFEST_NAME).unlink()
            self.assertFalse(remote.status(args)["valid"])

    def test_legacy_status_rejects_tampered_manifest_digest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._write_legacy(root)
            manifest = root / "versions" / self.REVISION / MANIFEST_NAME
            manifest.write_bytes(manifest.read_bytes() + b"\n")
            args = argparse.Namespace(root=root, max_files=10, max_bytes=1024)
            with self.assertRaisesRegex(ManifestError, "digest mismatch"):
                remote.status(args)

    def test_read_current_rejects_legacy_pointer_with_mismatched_manifest_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pointer = self._write_legacy(root)
            pointer["manifest_path"] = "versions/other/manifest.json"
            (root / CURRENT_NAME).write_text(json.dumps(pointer), encoding="utf-8")
            with self.assertRaises(ManifestError):
                read_current(root)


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
            ssh_cmd = calls[0]
            self.assertIn("ConnectTimeout=30", ssh_cmd)
            self.assertIn("ServerAliveInterval=30", ssh_cmd)
            self.assertIn("ServerAliveCountMax=6", ssh_cmd)
            rsync_cmd = calls[1]
            self.assertIn("-z", rsync_cmd)
            self.assertIn("-rltO", rsync_cmd)
            self.assertNotIn("-rltp", rsync_cmd)
            self.assertIn("--timeout=180", rsync_cmd)
            self.assertNotIn("-c", rsync_cmd)
            ssh_arg = rsync_cmd[rsync_cmd.index("-e") + 1]
            self.assertIn("ConnectTimeout=30", ssh_arg)
            self.assertIn("ServerAliveInterval=30", ssh_arg)
            self.assertIn("ServerAliveCountMax=6", ssh_arg)
            self.assertFalse(any(arg == "--link-dest" or arg.startswith("--link-dest=") for arg in rsync_cmd))
            self.assertFalse(any(arg.startswith("/mnt/storage/moenotes-assets/versions") for arg in rsync_cmd))

    def test_force_repair_skips_preflight_and_checksums_existing_staging(self):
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
                    force_repair=True,
                ))
            rsync_cmd = calls[0]
            self.assertIn("-c", rsync_cmd)
            self.assertIn("--timeout=180", rsync_cmd)
            self.assertIn("-rltO", rsync_cmd)
            self.assertTrue(calls[1][-1].startswith("repair-delta "))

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
        for command in (*cmds, pull, pull_all):
            with self.subTest(command=command[-1]):
                self.assertIn("--timeout=180", command)
                ssh_str = command[command.index("-e") + 1]
                self.assertIn("ConnectTimeout=30", ssh_str)
                self.assertIn("ServerAliveInterval=30", ssh_str)
                self.assertIn("ServerAliveCountMax=6", ssh_str)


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

    def test_live_publish_migrates_legacy_versions_pointer_without_touching_old_tree(self):
        legacy = LegacyPointerCompatibilityTests()
        legacy._write_legacy(self.root)
        old_manifest = (self.root / "versions" / legacy.REVISION / MANIFEST_NAME).read_bytes()
        result = self.run_delta("d" * 32, {"a/1.mp4": b"v1"}, {"browser/index.json": '{"v":1}'})
        self.assertTrue(result["published"])
        pointer = read_current(self.root)
        self.assertEqual(pointer["version_path"], "current")
        self.assertEqual(pointer["generation"], 2)
        self.assertEqual((self.root / "versions" / legacy.REVISION / MANIFEST_NAME).read_bytes(), old_manifest)
        self.assertTrue((self.root / "current").is_dir() and not (self.root / "current").is_symlink())
        self.assertEqual(remote.status(argparse.Namespace(root=self.root, max_files=100, max_bytes=1 << 20))["valid"], True)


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


if __name__ == "__main__":
    unittest.main()

