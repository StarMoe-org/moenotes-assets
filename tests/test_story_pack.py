"""Unit tests for MNPK/1 static pre-packing (`updater.story_pack`, Scheme Q)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
import unittest

from updater.story_pack import (
    DEFAULT_HARD_PACK_BYTES,
    MAX_ENTRIES,
    MIN_HEADER_PADDED_LEN,
    PACK_FORMAT,
    PACK_MAGIC,
    PackError,
    backfill_episode_files,
    backfill_language_files,
    backfill_story_packs,
    compute_story_ref_counts,
    iter_descriptor_blobs,
    main as story_pack_main,
    parse_pack_header,
    prune_loose_packed_assets,
    read_pack_entry,
    read_pool_blob_or_cdn,
    split_pack_entries,
    strip_story_packs,
    validate_pack_key,
    verify_pack_file,
    verify_story_packs,
    write_pack_bytes,
    write_pack_file,
)
from updater.story_pool import StoryPoolIngester
from updater.story_pool_producer import produce_story_pool


def make_asset(data: bytes, ext: str = "bin", compress: bool = False) -> tuple[str, bytes, dict]:
    import gzip
    raw = data
    wire = gzip.compress(data, mtime=0) if compress else data
    sha = hashlib.sha256(raw).hexdigest()
    asset = f"assets/{sha}.{ext}" + (".gz" if compress else "")
    desc: dict = {"asset": asset, "size": len(raw)}
    if compress:
        desc["stored"] = len(wire)
    return asset, wire, desc


def put_blob(story_root: Path, data: bytes, ext: str = "bin", compress: bool = False) -> tuple[str, dict]:
    asset, wire, desc = make_asset(data, ext, compress)
    path = story_root / asset
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(wire)
    return asset, desc


def parts_desc(parts: list[tuple[str, str, int]]) -> dict:
    # (logical_part_key, asset, stored_wire_len)
    return {"parts": [[key, asset, length, length] for key, asset, length in parts]}


class MnPkFormatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_roundtrip_alignment_sha_and_mode(self):
        items = {
            f"assets/{'b' * 64}.m4a": b"12345",
            f"assets/{'a' * 64}.json.gz": b"abc",
            f"models/chara_01.json": b'{"files":{}}',
            f"assets/{'c' * 64}.glsl": b"",
        }
        out = self.dir / "packs"
        res1 = write_pack_file(items, "story", out)
        # Insertion order must not change content hash / file bytes.
        res2 = write_pack_file(dict(reversed(list(items.items()))), "story", out)
        self.assertEqual(res1.sha256, res2.sha256)
        self.assertEqual(res1.path, f"packs/{res1.sha256}.pack")
        self.assertTrue(res1.abs_path.is_file())
        self.assertEqual(res1.abs_path.name, f"{hashlib.sha256(res1.abs_path.read_bytes()).hexdigest()}.pack")
        self.assertEqual(len(list(out.glob("*.pack"))), 1)  # deduped by content hash
        self.assertFalse(list(out.glob(".tmp-*")))

        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(res1.abs_path.stat().st_mode), 0o644)

        raw = res1.abs_path.read_bytes()
        self.assertEqual(raw[:8], PACK_MAGIC)
        h, count = struct.unpack("<II", raw[8:16])
        self.assertGreaterEqual(h, MIN_HEADER_PADDED_LEN)
        self.assertEqual(h % 4, 0)
        self.assertEqual(count, len(items))
        data_base = 16 + h
        self.assertEqual(data_base % 4, 0)

        header = parse_pack_header(raw)
        self.assertEqual(header.format, PACK_FORMAT)
        self.assertEqual(header.kind, "story")
        self.assertEqual(header.data_base, data_base)
        self.assertEqual(set(header.entries), set(items))
        cursor = 0
        for key in sorted(items):
            off, length = header.entries[key]
            self.assertEqual(off, cursor)
            self.assertEqual((data_base + off) % 4, 0)
            self.assertEqual(length, len(items[key]))
            self.assertEqual(read_pack_entry(raw, key, header), items[key])
            self.assertEqual(read_pack_entry(res1.abs_path, key), items[key])
            cursor = (off + length + 3) & ~3
        self.assertEqual(len(raw), data_base + cursor)
        # Padding bytes are zero-filled.
        for key, (off, length) in header.entries.items():
            pad_end = (off + length + 3) & ~3
            self.assertEqual(raw[data_base + off + length:data_base + pad_end], b"\x00" * (pad_end - off - length))

        # Pre-existing target file with wrong permissions gets fixed to 0644 on POSIX.
        if os.name == "posix":
            os.chmod(res1.abs_path, 0o600)
            write_pack_file(items, "story", out)
            self.assertEqual(stat.S_IMODE(res1.abs_path.stat().st_mode), 0o644)

        in_mem = write_pack_bytes(items, "story")
        self.assertEqual(in_mem, raw)
        verify_pack_file(res1.abs_path, expected_size=len(raw), expected_sha256=res1.sha256,
                         sources=items, check_bytes=True)

    def test_rejects_videos_and_bad_keys(self):
        video_exts = ("webm", "mp4", "webm.gz", "mp4.gz")
        for ext in video_exts:
            key = f"assets/{'a' * 64}.{ext}"
            with self.subTest(key=key), self.assertRaises(PackError):
                write_pack_bytes({key: b"x"}, "story")
            with self.assertRaises(PackError):
                validate_pack_key(key)

        for bad in (
            "../escape.json", "/assets/x.json", "assets\\bad.json", "assets/x.json?q=1",
            f"assets/{'a' * 64}.JSON", f"assets/{'A' * 64}.png", "assets/short.png",
            "models/Bad-Name.json", "other/thing.json", f"assets/{'a' * 64}.png/../x.png",
        ):
            with self.subTest(bad=bad), self.assertRaises(PackError):
                write_pack_bytes({bad: b"x"}, "story")

    def test_rejects_truncated_corrupt_and_bad_offset_headers(self):
        key_a = f"assets/{'a' * 64}.png"
        key_b = f"assets/{'b' * 64}.json"
        raw = write_pack_bytes({key_a: b"01234567", key_b: b"abcdef"}, "story")
        header = parse_pack_header(raw)

        def rebuild(custom_spans: dict, *, h_delta: int = 0, pad_byte: bytes = b" ") -> bytes:
            obj = {"format": PACK_FORMAT, "kind": "story", "entries": custom_spans}
            j = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()
            h = max(64, (len(j) + 3) & ~3) + h_delta
            pad = pad_byte * (h - len(j))
            header_bytes = PACK_MAGIC + struct.pack("<II", h, len(custom_spans)) + j + pad
            return header_bytes + b"\x00" * 64

        with self.assertRaises(PackError):  # bad magic
            parse_pack_header(b"XXXX0001" + raw[8:])
        with self.assertRaises(PackError):  # short file
            parse_pack_header(raw[:20])
        with self.assertRaises(PackError):  # truncated payload
            parse_pack_header(raw[:-4])
        with self.assertRaises(PackError):  # header len not multiple of 4
            parse_pack_header(rebuild(header.entries, h_delta=1))
        with self.assertRaises(PackError):  # non-space padding
            parse_pack_header(rebuild(header.entries, pad_byte=b"\x00"))
        # Non-canonical whitespace in JSON header rejected.
        non_canon_obj = json.dumps({"format": PACK_FORMAT, "kind": "story", "entries": {key_a: [0, 4]}}, indent=2).encode()
        h = max(64, (len(non_canon_obj) + 3) & ~3)
        bad_noncanon = PACK_MAGIC + struct.pack("<II", h, 1) + non_canon_obj + b" " * (h - len(non_canon_obj)) + b"\x00" * 16
        with self.assertRaises(PackError):
            parse_pack_header(bad_noncanon)

        # Out-of-bounds and unaligned offsets.
        with self.assertRaises(PackError):
            parse_pack_header(rebuild({key_a: [0, 999999]}))
        with self.assertRaises(PackError):
            parse_pack_header(rebuild({key_a: [2, 4]}))
        # Overlapping / non-contiguous offsets.
        with self.assertRaises(PackError):
            parse_pack_header(rebuild({key_a: [0, 4], key_b: [0, 4]}))
        # entryCount mismatch.
        bad_count = bytearray(raw)
        struct.pack_into("<I", bad_count, 12, 99)
        with self.assertRaises(PackError):
            parse_pack_header(bytes(bad_count))
        # Zero entries rejected.
        with self.assertRaises(PackError):
            parse_pack_bytes_empty = PACK_MAGIC + struct.pack("<II", 64, 0) + b" " * 64
            parse_pack_header(parse_pack_bytes_empty)

        # Corrupted payload byte must fail SHA-256 and check_bytes verification.
        res = write_pack_file({key_a: b"01234567"}, "story", self.dir / "packs")
        corrupt = bytearray(res.abs_path.read_bytes())
        corrupt[-1] ^= 0xFF
        corrupt_path = self.dir / f"packs/{hashlib.sha256(corrupt).hexdigest()}.pack"
        corrupt_path.write_bytes(corrupt)
        with self.assertRaises(PackError):
            verify_pack_file(corrupt_path, expected_sha256=res.sha256)
        with self.assertRaises(PackError):
            verify_pack_file(corrupt_path, expected_sha256=hashlib.sha256(corrupt).hexdigest(),
                             sources={key_a: b"01234567"}, check_bytes=True)

    def test_split_oversized_and_hard_limit(self):
        items = {
            f"assets/{hashlib.sha256(str(i).encode()).hexdigest()}.m4a": bytes([i]) * 900
            for i in range(10)
        }
        items[f"assets/{'f' * 64}.png"] = b"x" * 5000  # > hard limit -> left loose
        soft = 3 * 1024
        hard = 5 * 1024
        chunks, oversized = split_pack_entries(items, soft_limit=soft, hard_limit=hard)
        self.assertEqual(oversized, [f"assets/{'f' * 64}.png"])
        self.assertGreater(len(chunks), 2)
        seen: set[str] = set()
        for chunk in chunks:
            self.assertNotIn(f"assets/{'f' * 64}.png", chunk)
            seen.update(chunk)
            blob = write_pack_bytes(chunk, "story")
            self.assertLessEqual(len(blob), hard)
        self.assertEqual(len(seen), 10)  # all non-oversized items packed exactly once
        with self.assertRaises(PackError):
            split_pack_entries(items, soft_limit=6000, hard_limit=5000)  # soft > hard invalid


class SchemeQBackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool_dir = Path(self.tmp.name) / "pool"
        self.story_root = self.pool_dir / "story-pool"
        self.story_root.mkdir(parents=True)

        # Shared blobs (referenced by >= 2 stories).
        _shader_pairs = [
            put_blob(self.story_root, f"void main() {{ gl_FragColor = vec4({i}.0); }}".encode() * 4, "glsl")
            for i in range(20)
        ]
        self.shader_assets = [pair[0] for pair in _shader_pairs]
        self.shader_descs = [pair[1] for pair in _shader_pairs]
        self.bgm_asset, self.bgm_desc = put_blob(self.story_root, b"SHARED-BGM-AUDIO".ljust(2000, b"b"), "m4a")
        self.shared_png_asset, self.shared_png_desc = put_blob(self.story_root, b"\x89PNG" + b"p" * 300_000, "png")

        # Font blobs: lang 0 single-asset (must stay loose), multi-part ja font (packed alone per language).
        self.font_single_asset, self.font_single_desc = put_blob(self.story_root, b"FONT-SINGLE" * 100, "json")
        self.font_p1_asset, _ = put_blob(self.story_root, b"FONT-PART-1" * 50, "json", compress=True)
        self.font_p2_asset, _ = put_blob(self.story_root, b"FONT-PART-2" * 50, "json", compress=True)
        self.other_font_asset, self.other_font_desc = put_blob(self.story_root, b"OTHER-LANG-FONT" * 80, "json")
        self.font_parts_desc = parts_desc([
            ("0", self.font_p1_asset, (self.story_root / self.font_p1_asset).stat().st_size),
            ("1", self.font_p2_asset, (self.story_root / self.font_p2_asset).stat().st_size),
        ])

        # Template part blobs (multi-part sceneBase/uiBase).
        self.scene_p1, _ = put_blob(self.story_root, b'{"scene":' * 30, "json", compress=True)
        self.scene_p2, _ = put_blob(self.story_root, b'12345678}' * 30, "json", compress=True)
        self.ui_a1, _ = put_blob(self.story_root, b'{"ui":1}' * 40, "json", compress=True)
        self.stage1_asset, _ = put_blob(self.story_root, b'{"stage":1}' * 25, "json", compress=True)

        scene_desc = parts_desc([
            ("a", self.scene_p1, (self.story_root / self.scene_p1).stat().st_size),
            ("b", self.scene_p2, (self.story_root / self.scene_p2).stat().st_size),
        ])
        ui_desc = parts_desc([
            ("u", self.ui_a1, (self.story_root / self.ui_a1).stat().st_size),
        ])
        self.base_templates = {
            "sceneBase": scene_desc,
            "uiBase": ui_desc,
            "stages": {"stage1": {"asset": self.stage1_asset}},
            "fontsByLang": {
                "ja": self.font_parts_desc,
                "en": self.font_single_desc,
                "zh-Hant": self.font_single_desc,
            },
        }
        self.font_single_desc = self.font_single_desc  # clarity

        # Models: m_ch1 small, m_big large enough to shard under max_pack_bytes=32 KiB.
        self.m1_model_files, self.m1_blob_assets = self._make_model(
            "m_ch1", [b"model-1-moc" * 100, b"model-1-tex" * 300]
        )
        self.m2_model_files, self.m2_blob_assets = self._make_model(
            "m_big", [b"motion-" + str(i).encode() * 1 + b"x" * 6000 for i in range(8)]
        )
        self.overlay_host_desc = put_blob(self.story_root, b'{"host":"ok"}', "json")[1]
        self.simple_ui_ja = put_blob(self.story_root, b'{"simple":1}', "json")[1]
        self.simple_font_ja = put_blob(self.story_root, b"SF" * 50, "json")[1]

        # Story-specific unique blobs per story.
        self.unique_audio: dict[tuple[str, int], str] = {}
        self.unique_frames: dict[tuple[str, int], str] = {}
        self.video_asset, video_desc = put_blob(self.story_root, b"\x1a\x45\xdf\xa3-webm", "webm")
        self.video_desc = video_desc

        self._write_story(10000, "tw", mode=0, voice_seed=b"voice-10000", big_texture=True)
        self._write_story(10109, "tw", mode=1, voice_seed=b"voice-10109", big_texture=False)
        self._write_story(10000, "jp", mode=0, voice_seed=b"voice-jp-10000", big_texture=True)

    def _make_model(self, model_id: str, payloads: list[bytes]) -> tuple[dict, list[str]]:
        files = {}
        assets = []
        for idx, payload in enumerate(payloads):
            asset, desc = put_blob(self.story_root, payload, "moc3" if idx == 0 else "png")
            files[f"tex/{idx}.bin" if idx else "model.moc3"] = desc
            assets.append(asset)
        mm = {"name": model_id, "files": files}
        mpath = self.story_root / "models" / f"{model_id}.json"
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_bytes(json.dumps(mm).encode("utf-8"))
        return mm, assets

    def _write_story(self, adv_id: int, region: str, *, mode: int, voice_seed: bytes, big_texture: bool) -> dict:
        voice_asset, voice_desc = put_blob(self.story_root, voice_seed * 50, "m4a")
        self.unique_audio[(region, adv_id)] = voice_asset
        frames_asset, frames_desc = put_blob(self.story_root, json.dumps({"adv": adv_id, "region": region, "frames": [1, 2]}).encode(), "json")
        self.unique_frames[(region, adv_id)] = frames_asset
        cue_asset, cue_desc = put_blob(self.story_root, json.dumps({"cue": adv_id}).encode(), "json")
        # Prefix as audio cue sheet logical path.
        files = {
            f"audio/voice/{adv_id}_01.m4a": voice_desc,
            f"audio/voice/{adv_id}_02.m4a": voice_desc,
            "audio/bgm/shared_bgm.m4a": self.bgm_desc,
            "audio/cues/shared.cues.json": cue_desc,
            "shaders/glsl/fs_main.glsl": dict(self.shader_descs[0]),
            "shaders/glsl/fs_sub.glsl": dict(self.shader_descs[1]),
            "textures/shared_bg.png": self.shared_png_desc,
            "movie/op.webm": self.video_desc,
        }
        for idx, asset in enumerate(self.shader_assets[2:]):
            # Only include all shared shaders in tw/10000 and tw/10109 so ref=2 for first 2 stories.
            if adv_id in (10000, 10109):
                files[f"shaders/glsl/fs_{idx + 2}.glsl"] = {"asset": asset}
        if adv_id == 10109:
            files["frames.json"] = frames_desc
        else:
            files[f"storydata/frames_{adv_id}_{region}.json"] = frames_desc

        base = {
            "format": "moenotes.story-media-map/1",
            "advId": adv_id,
            "asset": f"adv_{adv_id}",
            "playbackMode": mode,
            "models": {"m_ch1": "models/m_ch1.json", "m_big": "models/m_big.json"},
            "stages": self.base_templates["stages"],
            "baseTemplates": self.base_templates,
            "commonMediaFiles": files,
        }
        if mode == 1:
            base["overlay"] = {
                "hostKind": "afterlive",
                "hostDoc": self.overlay_host_desc,
                "simpleUiByLang": {"ja": self.simple_ui_ja, "en": self.simple_ui_ja},
                "simpleFontsByLang": {"ja": self.simple_font_ja},
            }
        internal = self.story_root / "internal" / "media-maps" / region / f"{adv_id}.json"
        internal.parent.mkdir(parents=True, exist_ok=True)
        internal.write_bytes(json.dumps(base).encode("utf-8"))
        return base

    def _read_mm(self, region: str, adv_id: int, public: bool = False) -> dict:
        sub = "meta" if public else "internal"
        return json.loads((self.story_root / sub / "media-maps" / region / f"{adv_id}.json").read_bytes())

    def _provides_by_kind(self, mm: dict, kind: str) -> set[str]:
        return {
            asset
            for item in mm["packs"]["items"]
            if item["kind"] == kind
            for asset in item.get("provides", [])
        }

    def test_full_four_layer_backfill_scheme_q_and_verify_and_rollback(self):
        loose_before = sorted(str(p.relative_to(self.story_root)) for p in self.story_root.glob("assets/*"))
        mm_before_bytes = (self.story_root / "internal/media-maps/tw/10000.json").read_bytes()

        summary = backfill_story_packs(self.pool_dir, regions="tw,jp", sync_meta=True)
        self.assertEqual(summary["storiesUpdated"], 3)
        self.assertGreater(summary["uniquePacksReferenced"], 0)

        # Loose CAS assets completely untouched.
        loose_after = sorted(str(p.relative_to(self.story_root)) for p in self.story_root.glob("assets/*"))
        self.assertEqual(loose_before, loose_after)

        mm = self._read_mm("tw", 10000)
        self.assertEqual(mm["format"], "moenotes.story-media-map/1")
        self.assertEqual(mm["packs"]["version"], 1)
        self.assertEqual(mm, self._read_mm("tw", 10000, public=True))
        for other in (("tw", 10109), ("jp", 10000)):
            self.assertIn("packs", self._read_mm(*other))
            self.assertIn("packs", self._read_mm(*other, public=True))

        kinds = {item["kind"] for item in mm["packs"]["items"]}
        self.assertEqual(kinds, {"template", "model", "story", "shared"})

        # Layer 1: scene + stages parts and uiBase part are in template packs; fonts rules honored.
        template_provides = self._provides_by_kind(mm, "template")
        self.assertIn(self.scene_p1, template_provides)
        self.assertIn(self.scene_p2, template_provides)
        self.assertIn(self.stage1_asset, template_provides)
        self.assertIn(self.ui_a1, template_provides)
        self.assertNotIn(self.font_single_asset, template_provides)  # single-asset font stays loose
        self.assertNotIn(self.other_font_asset, template_provides)
        self.assertIn(self.font_p1_asset, template_provides)
        self.assertIn(self.font_p2_asset, template_provides)
        for item in mm["packs"]["items"]:
            if item["kind"] == "template":
                provides = set(item["provides"])
                if self.font_p1_asset in provides or self.font_p2_asset in provides:
                    # Multi-part font pack must not contain other languages' fonts or scene parts.
                    self.assertTrue({self.font_p1_asset, self.font_p2_asset} >= provides)
        if True:
            overlay_mm = self._read_mm("tw", 10109)
            ov_template = self._provides_by_kind(overlay_mm, "template")
            self.assertIn(self.overlay_host_desc["asset"], ov_template)

        # Layer 2: model items carry modelId and provides mapping to their own shard entries.
        model_items = [item for item in mm["packs"]["items"] if item["kind"] == "model"]
        self.assertEqual({item["modelId"] for item in model_items}, {"m_ch1", "m_big"})
        big_shards = [item for item in model_items if item["modelId"] == "m_big"]
        self.assertGreaterEqual(len(big_shards), 1)
        for item in model_items:
            self.assertTrue(item["path"].startswith("packs/"))
            self.assertEqual(item["sha256"], item["path"][6:-5])
            pack_file = self.story_root / item["path"]
            header = parse_pack_header(pack_file)
            for asset in item["provides"]:
                self.assertIn(asset, header.entries)

        # Layer 3A Scheme Q: story packs contain ALL non-video audio (unique + shared BGM + cue JSON) and ref==1 JSON.
        story_provides = self._provides_by_kind(mm, "story")
        self.assertIn(self.unique_audio[("tw", 10000)], story_provides)
        self.assertIn(self.bgm_asset, story_provides)
        self.assertIn(self.unique_frames[("tw", 10000)], story_provides)
        self.assertNotIn(self.shared_png_asset, story_provides)  # shared texture never in story pack
        self.assertNotIn(self.video_asset, story_provides)  # NEVER pack .webm
        cue_key = next(
            a for a in story_provides
            if a not in {self.unique_audio[("tw", 10000)], self.bgm_asset, self.unique_frames[("tw", 10000)]}
        )
        # Verify NO .webm or .mp4 appears in any pack header anywhere on disk.
        for pack_path in (self.story_root / "packs").glob("*.pack"):
            hdr = parse_pack_header(pack_path)
            self.assertFalse(any(k.endswith((".webm", ".mp4")) for k in hdr.entries))

        # Layer 3B: shared shader pack has the exact same path/sha256/size across all stories and
        # per-story `provides` is the intersection of story common assets with pack entries.
        shared_items_tw10000 = [i for i in mm["packs"]["items"] if i["kind"] == "shared"]
        shared_items_tw10109 = [i for i in self._read_mm("tw", 10109)["packs"]["items"] if i["kind"] == "shared"]
        self.assertTrue(shared_items_tw10000)
        self.assertEqual({i["path"] for i in shared_items_tw10000}, {i["path"] for i in shared_items_tw10109})
        shader_provides = self._provides_by_kind(mm, "shared")
        self.assertIn(self.shader_assets[0], shader_provides)
        self.assertIn(self.shader_assets[19], shader_provides)

        # Verify 100% offline: structural and byte-for-byte.
        v = verify_story_packs(self.pool_dir, check_bytes=True)
        self.assertTrue(v["ok"])
        self.assertEqual(v["storiesWithPacks"], 3)
        self.assertEqual(story_pack_main(["verify", "--pool-dir", str(self.pool_dir), "--check-bytes"]), 0)

        # Canary strip-packs on one story: other stories and all pack files untouched.
        packs_on_disk = {p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")}
        s = strip_story_packs(self.pool_dir, regions="tw", adv_ids="10000")
        self.assertEqual(s["strippedInternal"], 1)
        self.assertEqual(s["strippedMeta"], 1)
        self.assertNotIn("packs", self._read_mm("tw", 10000))
        self.assertNotIn("packs", self._read_mm("tw", 10000, public=True))
        self.assertIn("packs", self._read_mm("tw", 10109))
        self.assertEqual(packs_on_disk, {p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")})

        # Global strip-packs rollback removes packs everywhere without deleting pack files.
        story_pack_main(["strip-packs", "--pool-dir", str(self.pool_dir), "--sync-meta"])
        for reg, adv in (("tw", 10000), ("tw", 10109), ("jp", 10000)):
            self.assertNotIn("packs", self._read_mm(reg, adv))
            self.assertNotIn("packs", self._read_mm(reg, adv, public=True))
        self.assertTrue((self.story_root / "packs").is_dir())
        self.assertTrue(list((self.story_root / "packs").glob("*.pack")))

        # Re-run backfill idempotently: same pack SHAs reused (no duplicate files).
        before_count = len(list((self.story_root / "packs").glob("*.pack")))
        backfill_story_packs(self.pool_dir, regions="tw,jp", sync_meta=True)
        after_count = len(list((self.story_root / "packs").glob("*.pack")))
        self.assertEqual(before_count, after_count)
        # Sanity on original untouched non-packs fields.
        restored = self._read_mm("tw", 10000)
        del restored["packs"]
        orig = json.loads(mm_before_bytes)
        self.assertEqual(restored, orig)

    def test_canary_adv_id_scoping_and_only_layer_merge(self):
        # Canary only tw/10000; tw/10109 and jp/10000 must remain byte-identical and pack-free.
        other_tw = (self.story_root / "internal/media-maps/tw/10109.json").read_bytes()
        other_jp = (self.story_root / "internal/media-maps/jp/10000.json").read_bytes()

        backfill_story_packs(self.pool_dir, regions="tw", adv_ids=["10000"], only="story", sync_meta=True)
        tw10000 = self._read_mm("tw", 10000)
        self.assertIn("packs", tw10000)
        self.assertEqual({i["kind"] for i in tw10000["packs"]["items"]}, {"story"})
        self.assertIn("packs", self._read_mm("tw", 10000, public=True))
        self.assertEqual((self.story_root / "internal/media-maps/tw/10109.json").read_bytes(), other_tw)
        self.assertEqual((self.story_root / "internal/media-maps/jp/10000.json").read_bytes(), other_jp)
        self.assertFalse((self.story_root / "meta/media-maps/tw/10109.json").exists())

        # `--only model` merges into existing packs while preserving `story` items.
        backfill_story_packs(self.pool_dir, regions="tw", adv_ids=["10000"], only="model", sync_meta=True)
        merged_kinds = {i["kind"] for i in self._read_mm("tw", 10000)["packs"]["items"]}
        self.assertEqual(merged_kinds, {"story", "model"})
        # `--only model,template,shared` adds the remaining layers without duplicating story packs.
        story_items_before = [i for i in self._read_mm("tw", 10000)["packs"]["items"] if i["kind"] == "story"]
        backfill_story_packs(
            self.pool_dir, regions="tw", adv_ids=["10000"], only="template,shared", sync_meta=False
        )
        after_items = self._read_mm("tw", 10000)["packs"]["items"]
        self.assertEqual([i for i in after_items if i["kind"] == "story"], story_items_before)

        # Unknown adv-id canary fails clearly rather than silently succeeding.
        with self.assertRaises(PackError):
            backfill_story_packs(self.pool_dir, regions="tw", adv_ids=["999999"])

    def test_backfill_respects_small_max_pack_bytes_and_oversized_single_file_left_loose(self):
        # Add an oversized single blob (> 40 KiB) referenced uniquely in tw/10000.
        big_asset, big_desc = put_blob(self.story_root, b"B" * 80_000, "m4a")
        mm_path = self.story_root / "internal/media-maps/tw/10000.json"
        mm = json.loads(mm_path.read_bytes())
        mm["commonMediaFiles"]["audio/voice/oversized.m4a"] = big_desc
        mm_path.write_bytes(json.dumps(mm).encode())
        backfill_story_packs(self.pool_dir, regions="tw", adv_ids=["10000"], max_pack_bytes=40 * 1024)

        mm_after = self._read_mm("tw", 10000)
        self.assertTrue(mm_after["packs"]["items"])
        for item in mm_after["packs"]["items"]:
            self.assertLessEqual(item["size"], 40 * 1024)
            self.assertNotIn(big_asset, item.get("provides", []))
        verify_story_packs(self.pool_dir, adv_ids="10000", check_bytes=True)

    def test_verify_detects_tampering_missing_pack_bad_provides_and_source_drift(self):
        backfill_story_packs(self.pool_dir, regions="tw", adv_ids="10000", sync_meta=True)
        verify_story_packs(self.pool_dir, adv_ids="10000", check_bytes=True)

        mm_path = self.story_root / "internal/media-maps/tw/10000.json"
        orig_bytes = mm_path.read_bytes()
        orig_mm = json.loads(orig_bytes)

        # 1. Tampered pack bytes -> sha256 mismatch.
        story_item = next(i for i in orig_mm["packs"]["items"] if i["kind"] == "story")
        pack_file = self.story_root / story_item["path"]
        saved_pack = pack_file.read_bytes()
        try:
            corrupted = bytearray(saved_pack)
            corrupted[-1] ^= 0x01
            pack_file.write_bytes(corrupted)
            with self.assertRaises(PackError):
                verify_story_packs(self.pool_dir, adv_ids="10000")
            self.assertEqual(story_pack_main(["verify", "--pool-dir", str(self.pool_dir), "--adv-id", "10000"]), 1)
        finally:
            pack_file.write_bytes(saved_pack)

        # 2. Missing pack file on disk.
        pack_file.unlink()
        with self.assertRaises(PackError):
            verify_story_packs(self.pool_dir, adv_ids="10000")
        pack_file.write_bytes(saved_pack)

        # 3. `provides` listing a key not inside the pack.
        bad_mm = json.loads(orig_bytes)
        item = next(i for i in bad_mm["packs"]["items"] if i["kind"] == "story")
        item["provides"].append(f"assets/{'9' * 64}.m4a")
        mm_path.write_bytes(json.dumps(bad_mm).encode())
        with self.assertRaises(PackError):
            verify_story_packs(self.pool_dir, adv_ids="10000")

        # 4. Video key injected into provides is rejected by schema validation.
        bad_mm = json.loads(orig_bytes)
        item = next(i for i in bad_mm["packs"]["items"] if i["kind"] == "story")
        item["provides"].append(f"assets/{'8' * 64}.mp4")
        mm_path.write_bytes(json.dumps(bad_mm).encode())
        with self.assertRaises(PackError):
            verify_story_packs(self.pool_dir, adv_ids="10000")

        # 5. Truncated local source file causes entry length mismatch.
        mm_path.write_bytes(orig_bytes)
        target_asset = story_item["provides"][0]
        src_file = self.story_root / target_asset
        saved_src = src_file.read_bytes()
        try:
            src_file.write_bytes(saved_src[:-1])
            with self.assertRaises(PackError):
                verify_story_packs(self.pool_dir, adv_ids="10000")
        finally:
            src_file.write_bytes(saved_src)


class RefCountAndCdnHelperTests(unittest.TestCase):
    def test_ref_counts_dedupe_within_story_and_iter_descriptor_blobs(self):
        a1 = f"assets/{'1' * 64}.m4a"
        a2 = f"assets/{'2' * 64}.m4a"
        desc = parts_desc([("0", a1, 10), ("1", a1, 10)])
        self.assertEqual(len(iter_descriptor_blobs(desc)), 2)
        m1 = {"commonMediaFiles": {"audio/a.m4a": desc, "audio/b.m4a": {"asset": a1}}}
        m2 = {"commonMediaFiles": {"audio/a.m4a": {"asset": a2}}}
        counts = compute_story_ref_counts([m1, m2])
        self.assertEqual(counts[a1], 1)  # 2 occurrences in same story -> refcount 1
        self.assertEqual(counts[a2], 1)

    def test_read_pool_blob_or_cdn_verifies_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool_dir = Path(tmp)
            raw = b'{"hello":"world"}'
            asset, wire, _desc = make_asset(raw, "json", compress=True)
            calls: list[str] = []

            def opener(url: str) -> bytes:
                calls.append(url)
                return wire

            # Initially missing locally -> fetched from CDN with CAS sha verification and cached.
            got = read_pool_blob_or_cdn(pool_dir, asset, "https://cdn.example/pool/", opener=opener)
            self.assertEqual(got, wire)
            self.assertEqual(calls, ["https://cdn.example/pool/" + asset])
            cached = pool_dir / "story-pool" / asset
            self.assertTrue(cached.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(cached.stat().st_mode), 0o644)

            # Second call uses local verified cache (no HTTP).
            got2 = read_pool_blob_or_cdn(pool_dir, asset, "https://cdn.example/pool/", opener=opener)
            self.assertEqual(got2, wire)
            self.assertEqual(len(calls), 1)

            # Bad server bytes (wrong SHA-256) rejected and never cached.
            bad_raw = b"evil-bytes"
            bad_asset = f"assets/{hashlib.sha256(b'expected-bytes').hexdigest()}.m4a"
            with self.assertRaises(PackError):
                read_pool_blob_or_cdn(
                    pool_dir, bad_asset, "https://cdn.example/pool/",
                    opener=lambda _u: bad_raw, max_attempts=2,
                )
            self.assertFalse((pool_dir / "story-pool" / bad_asset).exists())

            # Missing local + no public base -> PackError.
            with self.assertRaises(PackError):
                read_pool_blob_or_cdn(pool_dir, bad_asset, None)


class ProducerIncrementalPackTests(unittest.TestCase):
    def _build_site(self, root: Path, adv_id: int, voice_bytes: bytes) -> None:
        files = {}
        assets_to_write = {}

        def add(key: str, raw: bytes, ext: str):
            asset, wire, desc = make_asset(raw, ext)
            files[key] = desc
            assets_to_write[asset] = (asset, desc["size"], wire)

        add("episode.json", b'{"advId":' + str(adv_id).encode() + b"}", "json")
        add("story.json", b'{"models":{}}', "json")
        add("scene.json", b'{"stages":{}}', "json")
        add("ui/ui.json", b'{"ui":true}', "json")
        add("ui/fonts.json", b'{"fonts":1}', "json")
        add("frames.json", json.dumps({"adv": adv_id}).encode(), "json")
        add(f"audio/voice/{adv_id}.m4a", voice_bytes, "m4a")
        # Shader blob (to be shared by subsequent stories).
        shader_raw = b"shader-code-" * 20
        add("shaders/s.glsl", shader_raw, "glsl")

        model_files = {}
        mm_raw = b"moc3-payload-" * 50
        m_asset, _m_wire, m_desc = make_asset(mm_raw, "moc3")
        model_files["model.moc3"] = m_desc
        assets_to_write[m_asset] = (m_asset, m_desc["size"], mm_raw)

        model_manifest = {"name": "m_test", "files": model_files}
        (root / "models").mkdir(parents=True, exist_ok=True)
        (root / "models/m_test.json").write_bytes(json.dumps(model_manifest).encode())

        for asset, _size, raw in assets_to_write.values():
            dest = root / asset
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)

        manifest = {
            "format": "ournotes.story-manifest/2",
            "advId": adv_id,
            "asset": f"adv_{adv_id}",
            "playbackMode": 0,
            "models": {"m_test": "models/m_test.json"},
            "files": files,
            "languages": {"ja": {"files": {"ui/fonts.json": files["ui/fonts.json"]}}},
        }
        (root / "stories").mkdir(parents=True, exist_ok=True)
        (root / "stories" / f"{adv_id}.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_incremental_producer_packs_and_fault_isolation(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pool_dir = base / "pool"
            site1 = base / "site1"
            self._build_site(site1, 10001, b"voice-one" * 100)

            # Fault isolation: broken packer never fails story ingestion or media-map extraction.
            with mock.patch("updater.story_pool_producer.pack_stories_incremental", side_effect=RuntimeError("disk full")):
                s_fail = produce_story_pool(
                    [{"advId": 10001, "region": "tw", "clientVersion": "1", "resourceSnapshot": "1",
                      "siteDir": str(site1)}],
                    pool_dir, "tw", extract_media_maps=True, pack_stories=True,
                )
            self.assertEqual(s_fail["failed"], 0)
            self.assertEqual(s_fail["rebuilt"], 1)
            mm_after_fail = json.loads((pool_dir / "story-pool/internal/media-maps/tw/10001.json").read_bytes())
            self.assertNotIn("packs", mm_after_fail)

            # Second story shares shader -> incremental pack run on story 2 (and backfill on both).
            site2 = base / "site2"
            self._build_site(site2, 10002, b"voice-two" * 100)
            s_ok = produce_story_pool(
                [
                    {"advId": 10001, "region": "tw", "clientVersion": "2", "resourceSnapshot": "2", "siteDir": str(site1)},
                    {"advId": 10002, "region": "tw", "clientVersion": "1", "resourceSnapshot": "1", "siteDir": str(site2)},
                ],
                pool_dir, "tw", extract_media_maps=True, pack_stories=True, public_pool_base=None,
            )
            self.assertEqual(s_ok["failed"], 0)
            self.assertEqual(s_ok["storyPacks"]["storiesUpdated"], 2)

            story_root = pool_dir / "story-pool"
            mm1 = json.loads((story_root / "internal/media-maps/tw/10001.json").read_bytes())
            mm2 = json.loads((story_root / "internal/media-maps/tw/10002.json").read_bytes())
            self.assertIn("packs", mm1)
            self.assertIn("packs", mm2)
            self.assertIn("packs", json.loads((story_root / "meta/media-maps/tw/10001.json").read_bytes()))
            verify_story_packs(pool_dir, regions="tw", check_bytes=True)

            # pack_stories=False leaves packs untouched for subsequent non-rebuilt runs.
            s_off = produce_story_pool(
                [{"advId": 10002, "region": "tw", "clientVersion": "1", "resourceSnapshot": "1", "siteDir": str(site2)}],
                pool_dir, "tw", extract_media_maps=True, pack_stories=False,
            )
            self.assertEqual(s_off["storyPacks"]["storiesUpdated"], 0)

    def test_producer_prune_packed_scope_l2d_keeps_audio_and_models_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pool_dir = base / "pool"
            site1 = base / "site1"
            self._build_site(site1, 10001, b"voice-one" * 100)
            summary = produce_story_pool(
                [{"advId": 10001, "region": "tw", "clientVersion": "1", "resourceSnapshot": "1", "siteDir": str(site1)}],
                pool_dir, "tw", extract_media_maps=True, pack_stories=True,
                public_pool_base=None, prune_packed_scope="l2d",
            )
            self.assertEqual(summary["failed"], 0)
            self.assertEqual(summary["storyPacks"]["storiesUpdated"], 1)
            self.assertGreater(summary["prunedLoose"]["deletedFiles"], 0)
            story_root = pool_dir / "story-pool"
            # Model manifest stays on disk; loose model .moc3 was pruned; loose .m4a audio stays on disk.
            self.assertTrue((story_root / "models/m_test.json").is_file())
            self.assertFalse(list((story_root / "assets").glob("*.moc3")))
            self.assertTrue(list((story_root / "assets").glob("*.m4a")))
            v = verify_story_packs(pool_dir, regions="tw", allow_pruned_loose=True, require_packs=True)
            self.assertTrue(v["ok"])
            self.assertGreater(v["prunedEntriesCasVerified"], 0)


class PruneLooseAndPackRecoveryTests(SchemeQBackfillTests):
    def test_prune_loose_l2d_keeps_audio_video_models_and_verify_cas(self):
        backfill_story_packs(self.pool_dir, regions="tw,jp", sync_meta=True)
        dry = prune_loose_packed_assets(self.pool_dir, scope="l2d", apply=False)
        self.assertFalse(dry["apply"])
        self.assertEqual(dry["deletedFiles"], 0)
        expected_l2d = set(self.m1_blob_assets) | set(self.m2_blob_assets)
        self.assertEqual(dry["candidateFiles"], len(expected_l2d))
        for asset in expected_l2d:
            self.assertTrue((self.story_root / asset).is_file())

        applied = prune_loose_packed_assets(self.pool_dir, scope="l2d", apply=True)
        self.assertEqual(applied["deletedFiles"], len(expected_l2d))
        for asset in expected_l2d:
            self.assertFalse((self.story_root / asset).exists())

        # Strictly preserved: models/*.json, audio, video, unpacked textures, single-asset fonts, templates, shared.
        self.assertTrue((self.story_root / "models/m_ch1.json").is_file())
        self.assertTrue((self.story_root / "models/m_big.json").is_file())
        self.assertTrue((self.story_root / self.unique_audio[("tw", 10000)]).is_file())
        self.assertTrue((self.story_root / self.bgm_asset).is_file())
        self.assertTrue((self.story_root / self.video_asset).is_file())
        self.assertTrue((self.story_root / self.shared_png_asset).is_file())
        self.assertTrue((self.story_root / self.font_single_asset).is_file())
        self.assertTrue((self.story_root / self.shader_assets[0]).is_file())
        self.assertTrue((self.story_root / self.scene_p1).is_file())

        # Strict verify still catches missing loose files; --allow-pruned-loose verifies CAS SHA-256 inside packs.
        with self.assertRaises(PackError):
            verify_story_packs(self.pool_dir, regions="tw,jp")
        v = verify_story_packs(self.pool_dir, regions="tw,jp", allow_pruned_loose=True, check_bytes=True)
        self.assertTrue(v["ok"])
        self.assertEqual(v["prunedEntriesCasVerified"], len(expected_l2d))
        self.assertEqual(story_pack_main(["verify", "--pool-dir", str(self.pool_dir), "--allow-pruned-loose"]), 0)

        # Missing models/*.json MUST still fail even with allow_pruned_loose=True.
        m1_path = self.story_root / "models/m_ch1.json"
        saved_m1 = m1_path.read_bytes()
        try:
            m1_path.unlink()
            with self.assertRaises(PackError):
                verify_story_packs(self.pool_dir, regions="tw,jp", allow_pruned_loose=True)
        finally:
            m1_path.write_bytes(saved_m1)

    def test_prune_loose_protects_uncovered_asset_and_unpacked_story(self):
        # Reference a model PNG inside BOTH tw/10109 and jp/10000 commonMediaFiles (ref>=2 PNG stays unpacked!).
        shared_model_blob = self.m1_blob_assets[1]
        for reg, adv in (("tw", 10109), ("jp", 10000)):
            mm_path = self.story_root / f"internal/media-maps/{reg}/{adv}.json"
            mm = json.loads(mm_path.read_bytes())
            mm["models"] = {"m_big": "models/m_big.json"}  # does NOT load m_ch1 pack!
            mm["commonMediaFiles"]["textures/from_model.png"] = {"asset": shared_model_blob}
            mm_path.write_bytes(json.dumps(mm).encode("utf-8"))

        # Refuse if any story lacks packs.
        backfill_story_packs(self.pool_dir, regions="tw", sync_meta=True)
        with self.assertRaises(PackError):
            prune_loose_packed_assets(self.pool_dir, scope="l2d", apply=False)

        # After all stories are packed, shared_model_blob is STILL uncovered in tw/10109 & jp/10000 -> MUST be protected!
        backfill_story_packs(self.pool_dir, regions="jp", sync_meta=True)
        res = prune_loose_packed_assets(self.pool_dir, scope="l2d", apply=True)
        self.assertGreaterEqual(res["protectedUncovered"], 1)
        self.assertTrue((self.story_root / shared_model_blob).is_file())

    def test_prune_loose_non_audio_and_incremental_recovery_from_packs_only(self):
        from urllib.error import HTTPError

        backfill_story_packs(self.pool_dir, regions="tw,jp", sync_meta=True)
        pruned = prune_loose_packed_assets(self.pool_dir, scope="non-audio", apply=True)
        self.assertGreater(pruned["deletedFiles"], len(self.m1_blob_assets) + len(self.m2_blob_assets))
        # Audio + video + unpacked PNG + single font + models/*.json MUST all remain!
        self.assertTrue((self.story_root / self.unique_audio[("tw", 10000)]).is_file())
        self.assertTrue((self.story_root / self.bgm_asset).is_file())
        self.assertTrue((self.story_root / self.video_asset).is_file())
        self.assertTrue((self.story_root / self.shared_png_asset).is_file())
        self.assertTrue((self.story_root / self.font_single_asset).is_file())
        self.assertFalse((self.story_root / self.shader_assets[0]).exists())
        self.assertFalse((self.story_root / self.m1_blob_assets[0]).exists())
        self.assertEqual(story_pack_main(["prune-loose", "--pool-dir", str(self.pool_dir), "--scope", "non-audio"]), 0)
        verify_story_packs(self.pool_dir, regions="tw,jp", allow_pruned_loose=True)

        # Simulate a GHA incremental runner with pull-meta ONLY (no local packs/, no old loose assets/).
        # Remote CDN serves ONLY packs/*.pack and returns HTTP 404 for every loose assets/* URL!
        with tempfile.TemporaryDirectory() as gha_tmp:
            gha_pool = Path(gha_tmp) / "pool"
            gha_root = gha_pool / "story-pool"
            import shutil
            shutil.copytree(self.story_root / "internal", gha_root / "internal")
            shutil.copytree(self.story_root / "models", gha_root / "models")
            (gha_root / "assets").mkdir(parents=True, exist_ok=True)

            # Add brand new story tw/10099 referencing existing pruned shared shaders, template parts, and m_ch1!
            new_voice, new_voice_desc = put_blob(gha_root, b"voice-10099" * 60, "m4a")
            new_mm = json.loads((gha_root / "internal/media-maps/tw/10000.json").read_bytes())
            new_mm.pop("packs", None)
            new_mm["advId"] = 10099
            new_mm["asset"] = "adv_10099"
            new_mm["commonMediaFiles"] = {
                "audio/voice/10099_01.m4a": new_voice_desc,
                "shaders/glsl/fs_main.glsl": dict(self.shader_descs[0]),
                "textures/shared_bg.png": self.shared_png_desc,
            }
            (gha_root / "internal/media-maps/tw/10099.json").write_bytes(json.dumps(new_mm).encode("utf-8"))

            remote_packs = {
                f"https://cdn.example/pool/packs/{p.name}": p.read_bytes()
                for p in (self.story_root / "packs").glob("*.pack")
            }
            fetched_urls: list[str] = []

            def pack_only_opener(url: str) -> bytes:
                fetched_urls.append(url)
                if url in remote_packs:
                    return remote_packs[url]
                raise HTTPError(url, 404, "Not Found", {}, None)

            from updater.story_pack import pack_stories_incremental
            res = pack_stories_incremental(
                gha_pool, [("tw", 10099)],
                public_pool_base="https://cdn.example/pool/",
                opener=pack_only_opener,
                publish_public_meta=True,
            )
            self.assertEqual(res["storiesUpdated"], 1)
            self.assertEqual(res["storyErrors"], [])
            self.assertEqual(res["missingLocalBlobs"], 0)
            self.assertGreater(res["packFetches"], 0)
            # Only pack URLs were fetched (ZERO 404s on pruned loose assets!).
            self.assertTrue(all("/packs/" in u for u in fetched_urls))
            # Local gha_root/assets/ was NOT polluted with re-downloaded old loose blobs!
            self.assertEqual([p.name for p in (gha_root / "assets").iterdir()], [Path(new_voice).name])
            mm_10099 = json.loads((gha_root / "meta/media-maps/tw/10099.json").read_bytes())
            self.assertEqual({i["kind"] for i in mm_10099["packs"]["items"]}, {"template", "model", "story", "shared"})
            verify_story_packs(gha_pool, regions="tw", adv_ids="10099", allow_pruned_loose=True, require_packs=True)



def _bump_int_same_len(n: int) -> int:
    s = str(n)
    for i in range(len(s) - 1, -1, -1):
        if s[i] != "9":
            return int(s[:i] + str(int(s[i]) + 1) + s[i + 1:])
    return int(s) - 1


class StoredInvariantAndRepairTests(unittest.TestCase):
    def setUp(self):
        import gzip
        self.gzip = gzip
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool_dir = Path(self.tmp.name) / "pool"
        self.root = self.pool_dir / "story-pool"
        self.root.mkdir(parents=True)

        self.moc_raw = b"MOC3-STORED-INVARIANT-" * 900
        self.tex_raw = b'{"textures":[1,2,3],"name":"shared"}' * 120
        self.font_a_raw = b'{"font":"ja-a","glyphs":' + b"1," * 200 + b"0}"
        self.font_b_raw = b'{"font":"ja-b","glyphs":' + b"2," * 180 + b"0}"
        self.voice_raw = b"OggS-voice-audio-payload" * 50

        self.moc_asset, self.moc_desc = self._put_gz(self.moc_raw, "moc3")
        self.tex_asset, self.tex_desc = self._put_gz(self.tex_raw, "json")
        self.fa_asset, self.fa_desc = self._put_gz(self.font_a_raw, "json")
        self.fb_asset, self.fb_desc = self._put_gz(self.font_b_raw, "json")
        self.voice_asset, self.voice_desc = self._put_plain(self.voice_raw, "m4a")

        self.moc_parts = {
            "parts": [
                ["0", self.moc_asset, self.moc_desc["size"], self.moc_desc["stored"]],
                ["1", self.tex_asset, self.tex_desc["size"], self.tex_desc["stored"]],
            ]
        }
        self.font_parts = {
            "parts": [
                ["0", self.fa_asset, self.fa_desc["size"], self.fa_desc["stored"]],
                ["1", self.fb_asset, self.fb_desc["size"], self.fb_desc["stored"]],
            ]
        }
        mm = {
            "name": "m_stored",
            "files": {
                "model.moc3": self.moc_desc,
                "tex/parts.json": self.moc_parts,
            },
        }
        mpath = self.root / "models/m_stored.json"
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_bytes(json.dumps(mm).encode("utf-8"))

        for reg, adv, mode in (("tw", 11014, 1), ("jp", 11015, 0)):
            media = {
                "format": "moenotes.story-media-map/1",
                "advId": adv,
                "asset": f"adv_{adv}",
                "playbackMode": mode,
                "models": {"m_stored": "models/m_stored.json"},
                "commonMediaFiles": {
                    "moc/alias.moc3": dict(self.moc_desc),
                    "tex/more.json": dict(self.tex_desc),
                    "audio/voice/v.m4a": dict(self.voice_desc),
                    "font/parts.json": json.loads(json.dumps(self.font_parts)),
                },
                "stages": {"stage0": dict(self.tex_desc)},
                "baseTemplates": {
                    "sceneBase": dict(self.tex_desc),
                    "uiBase": dict(self.moc_desc),
                    "fontsByLang": {"ja": json.loads(json.dumps(self.font_parts))},
                },
            }
            if mode == 1:
                media["overlay"] = {
                    "hostKind": "afterlive",
                    "hostDoc": dict(self.tex_desc),
                    "simpleUiByLang": {"ja": dict(self.moc_desc)},
                    "simpleFontsByLang": {"ja": json.loads(json.dumps(self.font_parts))},
                }
            for sub in ("internal", "meta"):
                mp = self.root / sub / "media-maps" / reg / f"{adv}.json"
                mp.parent.mkdir(parents=True, exist_ok=True)
                mp.write_bytes(json.dumps(media).encode("utf-8"))

        backfill_story_packs(self.pool_dir, regions="tw,jp", sync_meta=True)
        verify_story_packs(self.pool_dir, check_bytes=True)

    def _put_gz(self, raw: bytes, ext: str, level: int = 9):
        wire = self.gzip.compress(raw, compresslevel=level, mtime=0)
        asset = f"assets/{hashlib.sha256(raw).hexdigest()}.{ext}.gz"
        p = self.root / asset
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(wire)
        return asset, {"asset": asset, "size": len(raw), "stored": len(wire)}

    def _put_plain(self, raw: bytes, ext: str):
        asset = f"assets/{hashlib.sha256(raw).hexdigest()}.{ext}"
        p = self.root / asset
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        return asset, {"asset": asset, "size": len(raw)}

    def _mm_path(self, reg="tw", adv=11014, sub="internal") -> Path:
        return self.root / sub / "media-maps" / reg / f"{adv}.json"

    def _snapshot_tree(self) -> dict[str, bytes]:
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in sorted(self.root.rglob("*")) if p.is_file()
        }

    def test_verify_fails_on_model_and_media_map_stored_and_non_gz_size(self):
        # Media map single `.gz` stored mismatch (same digit length so only invariant catches it).
        p = self._mm_path()
        doc = json.loads(p.read_bytes())
        doc["commonMediaFiles"]["moc/alias.moc3"]["stored"] = _bump_int_same_len(self.moc_desc["stored"])
        p.write_bytes(json.dumps(doc).encode())
        with self.assertRaises(PackError) as ctx:
            verify_story_packs(self.pool_dir, regions="tw", adv_ids="11014")
        self.assertIn("stored mismatch", str(ctx.exception))

        # 4-tuple parts in overlay / stages and non-gz `size` invariant are also enforced.
        for sub, adv, reg in (("internal", 11014, "tw"), ("meta", 11014, "tw")):
            self._mm_path("tw", 11014, sub).write_bytes(self._orig_clean_mm(reg, adv).encode())
        clean = self._orig_clean_mm("tw", 11014)
        d2 = json.loads(clean)
        d2["overlay"]["simpleFontsByLang"]["ja"]["parts"][1][3] = _bump_int_same_len(self.fb_desc["stored"])
        p.write_bytes(json.dumps(d2).encode())
        with self.assertRaises(PackError) as ctx2:
            verify_story_packs(self.pool_dir, regions="tw", adv_ids="11014")
        self.assertIn("stored mismatch", str(ctx2.exception))

        # Non-gz `size` mismatch in media map.
        p.write_bytes(clean.encode())
        d3 = json.loads(clean)
        d3["commonMediaFiles"]["audio/voice/v.m4a"]["size"] = _bump_int_same_len(self.voice_desc["size"])
        p.write_bytes(json.dumps(d3).encode())
        with self.assertRaises(PackError) as ctx3:
            verify_story_packs(self.pool_dir, regions="tw", adv_ids="11014")
        self.assertIn("size mismatch", str(ctx3.exception))

        # Model manifest descriptor `stored` mismatch when pack manifest matches disk byte-for-byte:
        # write a custom model pack from the bad manifest and point media map at it.
        p.write_bytes(clean.encode())
        bad_mm = json.loads(clean)
        mpath = self.root / "models/m_stored.json"
        bad_model = json.loads(mpath.read_bytes())
        bad_model["files"]["model.moc3"]["stored"] = _bump_int_same_len(self.moc_desc["stored"])
        bad_bytes = json.dumps(bad_model).encode()
        mpath.write_bytes(bad_bytes)
        pack_res = write_pack_file(
            {
                "models/m_stored.json": bad_bytes,
                self.moc_asset: (self.root / self.moc_asset).read_bytes(),
                self.tex_asset: (self.root / self.tex_asset).read_bytes(),
            },
            "model",
            self.root / "packs",
        )
        item = {
            "kind": "model", "path": pack_res.path, "size": pack_res.size, "sha256": pack_res.sha256,
            "modelId": "m_stored",
            "provides": sorted(k for k in pack_res.entries if k.startswith("assets/")),
        }
        bad_mm["packs"]["items"] = [
            i for i in bad_mm["packs"]["items"] if not (i.get("kind") == "model")
        ] + [item]
        p.write_bytes(json.dumps(bad_mm).encode())
        with self.assertRaises(PackError) as ctx4:
            verify_story_packs(self.pool_dir, regions="tw", adv_ids="11014", allow_pruned_loose=False)
        self.assertIn("stored mismatch", str(ctx4.exception))

    def _orig_clean_mm(self, reg: str, adv: int) -> str:
        # Reconstruct clean map from the jp internal copy (advId differs only in advId/asset).
        jp = json.loads(self._mm_path("jp", 11015, "internal").read_bytes())
        jp["advId"] = adv
        jp["asset"] = f"adv_{adv}"
        jp["playbackMode"] = 1
        jp["overlay"] = {
            "hostKind": "afterlive",
            "hostDoc": dict(self.tex_desc),
            "simpleUiByLang": {"ja": dict(self.moc_desc)},
            "simpleFontsByLang": {"ja": json.loads(json.dumps(self.font_parts))},
        }
        return json.dumps(jp)

    def test_verify_fails_when_in_pack_model_manifest_differs_from_disk(self):
        mpath = self.root / "models/m_stored.json"
        # Same JSON semantics and descriptor values, only whitespace differs.
        mpath.write_bytes(json.dumps(json.loads(mpath.read_bytes()), indent=2).encode("utf-8"))
        with self.assertRaises(PackError) as ctx:
            verify_story_packs(self.pool_dir, regions="tw", adv_ids="11014", check_bytes=False)
        self.assertIn("differs byte-for-byte from disk", str(ctx.exception))

        # Meta-only divergence is also caught even when internal copy is clean.
        mpath.write_bytes(json.dumps(json.loads(mpath.read_bytes())).encode())
        # Restore exact original compact bytes by repairing (or rebuild from jp? use repair).
        repair_stored_lengths(self.pool_dir, apply=True, sync_meta=True)
        verify_story_packs(self.pool_dir)

    def test_repair_dry_run_apply_with_pruned_loose_and_idempotent(self):
        from updater.story_pack import repair_stored_lengths

        pruned = prune_loose_packed_assets(self.pool_dir, scope="non-audio", apply=True)
        self.assertGreater(pruned["deletedFiles"], 0)
        self.assertFalse((self.root / self.moc_asset).exists())
        verify_story_packs(self.pool_dir, allow_pruned_loose=True)

        # Simulate server-side overwrite of mutable JSONs from a differently compressed build.
        mpath = self.root / "models/m_stored.json"
        mm = json.loads(mpath.read_bytes())
        mm["files"]["model.moc3"]["stored"] = _bump_int_same_len(mm["files"]["model.moc3"]["stored"])
        mm["files"]["tex/parts.json"]["parts"][0][3] = _bump_int_same_len(mm["files"]["tex/parts.json"]["parts"][0][3])
        mpath.write_bytes(json.dumps(mm).encode())

        for reg, adv in (("tw", 11014), ("jp", 11015)):
            for sub in ("internal", "meta"):
                p = self._mm_path(reg, adv, sub)
                doc = json.loads(p.read_bytes())
                doc["commonMediaFiles"]["moc/alias.moc3"]["stored"] += 101
                doc["commonMediaFiles"]["font/parts.json"]["parts"][1][3] += 202
                doc["stages"]["stage0"]["stored"] += 7
                doc["baseTemplates"]["fontsByLang"]["ja"]["parts"][0][3] += 11
                if "overlay" in doc:
                    doc["overlay"]["hostDoc"]["stored"] += 13
                    doc["overlay"]["simpleUiByLang"]["ja"]["stored"] += 17
                    doc["overlay"]["simpleFontsByLang"]["ja"]["parts"][1][3] += 19
                # Drop `stored` on one `.gz` descriptor as well: player would compare wire vs `size`.
                del doc["commonMediaFiles"]["tex/more.json"]["stored"]
                p.write_bytes(json.dumps(doc).encode())

        before = self._snapshot_tree()
        dry = repair_stored_lengths(self.pool_dir, apply=False, sync_meta=True)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["modelsRepaired"], 1)
        self.assertGreaterEqual(dry["mediaMapsRepaired"], 2)
        self.assertGreater(dry["descriptorsRepaired"], 10)
        self.assertGreaterEqual(dry["modelPacksRebuilt"], 1)
        self.assertEqual(dry["missingAssets"], 0)
        self.assertGreater(dry["gzipAssetsVerified"], 0)
        self.assertEqual(self._snapshot_tree(), before)  # zero filesystem mutations in dry-run

        # Region-scoped apply only repairs tw media maps (shared model packs refs updated everywhere).
        tw_only = repair_stored_lengths(self.pool_dir, regions="tw", apply=False)
        self.assertEqual(tw_only["regions"], ["tw"])
        self.assertGreater(tw_only["descriptorsRepaired"], 0)
        self.assertEqual(self._snapshot_tree(), before)

        out = io.StringIO()
        from contextlib import redirect_stdout
        with redirect_stdout(out):
            rc = story_pack_main([
                "repair-stored", "--pool-dir", str(self.pool_dir), "--apply", "--sync-meta",
            ])
        self.assertEqual(rc, 0)
        cli_summary = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertTrue(cli_summary["ok"] and cli_summary["applied"] and cli_summary["verified"])
        self.assertGreaterEqual(cli_summary["oldSupersededPackFiles"], 1)
        self.assertGreater(cli_summary["oldSupersededPackBytes"], 0)
        for old_rel in cli_summary["supersededPackPaths"]:
            self.assertTrue((self.root / old_rel).is_file())  # old packs retained

        v = verify_story_packs(self.pool_dir, allow_pruned_loose=True, check_bytes=True)
        self.assertTrue(v["ok"])
        self.assertFalse((self.root / self.moc_asset).exists())  # loose blobs NOT re-materialized

        # Check model pack wire bytes for repaired `stored` and exact manifest parity.
        model_doc = json.loads(mpath.read_bytes())
        for mm_file in (self._mm_path("tw", 11014), self._mm_path("jp", 11015)):
            map_doc = json.loads(mm_file.read_bytes())
            for item in map_doc["packs"]["items"]:
                if item.get("kind") == "model":
                    hdr = parse_pack_header(self.root / item["path"])
                    self.assertEqual(read_pack_entry(self.root / item["path"], "models/m_stored.json", hdr), mpath.read_bytes())
                    for asset in item.get("provides", []):
                        self.assertIn(asset, hdr.entries)

        after_apply = self._snapshot_tree()
        second = repair_stored_lengths(self.pool_dir, apply=True, sync_meta=True)
        self.assertEqual(second["modelsRepaired"], 0)
        self.assertEqual(second["mediaMapsRepaired"], 0)
        self.assertEqual(second["descriptorsRepaired"], 0)
        self.assertEqual(second["modelPacksRebuilt"], 0)
        self.assertEqual(self._snapshot_tree(), after_apply)
        self.assertIn("files", model_doc)

    def test_repair_check_gzip_deep_verification_blocks_bad_uncompressed_size(self):
        from updater.story_pack import repair_stored_lengths

        mpath = self.root / "models/m_stored.json"
        mm = json.loads(mpath.read_bytes())
        mm["files"]["model.moc3"]["size"] = len(self.moc_raw) + 123
        mm["files"]["model.moc3"]["stored"] = mm["files"]["model.moc3"]["stored"] + 999
        mpath.write_bytes(json.dumps(mm).encode())
        with self.assertRaises(PackError):
            repair_stored_lengths(self.pool_dir, apply=False, check_gzip=True)
        # Explicit opt-out skips deep gzip check (length-only reconciliation).
        skipped = repair_stored_lengths(self.pool_dir, apply=False, check_gzip=False)
        self.assertEqual(skipped["gzipAssetsVerified"], 0)
        self.assertGreater(skipped["descriptorsRepaired"], 0)

    def test_pack_stories_incremental_reconciles_stored_from_existing_pack_blob(self):
        from urllib.error import HTTPError
        from updater.story_pack import pack_stories_incremental

        # Canonical existing pack already holds level-9 gzip wire (self.moc_asset).
        canon_wire = (self.root / self.moc_asset).read_bytes()
        alt_wire = self.gzip.compress(self.moc_raw, compresslevel=1, mtime=0)
        if len(alt_wire) == len(canon_wire):
            alt_wire = self.gzip.compress(self.moc_raw, compresslevel=6, mtime=0)
        self.assertNotEqual(len(alt_wire), len(canon_wire))

        # GHA runner state after pull-meta + ingest: models/ and internal/meta media maps updated
        # with alt_wire length; local assets/ has alt_wire loose; remote packs/ & old manifests exist.
        mpath = self.root / "models/m_stored.json"
        gha_mm = json.loads(mpath.read_bytes())
        gha_mm["files"]["model.moc3"]["stored"] = len(alt_wire)
        mpath.write_bytes(json.dumps(gha_mm).encode())
        (self.root / self.moc_asset).write_bytes(alt_wire)

        gha_media_path = self.root / "internal/media-maps/tw/11099.json"
        new_media = json.loads(self._mm_path("tw", 11014).read_bytes())
        new_media.pop("packs", None)
        new_media["advId"] = 11099
        new_media["asset"] = "adv_11099"
        new_media["commonMediaFiles"] = {
            "moc/alias.moc3": {"asset": self.moc_asset, "size": len(self.moc_raw), "stored": len(alt_wire)}
        }
        gha_media_path.parent.mkdir(parents=True, exist_ok=True)
        gha_media_path.write_bytes(json.dumps(new_media).encode())

        remote_packs = {
            f"https://cdn.example/pool/packs/{p.name}": p.read_bytes()
            for p in (self.root / "packs").glob("*.pack")
        }

        def opener(url: str) -> bytes:
            if url in remote_packs:
                return remote_packs[url]
            raise HTTPError(url, 404, "Not Found", {}, None)

        res = pack_stories_incremental(
            self.pool_dir, [("tw", 11099)],
            public_pool_base="https://cdn.example/pool/",
            opener=opener, publish_public_meta=True,
        )
        self.assertEqual(res["storiesUpdated"], 1)
        self.assertGreaterEqual(res["storedDescriptorsReconciled"], 2)

        out_mm = json.loads(self._mm_path("tw", 11099, "meta").read_bytes())
        self.assertEqual(out_mm["commonMediaFiles"]["moc/alias.moc3"]["stored"], len(canon_wire))
        self.assertEqual(json.loads(mpath.read_bytes())["files"]["model.moc3"]["stored"], len(canon_wire))
        # Original story's media map stored remains canonical L1 (no churn).
        self.assertEqual(
            json.loads(self._mm_path("tw", 11014).read_bytes())["commonMediaFiles"]["moc/alias.moc3"]["stored"],
            len(canon_wire),
        )
        # Simulate GHA loose-asset prune before push so local loose length drift doesn't mask pack verify.
        (self.root / self.moc_asset).unlink()
        verify_story_packs(self.pool_dir, regions="tw", adv_ids="11099", allow_pruned_loose=True, check_bytes=True)


from updater.story_pack import repair_stored_lengths  # noqa: E402
import io  # noqa: E402

class LanguageFilesBackfillTests(unittest.TestCase):
    LANGS = ("ja", "en", "zh-Hant", "zh-Hans", "ko")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool_dir = Path(self.tmp.name) / "pool"
        self.story_root = self.pool_dir / "story-pool"
        self.story_root.mkdir(parents=True)

        self.scene_desc = put_blob(self.story_root, b'{"scene":true}', "json")[1]
        self.ui_desc = put_blob(self.story_root, b'{"ui":true}', "json")[1]
        self.fonts_json_desc = put_blob(self.story_root, b'{"fonts":1}', "json")[1]
        base_templates = {
            "sceneBase": self.scene_desc,
            "uiBase": self.ui_desc,
            "fontsByLang": {lang: self.fonts_json_desc for lang in self.LANGS},
        }

        # Model pack blob that also appears in languageFilesByLang (loose file later deleted).
        self.model_tex_asset, self.model_tex_desc = put_blob(self.story_root, b"\x89PNG" + b"m" * 4000, "png")
        model_doc = {"id": "m_lang", "files": {"tex/0.png": self.model_tex_desc}}
        (self.story_root / "models").mkdir(parents=True, exist_ok=True)
        (self.story_root / "models" / "m_lang.json").write_text(json.dumps(model_doc), encoding="utf-8")

        # Story A packed PNGs: one also referenced by story B's languageFilesByLang.
        self.shared_bg_asset, self.shared_bg_desc = put_blob(self.story_root, b"\x89PNG" + b"s" * 3000, "png")
        self.packed_only_asset, self.packed_only_desc = put_blob(self.story_root, b"\x89PNG" + b"p" * 3500, "png")

        self.text_assets: dict[tuple[int, str], str] = {}
        self.font_atlas_assets: list[str] = []
        for adv_id in (10000, 10109):
            files_common = {"audio/voice/v.m4a": put_blob(self.story_root, f"voice-{adv_id}".encode() * 100, "m4a")[1]}
            if adv_id == 10000:
                files_common["textures/shared_bg.png"] = self.shared_bg_desc
                files_common["textures/packed_only.png"] = self.packed_only_desc
            mm = {
                "format": "moenotes.story-media-map/1",
                "advId": adv_id,
                "asset": f"adv_{adv_id}",
                "playbackMode": 0,
                "models": {"m_lang": "models/m_lang.json"},
                "stages": {},
                "baseTemplates": base_templates,
                "commonMediaFiles": files_common,
            }
            mm_dir = self.story_root / "internal" / "media-maps" / "tw"
            mm_dir.mkdir(parents=True, exist_ok=True)
            (mm_dir / f"{adv_id}.json").write_text(json.dumps(mm), encoding="utf-8")

            languages = {}
            for idx, lang in enumerate(self.LANGS):
                atlas_asset, atlas_desc = put_blob(
                    self.story_root, f"atlas-{adv_id}-{lang}".encode() * 500, "png"
                )
                self.font_atlas_assets.append(atlas_asset)
                payload = json.dumps({"lang": lang, "adv": adv_id}, sort_keys=True).encode("utf-8")
                text_asset, wire, text_desc = make_asset(payload, "json", compress=True)
                wire_path = self.story_root / text_asset
                wire_path.parent.mkdir(parents=True, exist_ok=True)
                wire_path.write_bytes(wire)
                self.text_assets[(adv_id, lang)] = text_asset
                bad_desc = dict(text_desc, stored=text_desc["stored"] + 13)
                lang_files = {
                    f"ui/fonts/font_Noto_Sans_CJK_{lang}_SDF__0.png": atlas_desc,
                    f"ui/simple/fonts/atlas_{lang}_0.png": atlas_desc,
                    "text.json": bad_desc,
                    "ui/fonts.json": self.fonts_json_desc,
                    "ui/languages.json": self.fonts_json_desc,
                    "ui/ui.json": self.ui_desc,
                }
                if adv_id == 10000 and lang == "ja":
                    lang_files["ui/fonts/model_tex_copy.png"] = self.model_tex_desc
                if adv_id == 10109 and lang == "en":
                    lang_files["ui/fonts/shared_bg_lang.png"] = self.shared_bg_desc
                languages[lang] = {"files": lang_files}

            manifest = {
                "format": "ournotes.story-manifest/2",
                "advId": adv_id,
                "files": {"episode.json": self.scene_desc},
                "languages": languages,
            }
            m_dir = self.story_root / "internal" / "manifests" / "tw"
            m_dir.mkdir(parents=True, exist_ok=True)
            (m_dir / f"{adv_id}.json").write_text(json.dumps(manifest), encoding="utf-8")

        backfill_story_packs(self.pool_dir, regions="tw", sync_meta=True)
        # Prune one model texture from loose disk to prove in-pack wire-size resolution works.
        (self.story_root / self.model_tex_asset).unlink()

    def test_backfill_language_files_dry_run_apply_sync_meta_and_verify(self):
        mm_internal_path = self.story_root / "internal" / "media-maps" / "tw" / "10000.json"
        meta_path = self.story_root / "meta" / "media-maps" / "tw" / "10000.json"
        packs_before = {
            adv: json.loads((self.story_root / "internal" / "media-maps" / "tw" / f"{adv}.json").read_bytes())["packs"]
            for adv in (10000, 10109)
        }
        pack_files_before = {p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")}
        meta_before = meta_path.read_bytes()

        dry = backfill_language_files(self.pool_dir, regions="tw,jp", apply=False, sync_meta=True)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["mediaMapsScanned"], 2)
        self.assertEqual(dry["mediaMapsUpdated"], 2)
        self.assertEqual(dry["mediaMapFilesWritten"], 0)
        self.assertNotIn("languageFilesByLang", json.loads(mm_internal_path.read_bytes()))
        self.assertEqual(meta_path.read_bytes(), meta_before)

        applied = backfill_language_files(self.pool_dir, regions="tw,jp", apply=True, sync_meta=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["mediaMapsUpdated"], 2)
        self.assertEqual(applied["missingAssets"], 0, applied["missingAssetPaths"])

        for adv_id in (10000, 10109):
            mm = json.loads((self.story_root / "internal" / "media-maps" / "tw" / f"{adv_id}.json").read_bytes())
            self.assertEqual(mm["packs"], packs_before[adv_id])
            by_lang = mm["languageFilesByLang"]
            self.assertEqual(set(by_lang), set(self.LANGS))
            for lang in self.LANGS:
                self.assertIn(f"ui/fonts/font_Noto_Sans_CJK_{lang}_SDF__0.png", by_lang[lang])
                self.assertIn(f"ui/simple/fonts/atlas_{lang}_0.png", by_lang[lang])
                self.assertIn("text.json", by_lang[lang])
                self.assertNotIn("ui/fonts.json", by_lang[lang])
                self.assertNotIn("ui/languages.json", by_lang[lang])
                self.assertNotIn("ui/ui.json", by_lang[lang])
                text_desc = by_lang[lang]["text.json"]
                text_asset = self.text_assets[(adv_id, lang)]
                self.assertEqual(text_desc["stored"], (self.story_root / text_asset).stat().st_size)
            meta_mm = json.loads((self.story_root / "meta" / "media-maps" / "tw" / f"{adv_id}.json").read_bytes())
            self.assertEqual(meta_mm, mm)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE((self.story_root / "internal" / "media-maps" / "tw" / f"{adv_id}.json").stat().st_mode), 0o644)

        self.assertIn(
            "ui/fonts/model_tex_copy.png",
            json.loads(mm_internal_path.read_bytes())["languageFilesByLang"]["ja"],
        )
        self.assertFalse((self.story_root / self.model_tex_asset).exists())
        pack_files_after = {p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")}
        self.assertEqual(set(pack_files_before), set(pack_files_after))
        for name in pack_files_before:
            self.assertEqual(pack_files_before[name], pack_files_after[name])

        verified = verify_story_packs(self.pool_dir, regions="tw", allow_pruned_loose=True)
        self.assertTrue(verified["ok"])

        # Second apply is a complete no-op (idempotent).
        second = backfill_language_files(self.pool_dir, regions="tw,jp", apply=True, sync_meta=True)
        self.assertEqual(second["mediaMapsUpdated"], 0)
        self.assertEqual(second["mediaMapFilesWritten"], 0)
        self.assertEqual(second["descriptorsReconciled"], 0)

        # CLI entry point.
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = story_pack_main(["backfill-lang-files", "--pool-dir", str(self.pool_dir), "--regions", "tw", "--apply", "--sync-meta"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_backfill_episode_files_dry_run_apply_sync_meta_and_cli(self):
        import contextlib
        import io

        mm_path = self.story_root / "internal" / "media-maps" / "tw" / "10000.json"
        meta_path = self.story_root / "meta" / "media-maps" / "tw" / "10000.json"
        thin_path = self.story_root / "internal" / "manifests" / "tw" / "10000.json"

        # Use a dedicated gzipped episode JSON blob rather than the shared scene fixture descriptor.
        payload = json.dumps({"advId": 10000, "commands": [], "text": {}}, sort_keys=True).encode("utf-8")
        ep_asset, ep_wire, ep_desc = make_asset(payload, "json", compress=True)
        ep_wire_path = self.story_root / ep_asset
        ep_wire_path.parent.mkdir(parents=True, exist_ok=True)
        ep_wire_path.write_bytes(ep_wire)
        thin = json.loads(thin_path.read_bytes())
        thin["files"]["episode.json"] = ep_desc
        thin_path.write_text(json.dumps(thin), encoding="utf-8")

        # Second story uses a split (`parts`) episode descriptor as production's writer emits for large episodes.
        p1_raw = b'10109'
        p2_raw = b'[[0,2]]'
        p1_a, p1_desc = put_blob(self.story_root, p1_raw, "json")
        p2_a, p2_desc = put_blob(self.story_root, p2_raw, "json")
        rebuilt = b'{"advId":' + p1_raw + b',"commands":' + p2_raw + b'}'
        parts_desc = {
            "parts": [
                ["advId", p1_a, p1_desc["size"]],
                ["commands", p2_a, p2_desc["size"]],
            ],
            "size": len(rebuilt),
        }
        thin2_path = self.story_root / "internal" / "manifests" / "tw" / "10109.json"
        thin2 = json.loads(thin2_path.read_bytes())
        thin2["files"]["episode.json"] = parts_desc
        thin2_path.write_text(json.dumps(thin2), encoding="utf-8")

        packs_before = json.loads(mm_path.read_bytes())["packs"]
        pack_files_before = {p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")}
        meta_before = meta_path.read_bytes()

        dry = backfill_episode_files(self.pool_dir, regions="tw", adv_ids="10000,10109", apply=False, sync_meta=True)
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["mediaMapsScanned"], 2)
        self.assertEqual(dry["mediaMapsUpdated"], 2)
        self.assertEqual(dry["mediaMapFilesWritten"], 0)
        self.assertEqual(meta_path.read_bytes(), meta_before)

        applied = backfill_episode_files(self.pool_dir, regions="tw", adv_ids="10000,10109", apply=True, sync_meta=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["missingAssets"], 0)
        mm = json.loads(mm_path.read_bytes())
        self.assertEqual(mm["packs"], packs_before)
        self.assertEqual(mm["episodeFile"]["asset"], ep_asset)
        self.assertEqual(mm["episodeFile"]["stored"], len(ep_wire))
        self.assertEqual(json.loads(meta_path.read_bytes()), mm)
        self.assertEqual({p.name: p.read_bytes() for p in (self.story_root / "packs").glob("*.pack")}, pack_files_before)

        second = backfill_episode_files(self.pool_dir, regions="tw", adv_ids="10000", apply=True, sync_meta=True)
        self.assertEqual(second["mediaMapsUpdated"], 0)
        self.assertEqual(second["mediaMapFilesWritten"], 0)
        mm2 = json.loads((self.story_root / "internal" / "media-maps" / "tw" / "10109.json").read_bytes())
        self.assertEqual(mm2["episodeFile"]["parts"], parts_desc["parts"])
        self.assertTrue(verify_story_packs(self.pool_dir, regions="tw", allow_pruned_loose=True)["ok"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = story_pack_main(["backfill-episode-files", "--pool-dir", str(self.pool_dir), "--regions", "tw", "--adv-id", "10000", "--apply", "--sync-meta"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

    def test_prune_loose_protects_uncovered_language_files_assets(self):
        res = backfill_language_files(self.pool_dir, regions="tw", apply=True, sync_meta=True)
        self.assertEqual(res["missingAssets"], 0, res["missingAssetPaths"])

        # Re-create the model tex loose file only to ensure non-language loose files are not special-cased;
        # shared_bg is referenced ONLY by story B's languageFilesByLang (plus A's packed commonMediaFiles).
        prune = prune_loose_packed_assets(
            self.pool_dir, scope="non-audio", keep_audio=False, verify_packs=True, apply=True,
        )
        self.assertTrue(prune["candidateFiles"] >= 1)
        self.assertFalse((self.story_root / self.packed_only_asset).exists(), "packed-only blob should be pruned")
        self.assertTrue((self.story_root / self.shared_bg_asset).exists(), "languageFilesByLang loose blob must be protected")
        verify_story_packs(self.pool_dir, regions="tw", allow_pruned_loose=True)


if __name__ == "__main__":
    unittest.main()
