"""M7 tests: SHA-256 seed migration, independent incremental story pool producer and rsync push command."""
from __future__ import annotations

import gzip
import hashlib
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from deploy.seed_story_pool import build_pool_push_rsync_cmd, main as seed_story_pool_main, seed_story_pool
from updater.story_pool import (
    POOL_READY_FORMAT,
    build_pool_pull_rsync_cmd,
    build_pool_push_rsync_commands,
    main as story_pool_main,
    sync_public_story_meta,
)
from updater.story_pool_producer import (
    build_release_story_specs,
    default_story_builder,
    main as story_pool_producer_main,
    produce_story_pool,
)
from updater.source import AssetSource

SITE_PREFIX = "/moenotes"


def _blob(payload: bytes, ext: str = "json", compress: bool = False):
    sha = hashlib.sha256(payload).hexdigest()
    if compress:
        wire = gzip.compress(payload, mtime=0)
        path = f"assets/{sha}.{ext}.gz"
    else:
        wire = payload
        path = f"assets/{sha}.{ext}"
    desc = {"asset": path, "size": len(payload)}
    if compress:
        desc["stored"] = len(wire)
    return path, desc, wire


class _MockOriginHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler signature
        pass

    def do_GET(self):
        with self.server.lock:
            self.server.requests.append(self.path)
        body = self.server.routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _MockOrigin:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOriginHandler)
        self.server.routes = {}
        self.server.requests = []
        self.server.lock = threading.Lock()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def root(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{SITE_PREFIX}"

    def put(self, rel_path: str, value) -> None:
        data = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
        self.server.routes[f"{SITE_PREFIX}/{rel_path}"] = data

    def put_asset(self, path: str, wire: bytes) -> None:
        self.server.routes[f"{SITE_PREFIX}/{path}"] = wire

    def asset_requests(self) -> list[str]:
        with self.server.lock:
            return [p for p in self.server.requests if "/assets/" in p]


def _build_fixture(origin: _MockOrigin) -> dict:
    # Shared runtime blobs (also shared by Overlay + model to verify cross-story dedup).
    stage_path, stage_desc, stage_wire = _blob(b'{"stage":"adv_bkg_01"}', "json", compress=True)
    origin.put_asset(stage_path, stage_wire)
    voice_path, voice_desc, voice_wire = _blob(b"FAKE-M4A-VOICE-BYTES" * 10, "m4a", compress=False)
    origin.put_asset(voice_path, voice_wire)

    # Model manifest with a shared model shader blob and a split parts model file.
    model_tex_path, model_tex_desc, model_tex_wire = _blob(b"PNG-MODEL-TEXTURE", "png", compress=False)
    origin.put_asset(model_tex_path, model_tex_wire)
    origin.put("models/adv_live2d_test.json", {
        "format": 3,
        "id": "adv_live2d_test",
        "files": {"moc3": model_tex_desc},
    })

    # 4-tuple gzip parts (and 2/3-tuple variants) on a split JSON logical file.
    p0_path, p0_desc, p0_wire = _blob(b'{"a":1}', "json", compress=True)
    p1_path, p1_desc, p1_wire = _blob(b'{"b":2}', "json", compress=True)
    origin.put_asset(p0_path, p0_wire)
    origin.put_asset(p1_path, p1_wire)
    parts_entry = {
        "size": 14,
        "parts": [
            ["a", p0_desc["asset"], p0_desc["size"], p0_desc["stored"]],
            ["b", p1_desc["asset"], p1_desc["size"]],
        ],
    }

    # Dead/bloat blobs that are never served; if the seeder tried to fetch them it would 404 and fail the story!
    dead_sha = hashlib.sha256(b"DEAD-BLOAT").hexdigest()
    bloat_files = {
        "sources/foo.json": {"asset": f"assets/{dead_sha}.json.gz", "size": 10, "stored": 20},
        "story/10001.json": {"asset": f"assets/{dead_sha}.json", "size": 10},
        "resources/text.json": {"asset": f"assets/{dead_sha}.json", "size": 10},
    }

    # 1. Valid ADV story 10001
    adv_manifest = {
        "format": "ournotes.story-manifest/2",
        "root": "../",
        "advId": 10001,
        "story": {"advId": 10001, "asset": "adv_script_test_10001", "playbackMode": 0},
        "playbackMode": 0,
        "models": {"adv_live2d_test": "models/adv_live2d_test.json"},
        "files": {
            "story.json": stage_desc,
            "audio/voice.m4a": voice_desc,
            "ui/ui.json": parts_entry,
            **bloat_files,
        },
        "languages": {"ja": {"files": {"ui/fonts.json": stage_desc}}, "zh-Hant": {"files": {"ui/fonts.json": stage_desc}}},
        "bloatDebugDump": "x" * 5000,
    }
    origin.put("stories/10001.json", adv_manifest)

    # 2. Valid Overlay story 10200 (playbackMode=1, hostKind="afterlive")
    host_path, host_desc, host_wire = _blob(b'{"kind":"afterlive"}', "json", compress=True)
    simple_ui_path, simple_ui_desc, simple_ui_wire = _blob(b'{"simple":"ui"}', "json", compress=True)
    fonts_path, fonts_desc, fonts_wire = _blob(b'{"fonts":1}', "json", compress=True)
    lang_path, lang_desc, lang_wire = _blob(b'{"language":"ja"}', "json", compress=True)
    for p, w in [(host_path, host_wire), (simple_ui_path, simple_ui_wire), (fonts_path, fonts_wire), (lang_path, lang_wire)]:
        origin.put_asset(p, w)
    overlay_manifest = {
        "format": "ournotes.story-manifest/2",
        "root": "../",
        "advId": 10200,
        "story": {"advId": 10200, "asset": "adv_script_overlay_10200", "playbackMode": 1},
        "models": {},
        "files": {"story.json": stage_desc, "host/host.json": host_desc, "ui/languages.json": lang_desc},
        "languages": {
            lang: {"files": {"ui/simple/ui.json": simple_ui_desc, "ui/simple/fonts.json": fonts_desc}}
            for lang in ("ja", "en")
        },
        "host": {"kind": "afterlive", "doc": "host/host.json", "ui": "ui/simple/ui.json"},
    }
    origin.put("stories/10200.json", overlay_manifest)

    # 3. Bad SHA-256 story 20001 (same wire length, wrong digest)
    good_raw = b"12345678"
    bad_raw = b"abcdefgh"
    bad_sha_path = f"assets/{hashlib.sha256(good_raw).hexdigest()}.bin"
    origin.put_asset(bad_sha_path, bad_raw)
    origin.put("stories/20001.json", {
        "format": "ournotes.story-manifest/2", "advId": 20001,
        "files": {"story.json": {"asset": bad_sha_path, "size": 8}}, "languages": {},
    })

    # 4. Truncated body story 20002
    trunc_raw = b"A" * 4096
    trunc_path = f"assets/{hashlib.sha256(trunc_raw).hexdigest()}.png"
    origin.put_asset(trunc_path, trunc_raw[:512])
    origin.put("stories/20002.json", {
        "format": "ournotes.story-manifest/2", "advId": 20002,
        "files": {"bg.png": {"asset": trunc_path, "size": len(trunc_raw)}}, "languages": {},
    })

    # 5. `stored` length mismatch on gzip blob story 20003 (gzip + inner SHA valid, wire `stored` wrong)
    gz_path, gz_desc, gz_wire = _blob(b'{"stored":"check"}', "json", compress=True)
    origin.put_asset(gz_path, gz_wire)
    origin.put("stories/20003.json", {
        "format": "ournotes.story-manifest/2", "advId": 20003,
        "files": {"ui/x.json": {**gz_desc, "stored": len(gz_wire) + 37}}, "languages": {},
    })

    # 6. Overlay missing ui/simple/ui.json
    origin.put("stories/20201.json", {
        "format": "ournotes.story-manifest/2", "advId": 20201,
        "files": {"host/host.json": host_desc, "ui/languages.json": lang_desc},
        "languages": {"ja": {"files": {"ui/simple/fonts.json": fonts_desc}}},
        "host": {"kind": "home", "doc": "host/host.json", "ui": "ui/simple/ui.json"},
    })

    # 7. Overlay missing host/host.json
    origin.put("stories/20202.json", {
        "format": "ournotes.story-manifest/2", "advId": 20202,
        "files": {"ui/languages.json": lang_desc},
        "languages": {"ja": {"files": {"ui/simple/ui.json": simple_ui_desc, "ui/simple/fonts.json": fonts_desc}}},
        "host": {"kind": "home", "doc": "host/host.json", "ui": "ui/simple/ui.json"},
    })

    # 8. Overlay missing host metadata object despite files present
    origin.put("stories/20203.json", {
        "format": "ournotes.story-manifest/2", "advId": 20203,
        "files": {"host/host.json": host_desc, "ui/languages.json": lang_desc,
                  "ui/simple/ui.json": simple_ui_desc, "ui/simple/fonts.json": fonts_desc},
        "languages": {},
    })

    entries = [
        {"id": "10001", "advId": 10001, "manifest": "stories/10001.json", "asset": "adv_script_test_10001",
         "playbackMode": 0, "languages": ["ja", "zh-Hant"], "title": "Valid ADV"},
        {"id": "10200", "advId": 10200, "manifest": "stories/10200.json", "asset": "adv_script_overlay_10200",
         "playbackMode": 1, "languages": ["ja", "en"], "title": "Valid Afterlive Overlay"},
        *[{"advId": aid, "manifest": f"stories/{aid}.json", "playbackMode": 1 if aid >= 20200 else 0, "languages": ["ja"]}
          for aid in (20001, 20002, 20003, 20201, 20202, 20203)],
    ]
    origin.put("stories.json", {"format": "ournotes.stories/1", "stories": entries})
    return {
        "expected_ready": [10001, 10200],
        "corrupt_ids": [20001, 20002, 20003, 20201, 20202, 20203],
        "dead_asset_prefix": f"assets/{dead_sha}",
        "blob_paths": [stage_path, voice_path, model_tex_path, p0_path, p1_path, host_path, simple_ui_path, fonts_path, lang_path],
        "bad_sha_path": bad_sha_path,
        "parts_entry": parts_entry,
    }


class StoryPoolSeedTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.pool_dir = Path(self._temp.name) / "pool"

    def test_seed_layout_closure_bloat_overlay_and_corrupt_rejection(self):
        with _MockOrigin() as origin:
            fixture = _build_fixture(origin)
            summary = seed_story_pool(origin.root, self.pool_dir, "tw", workers=4)

            self.assertEqual(summary["region"], "tw")
            self.assertEqual(summary["attempted"], 8)
            self.assertEqual(summary["ready"], 2)
            self.assertEqual(summary["failed"], 6)
            self.assertGreater(summary["blobsWritten"], 0)
            self.assertEqual({f["advId"] for f in summary["failures"]}, set(fixture["corrupt_ids"]))

            story_pool = self.pool_dir / "story-pool"
            ready = json.loads((story_pool / "internal" / "pool-ready-tw.json").read_text(encoding="utf-8"))
            self.assertEqual(ready["format"], POOL_READY_FORMAT)
            self.assertEqual(ready["region"], "tw")
            self.assertEqual(ready["count"], 2)
            self.assertEqual([row["advId"] for row in ready["stories"]], [10001, 10200])
            overlay_row = next(row for row in ready["stories"] if row["advId"] == 10200)
            self.assertEqual(overlay_row["playbackMode"], 1)
            self.assertEqual(overlay_row["asset"], "adv_script_overlay_10200")

            # Internal thin manifests exist ONLY under internal/, never in public dirs.
            self.assertFalse((story_pool / "stories").exists())
            for rel in ("pool-ready-tw.json", "manifests/tw/10001.json", "manifests/tw/10200.json"):
                self.assertTrue((story_pool / "internal" / rel).is_file(), rel)
            # Browser-readable public mirrors exist alongside internal/ and never expose producer-state.
            for rel in ("pool-ready-tw.json", "manifests/tw/10001.json", "manifests/tw/10200.json"):
                self.assertEqual((story_pool / "meta" / rel).read_bytes(), (story_pool / "internal" / rel).read_bytes())
            self.assertFalse((story_pool / "meta" / "producer-state.json").exists())
            self.assertFalse((story_pool / "meta" / "internal").exists())
            for corrupt_id in fixture["corrupt_ids"]:
                self.assertFalse((story_pool / "internal" / "manifests" / "tw" / f"{corrupt_id}.json").exists())

            # Model manifest copied atomically under models/.
            self.assertTrue((story_pool / "models" / "adv_live2d_test.json").is_file())

            # Thin manifest shape, parts preserved, dead/bloat stripped, kind="afterlive" preserved.
            adv_thin = json.loads((story_pool / "internal" / "manifests" / "tw" / "10001.json").read_text(encoding="utf-8"))
            self.assertEqual(adv_thin["format"], "ournotes.story-manifest/2")
            self.assertEqual(adv_thin["root"], "../")
            self.assertEqual(adv_thin["advId"], 10001)
            self.assertEqual(adv_thin["asset"], "adv_script_test_10001")
            self.assertEqual(adv_thin["playbackMode"], 0)
            self.assertNotIn("bloatDebugDump", adv_thin)
            for bloat_key in ("sources/foo.json", "story/10001.json", "resources/text.json"):
                self.assertNotIn(bloat_key, adv_thin["files"])
            self.assertEqual(adv_thin["files"]["ui/ui.json"]["parts"][0][0:2], fixture["parts_entry"]["parts"][0][0:2])
            self.assertEqual(len(adv_thin["files"]["ui/ui.json"]["parts"][0]), 4)

            overlay_thin = json.loads((story_pool / "internal" / "manifests" / "tw" / "10200.json").read_text(encoding="utf-8"))
            self.assertEqual(overlay_thin["playbackMode"], 1)
            self.assertEqual(overlay_thin["host"], {"kind": "afterlive", "doc": "host/host.json", "ui": "ui/simple/ui.json"})

            # Pool assets only contain verified referenced blobs (no corrupt / bloat / partial temp files).
            pool_asset_names = {f"assets/{p.name}" for p in (story_pool / "assets").iterdir()}
            self.assertFalse(any(p.name.startswith(".") and p.suffix == ".tmp" for p in (story_pool / "assets").iterdir()))
            self.assertEqual(pool_asset_names, set(fixture["blob_paths"]))
            self.assertNotIn(fixture["bad_sha_path"], pool_asset_names)
            self.assertFalse(any(p.startswith(fixture["dead_asset_prefix"]) for p in pool_asset_names))

            # Second run idempotent: 0 asset blob re-downloads, all skipped.
            origin.server.requests.clear()
            summary2 = seed_story_pool(origin.root, self.pool_dir, "tw", workers=1)
            valid_urls = {f"{SITE_PREFIX}/{bp}" for bp in fixture["blob_paths"]}
            redownloaded_valid = [url for url in origin.asset_requests() if url in valid_urls]
            self.assertEqual(redownloaded_valid, [])
            self.assertEqual(summary2["blobsWritten"], 0)
            self.assertGreater(summary2["blobsSkipped"], 0)
            self.assertEqual(summary2["ready"], 2)
            self.assertEqual(summary2["failed"], 6)

            # Corrupting a local pool blob gets self-healed with re-verified bytes on next run.
            victim = story_pool / fixture["blob_paths"][0]
            victim.write_bytes(b"corrupted-local-copy")
            summary3 = seed_story_pool(origin.root, self.pool_dir, "tw", workers=1)
            self.assertEqual(summary3["ready"], 2)
            self.assertGreaterEqual(summary3["blobsWritten"], 1)


class StoryPoolProducerTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.pool_dir = Path(self._temp.name) / "pool"

    def test_incremental_skip_rebuild_and_failure_preserves_ready(self):
        with _MockOrigin() as origin:
            _build_fixture(origin)
            state_calls: list[int] = []

            def counting_builder(spec, work_dir):
                state_calls.append(spec["advId"])
                return origin.root

            specs = [
                {"advId": 10001, "region": "tw", "clientVersion": "1.0", "resourceSnapshot": "snap-a",
                 "playbackMode": 0, "sourceRoot": origin.root},
                {"advId": 10200, "region": "tw", "clientVersion": "1.0", "resourceSnapshot": "snap-a",
                 "playbackMode": 1, "sourceRoot": origin.root},
            ]

            s1 = produce_story_pool(specs, self.pool_dir, "tw", builder=counting_builder)
            self.assertEqual((s1["rebuilt"], s1["skipped"], s1["failed"]), (2, 0, 0))
            self.assertEqual(sorted(state_calls), [10001, 10200])
            state_path = self.pool_dir / "story-pool" / "internal" / "producer-state.json"
            self.assertTrue(state_path.is_file())
            state1 = json.loads(state_path.read_text(encoding="utf-8"))

            # Unchanged fingerprints: builder never invoked.
            state_calls.clear()
            s2 = produce_story_pool(specs, self.pool_dir, "tw", builder=counting_builder)
            self.assertEqual((s2["rebuilt"], s2["skipped"], s2["failed"]), (0, 2, 0))
            self.assertEqual(state_calls, [])
            self.assertTrue(produce_story_pool(specs, self.pool_dir, "tw")["skipped"] == 2)  # default builder path

            # Snapshot change on one story rebuilds only that one.
            changed = [dict(specs[0], resourceSnapshot="snap-b"), specs[1]]
            s3 = produce_story_pool(changed, self.pool_dir, "tw", builder=counting_builder)
            self.assertEqual((s3["rebuilt"], s3["skipped"], s3["failed"]), (1, 1, 0))
            self.assertEqual(state_calls, [10001])

            # Builder failure on a previously ready story preserves its prior ready entry, manifest and fingerprint.
            ready_before = (self.pool_dir / "story-pool" / "internal" / "pool-ready-tw.json").read_bytes()
            manifest_before = (self.pool_dir / "story-pool" / "internal" / "manifests" / "tw" / "10001.json").read_bytes()
            state_before = json.loads(state_path.read_text(encoding="utf-8"))

            def failing_builder(spec, work_dir):
                raise RuntimeError("simulated nnnotes build failure")

            broken = [dict(specs[0], resourceSnapshot="snap-c"), specs[1]]
            s4 = produce_story_pool(broken, self.pool_dir, "tw", builder=failing_builder)
            self.assertEqual(s4["failed"], 1)
            self.assertEqual(s4["skipped"], 1)
            self.assertEqual((self.pool_dir / "story-pool" / "internal" / "pool-ready-tw.json").read_bytes(), ready_before)
            self.assertEqual((self.pool_dir / "story-pool" / "internal" / "manifests" / "tw" / "10001.json").read_bytes(), manifest_before)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), state_before)

            # Bad verification via producer (corrupt source) also keeps prior ready row.
            origin.put_asset(_blob(b'{"stage":"adv_bkg_01"}', "json", compress=True)[0], b"corrupt-new-wire")
            failing_verify = [dict(specs[0], resourceSnapshot="snap-d"), specs[1]]
            # Note: blob already in pool with matching SHA is validly skipped; force brand new blob sha for verify failure.
            raw_new = b"brand-new-stage-content"
            new_asset = f"assets/{hashlib.sha256(raw_new).hexdigest()}.json"
            origin.put("stories/10001.json", {
                "format": "ournotes.story-manifest/2", "advId": 10001,
                "files": {"story.json": {"asset": new_asset, "size": len(raw_new) + 10}}, "languages": {},
            })
            s5 = produce_story_pool(failing_verify, self.pool_dir, "tw", builder=counting_builder)
            self.assertEqual(s5["failed"], 1)
            ready_now = json.loads((self.pool_dir / "story-pool" / "internal" / "pool-ready-tw.json").read_text(encoding="utf-8"))
            self.assertEqual([row["advId"] for row in ready_now["stories"]], [10001, 10200])
            self.assertEqual((self.pool_dir / "story-pool" / "internal" / "manifests" / "tw" / "10001.json").read_bytes(), manifest_before)

            # Pre-built local site directory ingestion through default builder adapter.
            local_site = Path(self._temp.name) / "prebuilt-site"
            local_site.mkdir(parents=True, exist_ok=True)
            # Materialize a small local site (10003) on disk to verify local path ingestion.
            raw_local = b'{"local":true}'
            local_asset_path, local_desc, _ = _blob(raw_local, "json", compress=True)
            (local_site / "assets").mkdir(parents=True, exist_ok=True)
            (local_site / local_asset_path).write_bytes(gzip.compress(raw_local, mtime=0))
            (local_site / "stories").mkdir(parents=True, exist_ok=True)
            (local_site / "stories" / "10003.json").write_text(json.dumps({
                "format": "ournotes.story-manifest/2", "advId": 10003,
                "files": {"story.json": local_desc}, "languages": {"ja": {"files": {}}},
            }), encoding="utf-8")
            s6 = produce_story_pool(
                [{"advId": 10003, "region": "tw", "clientVersion": "1.0", "resourceSnapshot": "s1",
                  "playbackMode": 0, "siteDir": str(local_site)}],
                self.pool_dir, "tw", builder=default_story_builder,
            )
            self.assertEqual(s6["failed"], 0)
            self.assertEqual(s6["rebuilt"], 1)


class PoolPushRsyncCmdTests(unittest.TestCase):
    def test_pool_push_cmd_flags_and_targets(self):
        cmd = build_pool_push_rsync_cmd(
            Path("/srv/pool"), "story-pool/assets/", host="109.110.170.39",
            user="moenotes-assets-deploy", identity="/secrets/deploy.key", known_hosts="/secrets/known_hosts",
        )
        self.assertEqual(cmd[0], "rsync")
        self.assertIn("--ignore-existing", cmd)
        self.assertIn("--rsync-path=pool-push", cmd)
        self.assertNotIn("--delete", cmd)
        self.assertFalse(any(arg.startswith("--delete") for arg in cmd))
        self.assertNotIn("--exclude", " ".join(cmd))
        ssh_str = cmd[cmd.index("-e") + 1]
        self.assertIn("BatchMode=yes", ssh_str)
        self.assertIn("IdentitiesOnly=yes", ssh_str)
        self.assertIn("StrictHostKeyChecking=yes", ssh_str)
        self.assertIn("ConnectTimeout=30", ssh_str)
        self.assertIn("ServerAliveInterval=30", ssh_str)
        self.assertIn("ServerAliveCountMax=6", ssh_str)
        self.assertIn("--timeout=180", cmd)
        self.assertIn("UserKnownHostsFile=/secrets/known_hosts", ssh_str)
        self.assertIn("GlobalKnownHostsFile=/dev/null", ssh_str)
        self.assertIn("/secrets/deploy.key", ssh_str)
        self.assertIn("moenotes-assets-deploy@109.110.170.39:./story-pool/assets/", cmd[-1])
        self.assertIn("story-pool/assets", cmd[-2])

        all_cmds = build_pool_push_rsync_commands(
            Path("/srv/pool"), host="109.110.170.39", identity="key", known_hosts="kh",
        )
        self.assertEqual(len(all_cmds), 5)
        self.assertIn("--ignore-existing", all_cmds[0])
        self.assertTrue(all_cmds[0][-1].endswith(":./story-pool/assets/"))
        self.assertIn("--ignore-existing", all_cmds[1])
        self.assertTrue(all_cmds[1][-1].endswith(":./story-pool/packs/"))
        self.assertTrue(all_cmds[2][-1].endswith(":./story-pool/models/"))
        self.assertTrue(all_cmds[3][-1].endswith(":./story-pool/meta/"))
        self.assertTrue(all_cmds[4][-1].endswith(":./story-pool/internal/"))
        for cmd in all_cmds[2:]:
            self.assertNotIn("--ignore-existing", cmd)
        for one in all_cmds:
            self.assertIn("--rsync-path=pool-push", one)
            self.assertIn("--timeout=180", one)
            self.assertFalse(any(arg.startswith("--delete") for arg in one))
            self.assertTrue(one[-1].endswith(":./story-pool/" + one[-1].split(":./story-pool/")[1]))

        pull = build_pool_pull_rsync_cmd(
            Path("/srv/pool"), host="109.110.170.39", identity="key", known_hosts="kh",
        )
        self.assertIn("--rsync-path=pool-pull", pull)
        self.assertIn("--timeout=180", pull)
        self.assertIn("--exclude=/story-pool/assets/", pull)
        self.assertIn("--exclude=/story-pool/packs/", pull)
        self.assertIn("moenotes-assets-deploy@109.110.170.39:./story-pool", pull)
        self.assertNotIn("--rsync-path=pool-push", pull)
        pull_ssh = pull[pull.index("-e") + 1]
        self.assertIn("ConnectTimeout=30", pull_ssh)
        self.assertIn("ServerAliveInterval=30", pull_ssh)
        self.assertIn("ServerAliveCountMax=6", pull_ssh)

        with self.assertRaises(Exception):
            build_pool_push_rsync_cmd(Path("/srv/pool"), "../escape", host="109.110.170.39")


class PublicMetaSyncTests(unittest.TestCase):
    def test_sync_meta_restores_deleted_public_meta_and_exports_field_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            internal = pool_dir / "story-pool" / "internal"
            (internal / "manifests" / "tw").mkdir(parents=True)
            (internal / "media-maps" / "tw").mkdir(parents=True)
            ready = {"format": POOL_READY_FORMAT, "region": "tw", "count": 1,
                     "stories": [{"advId": 10001, "asset": "a"}]}
            (internal / "pool-ready-tw.json").write_text(json.dumps(ready), encoding="utf-8")
            thin = {"format": "ournotes.story-manifest/2", "advId": 10001, "files": {}, "models": {}}
            (internal / "manifests" / "tw" / "10001.json").write_text(json.dumps(thin), encoding="utf-8")
            mm = {"format": "moenotes.story-media-map/1", "advId": 10001}
            (internal / "media-maps" / "tw" / "10001.json").write_text(json.dumps(mm), encoding="utf-8")
            # Reject traversal-like or non-numeric names and private producer state.
            (internal / "manifests" / "tw" / "bad.json").write_text("{}", encoding="utf-8")
            (internal / "producer-state.json").write_text("{}", encoding="utf-8")

            adv_cs = Path(__file__).resolve().parents[1] / "CSharp" / "AdvStory.cs"
            rc = story_pool_main([
                "sync-meta", "--pool-dir", str(pool_dir), "--adv-story-cs", str(adv_cs),
            ])
            self.assertEqual(rc, 0)
            meta = pool_dir / "story-pool" / "meta"
            self.assertEqual(json.loads((meta / "pool-ready-tw.json").read_text()), ready)
            self.assertEqual(json.loads((meta / "manifests" / "tw" / "10001.json").read_text()), thin)
            self.assertEqual(json.loads((meta / "media-maps" / "tw" / "10001.json").read_text()), mm)
            self.assertFalse((meta / "manifests" / "tw" / "bad.json").exists())
            self.assertFalse((meta / "producer-state.json").exists())
            field_map = json.loads((meta / "adv-field-map.json").read_text(encoding="utf-8"))
            self.assertEqual(field_map["format"], "moenotes.adv-field-map/1")
            self.assertEqual(len(field_map["commands"]), 68)

            # Simulate an already-running seed directory whose meta/ was wiped: sync-meta repopulates in one pass.
            import shutil
            shutil.rmtree(meta)
            summary = sync_public_story_meta(pool_dir)
            self.assertEqual(summary["manifests"], 1)
            self.assertTrue((meta / "pool-ready-tw.json").is_file())


class BuildReleaseSpecsTests(unittest.TestCase):
    def test_build_release_story_specs_plans_catalogs_and_maps_regional_roots(self):
        from contextlib import contextmanager
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            master, apk, pool_dir = base / "master", base / "apk", base / "pool"
            master.mkdir(); apk.mkdir()
            (master / "current_version.json").write_text(json.dumps({"regions": {"tw": {"version": "9"}}}))
            built = base / "built"
            (built / "jp").mkdir(parents=True)
            (built / "stories.json").write_text(json.dumps({
                "format": "ournotes.stories/1",
                "stories": [{"id": "101", "manifest": "stories/101.json", "asset": "a"}],
            }))
            (built / "jp" / "stories.json").write_text(json.dumps({
                "format": "ournotes.stories/1",
                "stories": [{"id": "201", "manifest": "stories/201.json", "asset": "b", "playbackMode": 1}],
            }))
            from updater.story_pool import StoryPoolIngester
            ing = StoryPoolIngester(pool_dir)
            ing.update_pool_ready("tw", {555: {"advId": 555}, 777: {"advId": 777}})
            ing.update_pool_ready("jp", {777: {"advId": 777}})

            calls = {"plans": [], "build": None}

            class FakeSource:
                def plan_catalog(self, region, locale, skip_stories=False):
                    calls["plans"].append((region, locale))
                    return {}

                def build_stories(self, **kwargs):
                    calls["build"] = kwargs
                    return {"path": str(built), "story_count": 2}

            @contextmanager
            def opener(assembly, config):
                yield FakeSource()

            specs = build_release_story_specs(
                pool_dir, ["tw", "jp"], max_stories=5, master_root=master, apk_data=apk,
                assembly="asm.dll", config="cfg.toml", source_opener=opener,
            )
            self.assertEqual(calls["plans"], [("tw", "zh-Hant"), ("tw", "zh-Hans"), ("jp", "ja")])
            # With skip_tw_covered_jp=True (default), tw-ready IDs are already covered for both regions and skipped.
            self.assertEqual(calls["build"], {
                "story_skip_ids": [555, 777], "story_batch_limit": 5, "story_regions": ["tw", "jp"],
                "isolate_story_errors": True,
            })
            self.assertEqual({(s["region"], s["advId"]) for s in specs}, {("tw", 101), ("jp", 201)})
            self.assertEqual(specs[0]["siteDir"], str(built.resolve()))
            self.assertEqual(specs[1]["siteDir"], str((built / "jp").resolve()))

            # With skip_tw_covered_jp=False, only IDs ready in EVERY selected region are skipped (555 is missing in jp).
            build_release_story_specs(
                pool_dir, ["tw", "jp"], max_stories=5, master_root=master, apk_data=apk,
                assembly="asm.dll", config="cfg.toml", source_opener=opener, skip_tw_covered_jp=False,
            )
            self.assertEqual(calls["build"], {
                "story_skip_ids": [777], "story_batch_limit": 5, "story_regions": ["tw", "jp"],
                "isolate_story_errors": True,
            })

            # JP-only run plans ONLY the JP catalog scope and passes story_regions=["jp"] to C#.
            calls["plans"].clear()
            jp_only = build_release_story_specs(
                pool_dir, ["jp"], max_stories=5, master_root=master, apk_data=apk,
                assembly="asm.dll", config="cfg.toml", source_opener=opener,
            )
            self.assertEqual(calls["plans"], [("jp", "ja")])
            self.assertEqual(calls["build"]["story_regions"], ["jp"])
            self.assertEqual({(s["region"], s["advId"]) for s in jp_only}, {("jp", 201)})


class StoryPoolExitAndScopeTests(unittest.TestCase):
    def test_source_build_stories_passes_optional_story_regions(self):
        payload = json.dumps({
            "story_count": 0, "story_models": 0, "path": None, "story_ids": [], "story_deferred": [],
        }) + "\n"

        class Process:
            def __init__(self):
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(payload)

        proc = Process()
        AssetSource(proc).build_stories(story_batch_limit=5, story_regions=["jp"])
        sent = json.loads(proc.stdin.getvalue())
        self.assertEqual(sent["story_regions"], ["jp"])

        proc2 = Process()
        AssetSource(proc2).build_stories(story_batch_limit=5)
        self.assertNotIn("story_regions", json.loads(proc2.stdin.getvalue()))
        self.assertNotIn("isolate_story_errors", json.loads(proc2.stdin.getvalue()))

        proc3 = Process()
        AssetSource(proc3).build_stories(story_batch_limit=5, isolate_story_errors=True)
        self.assertTrue(json.loads(proc3.stdin.getvalue())["isolate_story_errors"])

    def test_producer_from_release_forwards_story_failures_and_exits_1_after_sync_push(self):
        from contextlib import contextmanager, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            master, apk = base / "master", base / "apk"
            master.mkdir(); apk.mkdir()
            (master / "current_version.json").write_text(json.dumps({"regions": {"jp": {"version": "1"}}}))
            built = base / "built"
            built.mkdir()
            (built / "stories.json").write_text(json.dumps({
                "stories": [{"id": "10029", "manifest": "stories/10029.json"}],
            }))
            build_kwargs = {}

            class FakeSource:
                def plan_catalog(self, region, locale, skip_stories=False):
                    return {}

                def build_stories(self, **kwargs):
                    build_kwargs.update(kwargs)
                    return {
                        "path": str(built), "story_count": 1,
                        "story_failures": [{
                            "id": 10028, "region": "jp",
                            "error": "frame_letterbox_in: unresolved or ambiguous binding path CRC 2398320530",
                        }],
                    }

            @contextmanager
            def fake_opener(assembly, config):
                yield FakeSource()

            fake_summary = {"failed": 0, "failures": [], "ready": 1, "rebuilt": 1, "skipped": 0, "attempted": 1}
            out = io.StringIO()
            with mock.patch("updater.source.open_source", fake_opener), \
                    mock.patch("updater.story_pool_producer.produce_story_pool", return_value=dict(fake_summary)) as produce, \
                    mock.patch("updater.story_pool_producer.sync_public_story_meta", return_value={}) as sync_meta, \
                    mock.patch("updater.story_pool_producer.push_story_pool", return_value={"commands": 1}) as push, \
                    redirect_stdout(out):
                rc = story_pool_producer_main([
                    "--pool-dir", str(base / "pool"), "--from-release", "--regions", "jp",
                    "--master-root", str(master), "--apk-data", str(apk), "--config", "c.toml",
                    "--sync-meta", "--push", "--host", "example.invalid",
                ])
            self.assertEqual(rc, 1)
            self.assertTrue(build_kwargs["isolate_story_errors"])
            self.assertTrue(produce.called)
            self.assertTrue(sync_meta.called)
            self.assertTrue(push.called)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(len(summary["failures"]), 1)
            self.assertEqual(summary["failures"][0]["advId"], 10028)
            self.assertEqual(summary["failures"][0]["id"], 10028)
            self.assertEqual(summary["failures"][0]["region"], "jp")

    def test_seed_main_exit_codes_0_1_and_fatal_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = ["--source", str(Path(tmp) / "missing-site"), "--pool-dir", tmp, "--region", "tw"]
            # Fatal: source stories.json cannot be fetched (or raises inside seed_story_pool).
            self.assertEqual(seed_story_pool_main(base), 2)
            with mock.patch("deploy.seed_story_pool.seed_story_pool", side_effect=RuntimeError("boom")):
                self.assertEqual(seed_story_pool_main(base), 2)
            # Isolated per-story failures keep returning 1.
            with mock.patch("deploy.seed_story_pool.seed_story_pool", return_value={"failed": 2, "ready": 3}):
                self.assertEqual(seed_story_pool_main(base), 1)
            with mock.patch("deploy.seed_story_pool.seed_story_pool", return_value={"failed": 0, "ready": 3}):
                self.assertEqual(seed_story_pool_main(base), 0)

    def test_producer_main_exit_codes_per_story_1_and_fatal_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            specs_path = Path(tmp) / "specs.json"
            specs_path.write_text(json.dumps([{"advId": -1, "region": "tw"}]), encoding="utf-8")
            args = ["--pool-dir", tmp, "--region", "tw", "--specs", str(specs_path)]
            # Invalid story spec fails isolated ingestion validation -> summary.failed == 1 -> exit 1.
            self.assertEqual(story_pool_producer_main(args), 1)
            # Fatal producer error (e.g. C# source crash escaping release_story_specs) -> exit 2.
            with mock.patch("updater.story_pool_producer.produce_story_pool", side_effect=RuntimeError("C# crashed")):
                self.assertEqual(story_pool_producer_main(args), 2)
            with mock.patch("updater.story_pool_producer.release_story_specs", side_effect=RuntimeError("source died")):
                self.assertEqual(story_pool_producer_main([
                    "--pool-dir", tmp, "--from-release", "--regions", "jp",
                    "--master-root", tmp, "--apk-data", tmp, "--config", "c.toml",
                ]), 2)
            # Fatal usage/config errors inside main also return 2 rather than bare SystemExit(1).
            self.assertEqual(story_pool_producer_main(["--pool-dir", tmp, "--from-release"]), 2)

    def test_pool_push_skips_absent_subdirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            internal = pool_dir / "story-pool" / "internal"
            internal.mkdir(parents=True)
            (internal / "pool-ready-tw.json").write_text("{}", encoding="utf-8")
            captured: list[list[str]] = []

            def fake_run(command, check=False):
                files_arg = next(arg for arg in command if arg.startswith("--files-from="))
                captured.append(Path(files_arg.split("=", 1)[1]).read_text(encoding="utf-8").splitlines())
                return mock.Mock(returncode=0)

            with mock.patch("updater.story_pool.subprocess.run", side_effect=fake_run) as run:
                rc = story_pool_main([
                    "push", "--pool-dir", str(pool_dir), "--host", "109.110.170.39",
                    "--identity", "key", "--known-hosts", "kh",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(run.call_count, 1)
            self.assertTrue(run.call_args[0][0][-1].endswith(":./"))
            self.assertTrue(any(arg.startswith("--files-from=") for arg in run.call_args[0][0]))
            self.assertEqual(captured, [["story-pool/internal/pool-ready-tw.json"]])

            # Completely empty pool dir pushes nothing and succeeds without rsync code 23.
            with mock.patch("updater.story_pool.subprocess.run") as run:
                rc = story_pool_main([
                    "push", "--pool-dir", str(pool_dir / "empty"), "--host", "109.110.170.39",
                    "--identity", "key", "--known-hosts", "kh",
                ])
            self.assertEqual(rc, 0)
            run.assert_not_called()

    def test_workflow_aborts_on_fatal_exit_2(self):
        import yaml
        raw = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release-story-pool.yml").read_text(encoding="utf-8")
        yaml.safe_load(raw)
        self.assertNotIn('[ "$status" -le 1 ]', raw)
        self.assertIn('if [ "$status" -ne 0 ] && [ "$status" -ne 1 ]; then exit "$status"; fi', raw)

    def test_release_story_specs_skips_tw_covered_jp_by_default(self):
        from contextlib import contextmanager
        from updater.story_pool_producer import release_story_specs

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            master = base / "master"
            apk = base / "apk"
            pool = base / "pool"
            site = base / "site"
            master.mkdir()
            apk.mkdir()
            (site / "jp").mkdir(parents=True)
            (site / "stories.json").write_text(json.dumps({
                "stories": [{"advId": 10000, "asset": "a"}, {"advId": 10002, "asset": "b"}],
            }), encoding="utf-8")
            (site / "jp" / "stories.json").write_text(json.dumps({
                "stories": [{"advId": 10000, "asset": "a"}, {"advId": 11999, "asset": "jp_only"}],
            }), encoding="utf-8")
            tw_meta = pool / "story-pool" / "internal"
            tw_meta.mkdir(parents=True)
            (tw_meta / "pool-ready-tw.json").write_text(json.dumps({
                "format": "moenotes.story-index-lite/1", "region": "tw", "count": 2,
                "stories": [{"advId": 10000}, {"advId": 10001}],
            }), encoding="utf-8")
            calls = []

            class FakeSource:
                def plan_catalog(self, *_args, **_kwargs):
                    pass

                def build_stories(self, **kwargs):
                    calls.append(kwargs)
                    return {"path": str(site), "story_failures": []}

            @contextmanager
            def fake_opener(_assembly, _config):
                yield FakeSource()

            # JP-only run with max_stories=0 still skips TW-covered advIds up front and in emitted specs.
            with release_story_specs(
                pool, ["jp"], max_stories=0, master_root=master, apk_data=apk,
                assembly="MoenotesAssets.dll", config="c.toml", source_opener=fake_opener,
            ) as specs:
                self.assertEqual([(s["region"], s["advId"]) for s in specs], [("jp", 11999)])
            self.assertEqual(calls[-1]["story_skip_ids"], [10000, 10001])

            # Multi-region tw,jp run keeps TW specs and filters TW-covered IDs only from JP specs.
            with release_story_specs(
                pool, ["tw", "jp"], max_stories=0, master_root=master, apk_data=apk,
                assembly="MoenotesAssets.dll", config="c.toml", source_opener=fake_opener,
            ) as specs:
                self.assertEqual(
                    [(s["region"], s["advId"]) for s in specs],
                    [("tw", 10000), ("tw", 10002), ("jp", 11999)],
                )
            self.assertIsNone(calls[-1]["story_skip_ids"])

            # Multi-region tw,jp batch with max_stories > 0 skips all tw-ready IDs (not just tw∩jp) so batches advance.
            with release_story_specs(
                pool, ["tw", "jp"], max_stories=50, master_root=master, apk_data=apk,
                assembly="MoenotesAssets.dll", config="c.toml", source_opener=fake_opener,
            ) as specs:
                self.assertEqual(
                    [(s["region"], s["advId"]) for s in specs],
                    [("tw", 10000), ("tw", 10002), ("jp", 11999)],
                )
            self.assertEqual(calls[-1]["story_skip_ids"], [10000, 10001])

            # Opt-out flag preserves duplicate JP episodes when explicitly requested.
            with release_story_specs(
                pool, ["jp"], max_stories=0, master_root=master, apk_data=apk,
                assembly="MoenotesAssets.dll", config="c.toml", source_opener=fake_opener,
                skip_tw_covered_jp=False,
            ) as specs:
                self.assertEqual([(s["region"], s["advId"]) for s in specs], [("jp", 10000), ("jp", 11999)])
            self.assertIsNone(calls[-1]["story_skip_ids"])

            # Opt-out multi-region batch keeps intersection semantics (empty jp ready set -> empty skip_ids).
            with release_story_specs(
                pool, ["tw", "jp"], max_stories=50, master_root=master, apk_data=apk,
                assembly="MoenotesAssets.dll", config="c.toml", source_opener=fake_opener,
                skip_tw_covered_jp=False,
            ) as specs:
                self.assertEqual(
                    [(s["region"], s["advId"]) for s in specs],
                    [("tw", 10000), ("tw", 10002), ("jp", 10000), ("jp", 11999)],
                )
            self.assertIsNone(calls[-1]["story_skip_ids"])



from updater.story_pool import StoryPoolIngester as StoryPoolIngester  # noqa: E402


class CanonicalGzipStoredTests(unittest.TestCase):
    def test_existing_local_gz_blob_wins_and_manifests_reconciled(self):
        import gzip as gz_mod
        raw = b'{"canonical":"wire"}' * 800
        w1 = gz_mod.compress(raw, compresslevel=9, mtime=0)
        w2 = gz_mod.compress(raw, compresslevel=1, mtime=0)
        self.assertNotEqual(len(w1), len(w2))
        asset = f"assets/{hashlib.sha256(raw).hexdigest()}.json.gz"
        moc_raw = b"moc3-uncompressed-payload" * 300
        m_w1 = gz_mod.compress(moc_raw, compresslevel=9, mtime=0)
        m_w2 = gz_mod.compress(moc_raw, compresslevel=1, mtime=0)
        m_asset = f"assets/{hashlib.sha256(moc_raw).hexdigest()}.moc3.gz"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            site = tmp_path / "site"
            pool = tmp_path / "pool"
            # Server already has canonical W1 loose blobs (rsync --ignore-existing).
            for a, w in ((asset, w1), (m_asset, m_w1)):
                p = pool / "story-pool" / a
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(w)
            # Builder produces different valid gzip streams W2 and manifest `stored` = len(W2).
            for a, w in ((asset, w2), (m_asset, m_w2)):
                p = site / a
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(w)
            model_doc = {
                "name": "m_canon",
                "files": {"model.moc3": {"asset": m_asset, "size": len(moc_raw), "stored": len(m_w2)}},
            }
            (site / "models").mkdir(parents=True, exist_ok=True)
            (site / "models/m_canon.json").write_text(json.dumps(model_doc), encoding="utf-8")
            manifest = {
                "format": "ournotes.story-manifest/2", "advId": 33001, "asset": "adv_33001", "playbackMode": 0,
                "models": {"m_canon": "models/m_canon.json"},
                "files": {"story.json": {"asset": asset, "size": len(raw), "stored": len(w2)}},
                "languages": {},
            }
            (site / "stories").mkdir(parents=True, exist_ok=True)
            (site / "stories/33001.json").write_text(json.dumps(manifest), encoding="utf-8")

            ingester = StoryPoolIngester(pool)
            res = ingester.ingest_story(site, "tw", 33001)
            thin = res["thinManifest"]
            self.assertEqual(thin["files"]["story.json"]["stored"], len(w1))
            saved_model = json.loads((pool / "story-pool/models/m_canon.json").read_bytes())
            self.assertEqual(saved_model["files"]["model.moc3"]["stored"], len(m_w1))
            self.assertEqual((pool / "story-pool" / asset).read_bytes(), w1)
            self.assertEqual((pool / "story-pool" / m_asset).read_bytes(), m_w1)

    def test_missing_local_gz_adopts_verified_remote_canonical_before_source(self):
        import gzip as gz_mod
        from urllib.error import HTTPError

        raw = b'{"shared":"font-or-json"}' * 600
        w_remote = gz_mod.compress(raw, compresslevel=9, mtime=0)
        w_src = gz_mod.compress(raw, compresslevel=1, mtime=0)
        self.assertNotEqual(len(w_remote), len(w_src))
        asset = f"assets/{hashlib.sha256(raw).hexdigest()}.json.gz"

        new_raw = b'{"brand":"new"}' * 400
        w_new = gz_mod.compress(new_raw, compresslevel=9, mtime=0)
        new_asset = f"assets/{hashlib.sha256(new_raw).hexdigest()}.json.gz"

        cdn_base = "https://cdn.example/story-pool/"

        def opener(url: str) -> bytes:
            if url.startswith(cdn_base):
                rel = url[len(cdn_base):]
                if rel == asset:
                    return w_remote
                raise HTTPError(url, 404, "Not Found", {}, None)
            if url.endswith(asset):
                return w_src
            if url.endswith(new_asset):
                return w_new
            raise HTTPError(url, 404, "Not Found", {}, None)

        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            site = Path(tmp) / "site"
            for a, w in ((asset, w_src), (new_asset, w_new)):
                p = site / a
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(w)
            manifest = {
                "format": "ournotes.story-manifest/2", "advId": 33002, "asset": "adv_33002", "playbackMode": 0,
                "models": {},
                "files": {
                    "ui/fonts.json": {"asset": asset, "size": len(raw), "stored": len(w_src)},
                    "ui/new.json": {"asset": new_asset, "size": len(new_raw), "stored": len(w_new)},
                },
                "languages": {},
            }
            (site / "stories").mkdir(parents=True, exist_ok=True)
            (site / "stories/33002.json").write_text(json.dumps(manifest), encoding="utf-8")

            ingester = StoryPoolIngester(pool, canonical_remote_base=cdn_base, opener=opener)
            res = ingester.ingest_story(site, "tw", 33002)
            self.assertEqual(res["thinManifest"]["files"]["ui/fonts.json"]["stored"], len(w_remote))
            self.assertEqual(res["thinManifest"]["files"]["ui/new.json"]["stored"], len(w_new))
            self.assertEqual((pool / "story-pool" / asset).read_bytes(), w_remote)
            self.assertEqual((pool / "story-pool" / new_asset).read_bytes(), w_new)

if __name__ == "__main__":
    unittest.main()
