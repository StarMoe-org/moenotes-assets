"""Synthetic tests for deploy.prepare_recognition (no network)."""
import io
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import Image

from deploy import prepare_recognition as recognition
from updater import companions
from updater.publication import digest


MODEL_NAMES = ("models/locator.onnx", "models/member-encoder.onnx", "models/snap-encoder.onnx",
               "models/member-fields.onnx", "models/snap-fields.onnx", "models/member-rank.onnx",
               "models/snap-rank.onnx")
RUNTIME_NAMES = ("runtime/ort.wasm.min.js", "runtime/ort-wasm-simd-threaded.mjs",
                 "runtime/ort-wasm-simd-threaded.wasm")
REGION_ORDER = ("hk-tw-mo", "en", "kr", "jp")


def write(root, name, data):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def member_card(card_id, asset_id, character_id, rarity=2, card_type=5, group=1):
    return {"_id": card_id, "_assetID": asset_id, "_characterID": character_id, "_rarity": rarity,
            "_cardType": card_type, "_memberCardLevelGroup": group}


def snap_card(card_id, asset_id, character_ids, rarity=2, card_type=5, group=1, rank_group=1):
    return {"_id": card_id, "_assetID": asset_id, "_characterIDs": character_ids, "_rarity": rarity,
            "_cardType": card_type, "_supportCardLevelGroup": group, "_supportCardRankGroup": rank_group}


def level_rows(group, levels):
    return [{"_id": index + 1, "_group": group, "_level": level} for index, level in enumerate(levels)]


def member_limit_rows(pairs):
    return [{"_id": index + 1, "_rarity": rarity, "_limitLevel": limit} for index, (rarity, limit) in enumerate(pairs)]


def snap_rank_rows(pairs):
    return [{"_id": index + 1, "_group": group, "_limitLevel": limit} for index, (group, limit) in enumerate(pairs)]


def default_region(member=None, snap=None, member_levels=None, member_limits=None,
                   snap_levels=None, snap_ranks=None):
    return {
        "MasterMemberCard": member if member is not None else [member_card(1, 1, 1)],
        "MasterSupportCard": snap if snap is not None else [snap_card(1, 1, [1])],
        "MasterMemberCardLevel": member_levels if member_levels is not None else level_rows(1, [1, 60]),
        "MasterMemberCardLevelLimit": member_limits if member_limits is not None else member_limit_rows([(2, 30)]),
        "MasterSupportCardLevel": snap_levels if snap_levels is not None else level_rows(1, [1, 60]),
        "MasterSupportCardRank": snap_ranks if snap_ranks is not None else snap_rank_rows([(1, 30)]),
    }


def make_master(root, regions):
    root = Path(root)
    index = {"schema_version": 1, "regions": {}}
    for region, tables in regions.items():
        version = f"version-{region}"
        manifest = json.dumps({"version": version, "files": []}, separators=(",", ":")).encode()
        write(root, f"{region}/MasterManifest.json", manifest)
        index["regions"][region] = {"version": version, "data_path": region,
                                    "manifest_sha256": digest(manifest)}
        for table, rows in tables.items():
            raw = json.dumps({"_allData": rows}, separators=(",", ":")).encode()
            write(root, f"{region}/{table}.json", raw)
    write(root, "current_version.json", json.dumps(index, sort_keys=True).encode())
    return root


def make_store(root, entries_by_language):
    root = Path(root)
    languages = {}
    for language, records in entries_by_language.items():
        entries = {}
        for key, filename, data in records:
            sha = digest(data)
            write(root, f"store/{sha[:2]}/{sha}.webp", data)
            entries[key] = {"converter": "image", "files": {filename: {
                "sha256": sha, "bytes": len(data), "media_type": "image/webp"}}}
        languages[language] = {"entries": entries}
    version = json.dumps({"format": "moenotes.assets/1", "languages": languages},
                         sort_keys=True, separators=(",", ":")).encode()
    revision = digest(version)
    write(root, f"published/assets/versions/{revision}.json", version)
    write(root, "published/assets/current.json", json.dumps({"revision": revision}).encode())
    return root


def synthetic_pin_data():
    pinned = {}
    for name in MODEL_NAMES:
        pinned[name] = b"SYNTHETIC MODEL " + name.encode()
    for name in RUNTIME_NAMES:
        pinned[name] = b"SYNTHETIC RUNTIME " + name.encode()
    pins = {name: (digest(data), len(data), name.rsplit(".", 1)[1]) for name, data in pinned.items()}
    runtime = {"glue": pins["runtime/ort.wasm.min.js"],
               "module": pins["runtime/ort-wasm-simd-threaded.mjs"],
               "wasm": pins["runtime/ort-wasm-simd-threaded.wasm"]}
    return pinned, pins, runtime


@contextmanager
def synthetic_pins(pins, runtime):
    with patch.dict(companions.RECOGNITION_PINS, pins, clear=True), \
            patch.dict(companions.MIT_RUNTIME, runtime, clear=True):
        yield


def synthetic_spec(pins):
    pipeline = {
        "tiles": {"member": [224, 294], "snap": [326, 184]},
        "locator": {"model": "models/locator.onnx", "longEdge": 640, "multiple": 32, "pad": 128,
                    "classes": ["member", "snap"], "stride": 8, "threshold": 0.4, "minVisible": 0.5,
                    "overlap": 0.5, "maxPeaks": 300, "maxDetections": 200},
        "encoders": {
            "member": {"model": "models/member-encoder.onnx", "input": [160, 128], "inset": 6,
                       "similarity": 0.88, "margin": 0.15},
            "snap": {"model": "models/snap-encoder.onnx", "input": [128, 224], "inset": 6,
                     "similarity": 0.81, "margin": 0.16},
        },
        "fields": {
            "member": {"model": "models/member-fields.onnx", "input": [56, 144], "classes": 106,
                       "left": -6, "bottom": 56, "width": 144, "height": 56, "edge": 2,
                       "confidence": 0.9994, "margin": 0.5},
            "snap": {"model": "models/snap-fields.onnx", "input": [56, 144], "classes": 101,
                     "left": -6, "bottom": 56, "width": 144, "height": 56, "edge": 2,
                     "confidence": 0.995, "margin": 0.5},
        },
        "ranks": {
            "member": {"model": "models/member-rank.onnx", "input": [48, 48], "classes": 6,
                       "center": [194.5, 267.2], "size": 96, "icon": [64, 59.6078431372549], "edge": 2,
                       "confidence": 0.9998, "margin": 0.5},
            "snap": {"model": "models/snap-rank.onnx", "input": [48, 48], "classes": 6,
                     "center": [306.1, 153.8], "size": 96, "icon": [64, 59.6078431372549], "edge": 2,
                     "confidence": 0.995, "margin": 0.5},
        },
    }
    return {
        "format": recognition.SPEC_FORMAT,
        "release": "synthetic-test",
        "source": "https://github.com/empty-sekai/ournotes-boxlens/releases/tag/synthetic-test",
        "files": {name: {"sha256": sha, "bytes": size, "ext": ext}
                  for name, (sha, size, ext) in pins.items()},
        "runtime": {"glue": "runtime/ort.wasm.min.js", "module": "runtime/ort-wasm-simd-threaded.mjs",
                    "wasm": "runtime/ort-wasm-simd-threaded.wasm"},
        "pipeline": pipeline,
        "galleries": {"gallery": {"builder": "encoder-embed/1", "requirements": []}},
    }


def write_spec(root, pins):
    path = Path(root) / "recognition-runtime.json"
    path.write_text(json.dumps(synthetic_spec(pins)), encoding="utf-8")
    return path


def default_store_entries():
    return {"zh-cn": [("MemberCard/1/member_thumbnail", "square.webp", b"member-thumb-1"),
                      ("MemberCard/2/member_thumbnail", "square.webp", b"member-thumb-2"),
                      ("MemberCard/3/member_thumbnail", "square.webp", b"member-thumb-3"),
                      ("SupportCard/1/snap_thumbnail", "snap_thumbnail.webp", b"snap-thumb-1")]}


def fake_gallery(spec, cards, images, models):
    result = {}
    for kind in ("member", "snap"):
        indices = [index for index, card in enumerate(cards) if card["kind"] == kind]
        vectors = np.zeros((len(indices), 4), dtype="<f4")
        vectors[:, 0] = 1.0
        result[kind] = {
            "cards": indices, "vectors": vectors,
            "steps": [[{"size": [1, 1], "filter": "test"}] for _ in indices],
            "model": spec["pipeline"]["encoders"][kind]["model"],
        }
    return result


def fake_decode(raw, art):
    art["width"], art["height"] = 224, 294
    return SimpleNamespace(width=224, height=294)


class RecognitionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))

    # ------------------------------------------------------------ catalog rules
    def test_catalog_union_priority_identity_and_level_limits(self):
        base = {region: default_region() for region in ("hk-tw-mo", "en", "kr")}
        base["hk-tw-mo"] = default_region(
            member=[member_card(1, 1, 1), member_card(2, 2, 2, rarity=2)],
            member_levels=level_rows(1, [1, 60]),
            member_limits=member_limit_rows([(2, 50), (3, 55)]))
        base["en"] = default_region(
            member=[member_card(1, 1, 1), member_card(2, 2, 2, rarity=3), member_card(3, 3, 3, rarity=3)],
            member_levels=level_rows(1, [1, 60]),
            member_limits=member_limit_rows([(2, 50), (3, 55)]))
        base["kr"] = default_region(member=[member_card(1, 1, 1)])
        root = make_master(self.base / "master", base)
        sources = recognition.master_sources(root, ("hk-tw-mo", "en", "kr"))
        self.assertEqual([source["region"] for source in sources], ["hk-tw-mo", "en", "kr"])
        cards, warnings = recognition.catalog(sources)
        members = [card for card in cards if card["kind"] == "member"]
        self.assertEqual([card["id"] for card in members], ["1", "2", "3"])
        first = members[0]
        self.assertEqual(first["identity"], {"assetId": "1", "characterIds": ["1"], "rarity": 2, "cardType": 5})
        self.assertEqual(first["regions"], ["hk-tw-mo", "en", "kr"])
        self.assertEqual(first["source"], "hk-tw-mo")
        self.assertEqual(first["levelLimit"], 50)
        second = members[1]
        self.assertEqual(second["source"], "hk-tw-mo")
        self.assertEqual(second["identity"]["rarity"], 2)
        self.assertEqual(second["regions"], ["hk-tw-mo"])
        self.assertEqual(second["levelLimit"], 50)
        self.assertTrue(any("member:2" in warning and "en" in warning for warning in warnings))
        third = members[2]
        self.assertEqual(third["source"], "en")
        self.assertEqual(third["regions"], ["en"])
        self.assertEqual(third["levelLimit"], 55)
        self.assertEqual([card["kind"] for card in cards].count("member"), 3)
        self.assertEqual([card["kind"] for card in cards].count("snap"), 1)

    def test_master_sources_rejects_tampered_manifest_and_missing_table(self):
        root = make_master(self.base / "bad-master", {region: default_region() for region in REGION_ORDER})
        (root / "hk-tw-mo" / "MasterMemberCard.json").unlink()
        with self.assertRaisesRegex(recognition.RecognitionError, "missing MasterMemberCard"):
            recognition.master_sources(root, ("hk-tw-mo",))
        root2 = make_master(self.base / "bad-manifest", {region: default_region() for region in REGION_ORDER})
        document = json.loads((root2 / "current_version.json").read_bytes())
        document["regions"]["hk-tw-mo"]["manifest_sha256"] = "0" * 64
        (root2 / "current_version.json").write_bytes(json.dumps(document).encode())
        with self.assertRaisesRegex(recognition.RecognitionError, "MasterManifest.json SHA-256 differs"):
            recognition.master_sources(root2, ("hk-tw-mo",))

    # ------------------------------------------------------------ pinned files
    def test_pin_verification_is_fail_closed(self):
        pinned, pins, runtime = synthetic_pin_data()
        with synthetic_pins(pins, runtime):
            self.assertEqual(recognition.verify_pins(dict(pinned)), pinned)
            missing = dict(pinned)
            missing.pop("models/locator.onnx")
            with self.assertRaisesRegex(recognition.RecognitionError, "file set differs"):
                recognition.verify_pins(missing)
            short = dict(pinned)
            short["models/locator.onnx"] = short["models/locator.onnx"][:-1]
            with self.assertRaisesRegex(recognition.RecognitionError, "byte count differs"):
                recognition.verify_pins(short)
            changed = dict(pinned)
            value = bytearray(changed["models/locator.onnx"])
            value[0] ^= 0xFF
            changed["models/locator.onnx"] = bytes(value)
            with self.assertRaisesRegex(recognition.RecognitionError, "SHA-256 differs"):
                recognition.verify_pins(changed)

    def test_local_spec_pin_mismatch_is_rejected(self):
        spec = json.loads((recognition.SPEC_PATH).read_text(encoding="utf-8"))
        spec["files"]["models/locator.onnx"]["sha256"] = "0" * 64
        path = self.base / "tampered-spec.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        with self.assertRaisesRegex(recognition.RecognitionError, "pin differs from updater.companions.RECOGNITION_PINS"):
            recognition.load_spec(path)

    def test_fetch_models_extracts_only_pinned_models_and_checks_zip(self):
        import zipfile
        top = recognition.WEIGHTS_TOP
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name in MODEL_NAMES:
                archive.writestr(f"{top}/{name}", b"model-" + name.encode())
        archive_path = self.base / recognition.WEIGHTS_ZIP
        archive_path.write_bytes(buffer.getvalue())
        with patch.object(recognition, "fetch_bytes", return_value=digest(archive_path.read_bytes()).encode()), \
                patch.object(recognition, "download_cached", return_value=archive_path):
            models = recognition.fetch_models(self.base / "cache")
        self.assertEqual(set(models), set(MODEL_NAMES))
        self.assertEqual(models["models/locator.onnx"], b"model-" + b"models/locator.onnx")
        bad = self.base / "bad.zip"
        bad.write_bytes(b"not a zip")
        with patch.object(recognition, "fetch_bytes", return_value=digest(bad.read_bytes()).encode()), \
                patch.object(recognition, "download_cached", return_value=bad), \
                self.assertRaisesRegex(recognition.RecognitionError, "invalid ZIP"):
            recognition.fetch_models(self.base / "cache2")

    def test_fetch_runtime_checks_npm_integrity_and_extracts_only_runtime_files(self):
        import base64
        import hashlib
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for member in recognition.NPM_MEMBERS.values():
                data = b"runtime-" + member.encode()
                info = tarfile.TarInfo(member)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            extra = b"README"
            info = tarfile.TarInfo("package/README.md")
            info.size = len(extra)
            archive.addfile(info, io.BytesIO(extra))
        tgz = buffer.getvalue()
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(tgz).digest()).decode()
        metadata = json.dumps({"name": "onnxruntime-web", "version": recognition.NPM_VERSION,
                               "dist": {"tarball": recognition.NPM_TARBALL, "integrity": integrity}}).encode()

        def fetch(url, **kwargs):
            if url == recognition.NPM_METADATA:
                return metadata
            if url == recognition.NPM_TARBALL:
                return tgz
            raise AssertionError(url)

        cache = self.base / "npm-cache"
        cache.mkdir()
        (cache / f"onnxruntime-web-{recognition.NPM_VERSION}.tgz").write_bytes(b"corrupt cached tarball")
        with patch.object(recognition, "fetch_bytes", fetch), \
                patch.object(recognition.time, "sleep", lambda *_a: None):
            runtime = recognition.fetch_runtime(cache)
        self.assertEqual(set(runtime), set(RUNTIME_NAMES))
        for logical, member in recognition.NPM_MEMBERS.items():
            self.assertEqual(runtime[logical], b"runtime-" + member.encode())
        bad_metadata = json.dumps({"name": "onnxruntime-web", "version": recognition.NPM_VERSION,
                                   "dist": {"tarball": recognition.NPM_TARBALL, "integrity": "sha512-" +
                                            base64.b64encode(b"short").decode()}}).encode()
        with patch.object(recognition, "fetch_bytes", lambda *a, **k: bad_metadata):
            with self.assertRaisesRegex(recognition.RecognitionError, "malformed sha512"):
                recognition.fetch_runtime(self.base / "npm-cache2")

    # ------------------------------------------------------------ local store artwork
    def test_local_store_thumbnail_reading_and_integrity(self):
        root = make_store(self.base / "store", default_store_entries())
        languages = recognition.load_asset_publication(root)
        cards, _ = recognition.catalog(recognition.master_sources(
            make_master(self.base / "master", {region: default_region() for region in REGION_ORDER}),
            ("hk-tw-mo", "en", "kr", "jp")))
        resolved = recognition.resolve_art(cards, languages, root)
        self.assertEqual(len(resolved), 2)
        first_art, first_raw = resolved[0]
        self.assertEqual(first_art["assetPath"], "tw/zh-Hans/MemberCard/1/member_thumbnail/square.webp")
        self.assertEqual(first_art["sha256"], digest(b"member-thumb-1"))
        self.assertEqual(first_raw, b"member-thumb-1")
        self.assertEqual(resolved[1][0]["assetPath"], "tw/zh-Hans/SupportCard/1/snap_thumbnail/snap_thumbnail.webp")

        blob = root / "store" / digest(b"member-thumb-1")[:2] / f"{digest(b'member-thumb-1')}.webp"
        blob.write_bytes(b"tampered-thumb")
        with self.assertRaisesRegex(recognition.RecognitionError, "SHA-256 differs"):
            recognition.resolve_art(cards, languages, root)

        missing_store = make_store(self.base / "store-missing", {"zh-cn": [
            ("MemberCard/1/member_thumbnail", "square.webp", b"member-thumb-1")]})
        with self.assertRaisesRegex(recognition.RecognitionError, "local assets lack SupportCard/1/snap_thumbnail"):
            recognition.resolve_art(cards, recognition.load_asset_publication(missing_store), missing_store)

        bad_store = make_store(self.base / "store-bad", default_store_entries())
        pointer = bad_store / "published/assets/current.json"
        revision = json.loads(pointer.read_bytes())["revision"]
        version_path = bad_store / "published/assets/versions" / f"{revision}.json"
        version_path.write_bytes(version_path.read_bytes() + b" ")
        with self.assertRaisesRegex(recognition.RecognitionError, "digest mismatch"):
            recognition.load_asset_publication(bad_store)

    def test_resolve_art_passes_public_cdn_paths_without_tw_prefix(self):
        from deploy import store_cache

        root = make_store(self.base / "store-public", {
            "zh-cn": [("MemberCard/1/member_thumbnail", "square.webp", b"member-thumb-1")],
            "en-us": [("SupportCard/1/snap_thumbnail", "snap_thumbnail.webp", b"snap-thumb-1")],
        })
        languages = recognition.load_asset_publication(root)
        master = make_master(self.base / "master-public", {
            "hk-tw-mo": default_region(member=[member_card(1, 1, 1)], snap=[]),
            "en": default_region(member=[], snap=[snap_card(1, 1, [1])]),
        })
        cards, _ = recognition.catalog(recognition.master_sources(master, ("hk-tw-mo", "en")))
        captured = {}

        def fake_ensure(store, paths, group, *, public_urls=None):
            captured.update(paths=list(paths), group=group, public_urls=dict(public_urls or {}))

        with patch.object(store_cache, "ensure_blobs", fake_ensure):
            resolved = recognition.resolve_art(cards, languages, root)
        self.assertEqual(len(resolved), 2)
        self.assertEqual(captured["group"], "recognition-encoder")
        member_sha, snap_sha = digest(b"member-thumb-1"), digest(b"snap-thumb-1")
        self.assertEqual(captured["public_urls"], {
            f"store/{member_sha[:2]}/{member_sha}.webp":
                "zh-Hans/MemberCard/1/member_thumbnail/square.webp",
            f"store/{snap_sha[:2]}/{snap_sha}.webp":
                "en/en/SupportCard/1/snap_thumbnail/snap_thumbnail.webp",
        })
        self.assertEqual(set(captured["paths"]), set(captured["public_urls"]))

    def test_reference_input_matches_encoder_shapes_and_steps(self):
        spec = synthetic_spec(synthetic_pin_data()[1])
        image = Image.new("RGB", (400, 600), (10, 20, 30))
        member, member_steps = recognition.reference_input(spec, "member", image)
        self.assertEqual(member.shape, (3, 160, 128))
        self.assertEqual(member.dtype, np.float32)
        self.assertTrue(np.isfinite(member).all())
        self.assertEqual(len(member_steps), 2)
        self.assertEqual(len(member_steps[0]["box"]), 4)
        self.assertNotIn("box", member_steps[1])
        self.assertEqual(member_steps[1]["size"], [128, 160])
        snap, snap_steps = recognition.reference_input(spec, "snap", image)
        self.assertEqual(snap.shape, (3, 128, 224))
        self.assertEqual(len(snap_steps), 1)
        self.assertEqual(snap_steps[0]["size"], [224, 128])

    def test_decode_artwork_sets_dimensions_and_rejects_bad_bytes(self):
        output = io.BytesIO()
        Image.new("RGB", (12, 20), (1, 2, 3)).save(output, format="WEBP")
        art = {"assetPath": "test/card", "width": None, "height": None}
        image = recognition.decode_artwork(output.getvalue(), art)
        self.assertEqual(image.size, (12, 20))
        self.assertEqual((art["width"], art["height"]), (12, 20))
        with self.assertRaisesRegex(recognition.RecognitionError, "invalid artwork image"):
            recognition.decode_artwork(b"not-an-image", {"assetPath": "test/bad", "width": None, "height": None})

    # ------------------------------------------------------------ end-to-end verify closure
    def test_prepare_builds_bundle_that_passes_companions_verify(self):
        pinned, pins, runtime = synthetic_pin_data()
        master = make_master(self.base / "master", {
            "hk-tw-mo": default_region(
                member=[member_card(1, 1, 1), member_card(2, 2, 2)],
                snap=[snap_card(1, 1, [1])]),
            "en": default_region(),
            "kr": default_region(),
            "jp": default_region(),
        })
        store = make_store(self.base / "store", default_store_entries())
        spec_path = write_spec(self.base, pins)
        output = self.base / "out"
        with synthetic_pins(pins, runtime), \
                patch.object(recognition, "decode_artwork", fake_decode), \
                patch.object(recognition, "build_encoder_gallery", fake_gallery):
            metadata = recognition.prepare(output, master_root=master, store_root=store,
                                           spec_path=spec_path, pinned=pinned, regions=REGION_ORDER)
            hashes, verified_metadata = companions.verify(output)
        self.assertEqual(metadata["counts"], {"member": 2, "snap": 1})
        self.assertEqual(verified_metadata["counts"],
                         {"recognition": 1, "recognition_member": 2, "recognition_snap": 1})
        self.assertEqual(verified_metadata["roots"], ["recognition/current.json"])
        self.assertEqual(len(hashes), 16)  # 14 closure assets + bundle manifest + pointer
        pointer = json.loads((output / "recognition/current.json").read_bytes())
        bundle = json.loads((output / f"assets/{pointer['bundle']['sha256']}.json").read_bytes())
        self.assertEqual(bundle["format"], recognition.BUNDLE_FORMAT)
        self.assertEqual(bundle["counts"], {"member": 2, "snap": 1})
        self.assertEqual(bundle["previous"], None)
        self.assertEqual(set(bundle["files"]), set(pins) | {
            "gallery/manifest.json", "models/manifest.json",
            "gallery/member.f32.bin", "gallery/snap.f32.bin"})
        gallery = json.loads((output / bundle["files"]["gallery/manifest.json"]["path"]).read_bytes())
        self.assertEqual(gallery["galleryId"],
                         digest(recognition.canonical({k: v for k, v in gallery.items() if k != "galleryId"})))
        self.assertEqual([card["id"] for card in gallery["cards"]], ["1", "2", "1"])

    def test_prepare_rejects_nonempty_output_and_tampered_store(self):
        pinned, pins, runtime = synthetic_pin_data()
        master = make_master(self.base / "master", {region: default_region() for region in REGION_ORDER})
        store = make_store(self.base / "store", default_store_entries())
        spec_path = write_spec(self.base, pins)
        output = self.base / "out"
        output.mkdir()
        (output / "keep").write_bytes(b"x")
        with synthetic_pins(pins, runtime), \
                self.assertRaisesRegex(recognition.RecognitionError, "empty directory"):
            recognition.prepare(output, master_root=master, store_root=store,
                                spec_path=spec_path, pinned=pinned, regions=REGION_ORDER)

    def test_parse_regions(self):
        self.assertEqual(recognition.parse_regions("hk-tw-mo, en"), ("hk-tw-mo", "en"))
        for bad in ("", "hk-tw-mo,hk-tw-mo", "unknown"):
            with self.subTest(bad=bad), self.assertRaises(recognition.RecognitionError):
                recognition.parse_regions(bad)


if __name__ == "__main__":
    unittest.main()
