"""Unit tests for `updater/mnpk.py` extraction, `updater/chart_pack.py`, and chart-site integration."""
import gzip
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_music_site import LANGUAGE, snapshot
from tests.test_player_reuse import (
    FakePlayerSource,
    make_apk_data,
    make_master,
    make_player_source,
    make_player_template,
    set_catalog,
)
from tests.test_site import SiteTests
from updater import chart_pack, mnpk, player_site, production_player, release, site, story_pack
from updater.mnpk import PackError
from updater.pipeline import SOURCES
from updater.publication import IntegrityError, Publication, digest, read_version
from updater.scores import ScorePublication
from updater.storage import LocalStore
from updater.story_pool import ASSET_PATH_RE, StoryPoolError


def write_bytes(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def put_asset(root: Path, raw: bytes, ext: str):
    """Store a CAS asset (gzipped when smaller) and return its player descriptor."""
    sha = digest(raw)
    gz = gzip.compress(raw, mtime=0)
    if ext != "gz" and len(gz) < len(raw) and ext in ("json", "txt"):
        name = f"assets/{sha}.{ext}.gz"
        write_bytes(root, name, gz)
        return {"asset": name, "size": len(raw), "stored": len(gz)}
    name = f"assets/{sha}.{ext}"
    write_bytes(root, name, raw)
    return {"asset": name, "size": len(raw)}


def json_bytes(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")


def build_rich_player_site(root: Path) -> dict:
    """Build a `player_site.verify`-compatible multi-band chart + Live2D fixture."""
    (root / "assets").mkdir(parents=True, exist_ok=True)

    global_scene_part = put_asset(root, json.dumps({"shader": "x" * 50000}).encode(), "json")
    global_se = put_asset(root, b"OggS" + b"\x07" * 90000, "flac")
    # Shared `.m4a` across all difficulties of ONE song must also stay loose (BGM never in diff packs).

    band_bg = {}
    for band in (1, 2):
        band_bg[band] = put_asset(root, f"BAND{band}-BG".encode() * 4000, "png")
    band_scene_part = {
        1: put_asset(root, b'"band1-shared-scene-part-' + b"1" * 3000 + b'"', "json"),
        2: put_asset(root, b'"band2-shared-scene-part-' + b"2" * 3000 + b'"', "json"),
    }

    # 4 songs across 2 stage bands, 2 difficulties each = 8 charts.
    song_bands = [(1001, 1), (1002, 1), (2001, 2), (2002, 2)]
    chart_rows = []
    song_assets = {}
    for music_id, band in song_bands:
        bgm_logical = f"audio/bgm/{music_id}.m4a"
        bgm_asset = put_asset(root, (f"BGM-{music_id}-".encode() * 5000), "m4a")
        jacket_logical = f"livescene/textures/jacket_{music_id}.png"
        jacket_asset = put_asset(root, (f"JACKET-{music_id}-".encode() * 1500), "png")
        song_part = put_asset(root, json.dumps({"song": music_id, "pad": "s" * 12000}).encode(), "json")
        song_assets[music_id] = (bgm_asset["asset"], jacket_asset["asset"])

        live_audio_obj = {
            "musicId": music_id,
            "music": {"soundId": music_id},
            "sounds": {
                str(music_id): {"layers": [{"file": bgm_logical}]},
                "999": {"layers": [{"file": "audio/se/shared.flac"}]},
            },
        }
        live_audio_entry = put_asset(root, json_bytes(live_audio_obj), "json")
        bgm_desc = dict(bgm_asset)
        bgm_desc["asset"] = bgm_asset["asset"]

        for diff in ("easy", "expert"):
            chart_id = f"{music_id}_{diff}"
            live_obj = {
                "musicId": music_id,
                "difficulty": diff,
                "notes": "notes.json",
                "scene": "livescene/scene.json",
                "noteAssets": "sprites.json",
                "liveAudio": "audio/live-audio.json",
                "audio": {"file": bgm_logical},
            }
            files = {
                "live.json": put_asset(root, json_bytes(live_obj), "json"),
                "audio/live-audio.json": live_audio_entry,
                bgm_logical: bgm_desc,
                jacket_logical: jacket_asset,
                "notes.json": put_asset(root, json_bytes({"notes": [music_id, diff], "fill": "n" * 2000}), "json"),
                "sprites.json": global_scene_part,
                "livescene/scene.json": global_scene_part,  # replaced by parts descriptor below
                "audio/se/shared.flac": global_se,
                f"livescene/bands/bg_{band}.png": band_bg[band],
            }
            scene_parts = [
                ["global", global_scene_part["asset"], global_scene_part["size"]],
                ["band", band_scene_part[band]["asset"], band_scene_part[band]["size"]],
                ["song", song_part["asset"], song_part["size"]],
            ]
            for row in scene_parts:
                desc = next(d for d in (global_scene_part, band_scene_part[band], song_part) if d["asset"] == row[1])
                if "stored" in desc:
                    row.append(desc["stored"])
            files["livescene/scene.json"] = {
                "size": 2 + sum(
                    (1 if i else 0) + len(r[0].encode("utf-8")) + 3 + r[2]
                    for i, r in enumerate(scene_parts)
                ),
                "parts": scene_parts,
            }

            # Non-video check: reference a small `.webm` and a 0-byte asset (both must stay loose).
            video_desc = put_asset(root, b"\x1aE\xdf\xa3video-payload-" + str(music_id).encode(), "webm")
            empty_sha = digest(b"")
            empty_name = f"assets/{empty_sha}.json"
            write_bytes(root, empty_name, b"")
            empty_desc = {"asset": empty_name, "size": 0}
            files["video/intro.webm"] = video_desc
            files["empty.json"] = empty_desc

            manifest = {"format": 2, "musicId": music_id, "difficulty": diff, "files": files}
            write_bytes(root, f"charts/{chart_id}.json", json_bytes(manifest))
            row = {
                "id": chart_id,
                "manifest": f"charts/{chart_id}.json",
                "musicId": music_id,
                "difficulty": diff,
                "stageBand": band,
                "bytes": sum(entry["size"] for entry in files.values()),
            }
            chart_rows.append(row)

    write_bytes(root, "charts.json", json_bytes({"format": 2, "charts": chart_rows}))

    # 3 Live2D models sharing a shader JSON, a .glsl asset and a PNG texture.
    shared_shader = put_asset(root, json_bytes({"shader": "shared", "code": "void main(){}" * 300}), "json")
    shared_glsl_raw = b"precision highp float;\n" * 200
    shared_glsl = put_asset(root, shared_glsl_raw, "glsl")
    shared_tex = put_asset(root, b"\x89PNG\r\n\x1a\n" + b"S" * 30000, "png")
    model_rows = []
    model_tex_assets = {}
    for mid in ("m1", "m2", "m3"):
        key = f"Character/Live2D/g/{mid}/model/{mid}"
        model_json = {
            "format": 2, "motionSync": True, "name": mid, "key": key,
            "moc3": "m.moc3", "prefab": "m.prefab.json", "shaders": "shaders.json",
            "textures": ["body.png", "shared.png"],
        }
        body_tex = put_asset(root, b"\x89PNG\r\n\x1a\n" + (mid.encode() * 5000), "png")
        model_tex_assets[mid] = body_tex["asset"]
        files = {
            "model.json": put_asset(root, json_bytes(model_json), "json"),
            "m.moc3": put_asset(root, b"MOC3" + mid.encode() * 3000, "moc3"),
            "m.prefab.json": put_asset(root, json_bytes({"prefab": mid, "v": "x" * 2000}), "json"),
            "shaders.json": shared_shader,
            "shaders/custom.glsl": shared_glsl,
            "body.png": body_tex,
            "shared.png": shared_tex,
        }
        manifest = {"format": 2, "id": mid, "key": key, "files": files}
        write_bytes(root, f"models/{mid}.json", json_bytes(manifest))
        model_rows.append({
            "id": mid, "manifest": f"models/{mid}.json", "key": key,
            "files": len(files), "bytes": sum(e["size"] for e in files.values()),
        })
    write_bytes(root, "models.json", json_bytes({"format": 2, "models": model_rows}))

    return {
        "song_assets": song_assets,
        "model_tex_assets": model_tex_assets,
        "shared_tex": shared_tex["asset"],
        "shared_shader": shared_shader["asset"],
        "shared_glsl": shared_glsl["asset"],
        "video": video_desc["asset"],
        "empty": empty_name,
    }


def all_index_items(index):
    out = list(index["items"]) + list(index["modelShared"])
    for values in index["charts"].values():
        out.extend(values)
    for values in index["models"].values():
        out.extend(values)
    return out


class MnpkExtractionTests(unittest.TestCase):
    def test_story_pack_reexports_mnpk_symbols_and_error_hierarchy(self):
        names = (
            "PACK_MAGIC", "PACK_FORMAT", "MIN_HEADER_PADDED_LEN", "MAX_ENTRIES",
            "FIXED_HEADER_SIZE", "IO_CHUNK_SIZE", "DEFAULT_SOFT_PACK_BYTES",
            "DEFAULT_HARD_PACK_BYTES", "PACK_PATH_RE", "_PACK_KIND_RE", "PackSource",
            "PackError", "PackResult", "PackHeader", "align4", "is_video_asset",
            "validate_pack_key", "_source_size", "_build_pack_plan", "_HashingSink",
            "write_pack_file", "write_pack_bytes", "parse_pack_header", "read_pack_entry",
            "_sha256_file", "verify_pack_file", "split_pack_entries",
        )
        for name in names:
            self.assertIs(getattr(story_pack, name), getattr(mnpk, name), name)
        self.assertTrue(issubclass(story_pack.PackError, StoryPoolError))
        self.assertTrue(issubclass(story_pack.PackError, story_pack.StoryPoolError))
        with self.assertRaises(StoryPoolError):
            mnpk.validate_pack_key("assets/not-hex.json")

    def test_write_and_parse_roundtrip(self):
        items = {"assets/" + "a" * 64 + ".json": b'{"hello":1}', "assets/" + "b" * 64 + ".json.gz": gzip.compress(b"x" * 500)}
        blob = mnpk.write_pack_bytes(items, "chart-diff")
        header = mnpk.parse_pack_header(blob)
        self.assertEqual(header.kind, "chart-diff")
        self.assertEqual(set(header.entries), set(items))
        for key, raw in items.items():
            self.assertEqual(mnpk.read_pack_entry(blob, key, header), raw)


class ChartPackBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_partition_loose_preservation_and_exact_wire_bytes(self):
        root = self.base / "site"
        info = build_rich_player_site(root)
        player_site.verify(root)  # fixture itself is valid before packing

        def loose_snapshot():
            snap = {}
            for p in root.rglob("*"):
                rel = p.relative_to(root)
                if not p.is_file() or rel.parts[0] == "packs" or rel.as_posix() == "packs.json":
                    continue
                snap[rel.as_posix()] = p.read_bytes()
            return snap

        before_loose = loose_snapshot()
        doc = chart_pack.build_chart_packs(root)
        after_loose = loose_snapshot()
        self.assertEqual(before_loose, after_loose, "loose manifests and assets must never change")

        self.assertEqual(doc["format"], "moenotes.chart-pack-index/1")
        self.assertEqual(doc["version"], 1)
        for kind in ("chart-shared", "chart-band"):
            self.assertTrue(all(i["kind"] in ("chart-shared", "chart-band") for i in doc["items"]))
        self.assertTrue(any(i["kind"] == "chart-shared" for i in doc["items"]))
        bands_seen = {i["band"] for i in doc["items"] if i["kind"] == "chart-band"}
        self.assertEqual(bands_seen, {1, 2})
        self.assertTrue(all(isinstance(i.get("band"), int) for i in doc["items"] if i["kind"] == "chart-band"))

        # All 8 charts get chart-diff packs; BGM, jacket, video and 0-byte assets are never packed anywhere.
        self.assertEqual(len(doc["charts"]), 8)
        for _cid, diff_items in doc["charts"].items():
            self.assertTrue(all(i["kind"] == "chart-diff" for i in diff_items))

        forbidden_loose = {info["video"], info["empty"]}
        for _cid, (bgm, jacket) in info["song_assets"].items():
            forbidden_loose.add(bgm)
            forbidden_loose.add(jacket)
        all_provided = set()
        for item in all_index_items(doc):
            for key in item["provides"]:
                self.assertIsNotNone(ASSET_PATH_RE.fullmatch(key))
                self.assertNotIn(key, forbidden_loose)
                self.assertFalse(key.startswith("models/"))
                all_provided.add(key)
        self.assertTrue(forbidden_loose.isdisjoint(all_provided))

        # Cross-band global scene fragment lands in `chart-shared`.
        chart1_manifest = json.loads((root / "charts/1001_easy.json").read_bytes())
        global_part_asset = chart1_manifest["files"]["livescene/scene.json"]["parts"][0][1]
        global_item_kinds = [i["kind"] for i in doc["items"] if global_part_asset in i["provides"]]
        self.assertEqual(global_item_kinds, ["chart-shared"])

        # Band-1-only asset never appears in band-2 pack.
        band1_provides = set().union(*[
            set(i["provides"]) for i in doc["items"] if i["kind"] == "chart-band" and i["band"] == 1
        ])
        band2_provides = set().union(*[
            set(i["provides"]) for i in doc["items"] if i["kind"] == "chart-band" and i["band"] == 2
        ])
        self.assertTrue(band1_provides)
        self.assertTrue(band2_provides)
        self.assertFalse(band1_provides & band2_provides)

        # Per-chart provides (top + its chart-diff) are pairwise disjoint and cover shared+diff assets.
        top_provides_list = [k for i in doc["items"] for k in i["provides"]]
        self.assertEqual(len(top_provides_list), len(set(top_provides_list)))
        for cid, items in doc["charts"].items():
            combined = [k for i in items for k in i["provides"]]
            self.assertEqual(len(combined), len(set(combined)))
            self.assertFalse(set(combined) & set(top_provides_list), cid)

        # Model packs exclude `models/<id>.json`, exclude non-texture shared assets from model packs,
        # and keep shared PNG textures inside per-model packs.
        self.assertTrue(doc["modelShared"])
        self.assertTrue(all(i["kind"] == "model-shared" for i in doc["modelShared"]))
        ms_provides = set().union(*(set(i["provides"]) for i in doc["modelShared"]))
        self.assertEqual(ms_provides, {info["shared_shader"], info["shared_glsl"]})
        for mid in ("m1", "m2", "m3"):
            items = doc["models"][mid]
            self.assertTrue(items)
            provides = set().union(*(set(i["provides"]) for i in items))
            self.assertNotIn(f"models/{mid}.json", provides)
            self.assertFalse(provides & ms_provides)
            self.assertIn(info["shared_tex"], provides, "shared PNG textures stay in per-model packs")
            self.assertIn(info["model_tex_assets"][mid], provides)

        # Exact slice bytes == on-disk loose wire bytes for every entry of every pack.
        checked_entries = 0
        for item in all_index_items(doc):
            pack_path = root / item["path"]
            raw_pack = pack_path.read_bytes()
            self.assertEqual(len(raw_pack), item["size"])
            self.assertEqual(digest(raw_pack), item["sha256"])
            header = mnpk.parse_pack_header(pack_path)
            self.assertEqual(header.kind, item["kind"])
            self.assertEqual(set(header.entries), set(item["provides"]))
            for key, (offset, length) in header.entries.items():
                slice_bytes = mnpk.read_pack_entry(pack_path, key, header)
                self.assertEqual(slice_bytes, (root / key).read_bytes())
                self.assertEqual(len(slice_bytes), length)
                checked_entries += 1
        self.assertGreater(checked_entries, 50)

        # Mode 0644 on POSIX, no temporary `.tmp-*` leftovers.
        for p in (root / "packs").iterdir():
            self.assertFalse(p.name.startswith(".tmp-"))
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((root / "packs.json").stat().st_mode), 0o644)

    def test_golden_determinism_and_orphan_cleanup(self):
        r1, r2 = self.base / "a", self.base / "b"
        build_rich_player_site(r1)
        build_rich_player_site(r2)
        d1 = chart_pack.build_chart_packs(r1)
        chart_pack.build_chart_packs(r2)
        self.assertEqual((r1 / "packs.json").read_bytes(), (r2 / "packs.json").read_bytes())
        self.assertEqual(sorted(p.name for p in (r1 / "packs").iterdir()),
                         sorted(p.name for p in (r2 / "packs").iterdir()))

        # Inject an orphan `.pack` and rebuild: orphan is removed, output unchanged.
        (r1 / "packs" / ("0" * 64 + ".pack")).write_bytes(b"orphan")
        d1_again = chart_pack.build_chart_packs(r1)
        self.assertEqual(d1, d1_again)
        self.assertEqual((r1 / "packs.json").read_bytes(), (r2 / "packs.json").read_bytes())
        self.assertFalse((r1 / "packs" / ("0" * 64 + ".pack")).exists())

    def test_graceful_empty_and_single_band_stageband_fallback(self):
        empty = self.base / "empty"
        empty.mkdir()
        doc = chart_pack.build_chart_packs(empty)
        self.assertEqual(doc["items"], [])
        self.assertFalse((empty / "packs.json").exists())

        # Minimal `charts.json` without `stageBand` (falls back to 0) and a single model.
        root = self.base / "minimal"
        build_rich_player_site(root)
        cdoc = json.loads((root / "charts.json").read_bytes())
        cdoc["charts"] = cdoc["charts"][:2]
        for row in cdoc["charts"]:
            row.pop("stageBand")
            row["id"] = row["id"]
        (root / "charts.json").write_bytes(json_bytes({"format": 2, "charts": cdoc["charts"]}))
        (root / "models.json").unlink()
        shutil.rmtree(root / "models")
        # Remove unreferenced charts' files not needed; `player_site` not required here, builder reads referenced rows only.
        doc = chart_pack.build_chart_packs(root)
        self.assertIn("1001_easy", doc["charts"])
        self.assertTrue(doc["modelShared"] == [])
        chart_pack.verify_chart_packs(
            lambda name: (root / name).read_bytes(),
            lambda name: (root / name).exists(),
            directory=root,
        )


class ChartPackPlayerSiteIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "site"
        self.info = build_rich_player_site(self.root)
        self.files_before, self.counts_before = player_site.verify(self.root)
        chart_pack.build_chart_packs(self.root)

    def copy_site(self, label: str) -> Path:
        target = self.base / label
        shutil.copytree(self.root, target)
        return target

    def test_verify_stage_restore_and_counts_unchanged(self):
        files, counts = player_site.verify(self.root)
        self.assertEqual(counts, self.counts_before)
        self.assertIn("packs.json", files)
        pack_names = [n for n in files if n.startswith("packs/") and n.endswith(".pack")]
        self.assertGreater(len(pack_names), 5)
        for name in pack_names + ["packs.json"]:
            self.assertEqual(files[name], digest((self.root / name).read_bytes()))

        store = LocalStore(self.base / "store")
        revision = player_site.stage(store, self.root)
        self.assertEqual(player_site.restore(store, revision), (files, counts))
        self.assertEqual(player_site.restore(store, revision, verify_blobs=False), (files, counts))

        # Direct verify_chart_packs returns matching hash map.
        ph, summary = chart_pack.verify_chart_packs(
            lambda name: (self.root / name).read_bytes(),
            lambda name: (self.root / name).exists(),
            directory=self.root,
        )
        self.assertEqual({k: files[k] for k in ph}, ph)
        self.assertEqual(summary["packCount"], len(pack_names))

    def test_missing_packs_json_is_backward_compatible(self):
        legacy = self.copy_site("legacy")
        shutil.rmtree(legacy / "packs")
        (legacy / "packs.json").unlink()
        files, counts = player_site.verify(legacy)
        self.assertEqual(counts, self.counts_before)
        self.assertFalse(any(name.startswith("packs/") or name == "packs.json" for name in files))

    def test_tamper_detection(self):
        store = LocalStore(self.base / "store")
        revision = player_site.stage(store, self.root)

        # 1. Corrupt a pack byte on disk (content address mismatch).
        case1 = self.copy_site("corrupt_byte")
        target_pack = next(p for p in (case1 / "packs").iterdir() if p.suffix == ".pack")
        data = bytearray(target_pack.read_bytes())
        data[-1] ^= 0x01
        target_pack.write_bytes(bytes(data))
        with self.assertRaises(IntegrityError):
            player_site.verify(case1)

        # 2. Orphan `.pack` on disk.
        case2 = self.copy_site("orphan")
        write_bytes(case2, "packs/" + ("f" * 64) + ".pack", b"orphan-pack")
        with self.assertRaises(IntegrityError):
            player_site.verify(case2)

        # 3. Bad `provides` (drop one asset so header entries != provides).
        case3 = self.copy_site("bad_provides")
        doc = json.loads((case3 / "packs.json").read_bytes())
        doc["items"][0]["provides"] = doc["items"][0]["provides"][:-1]
        (case3 / "packs.json").write_bytes(json_bytes(doc))
        with self.assertRaises(IntegrityError):
            player_site.verify(case3)

        # 4. Wrong `size` in packs.json.
        case4 = self.copy_site("bad_size")
        doc = json.loads((case4 / "packs.json").read_bytes())
        doc["items"][0]["size"] += 4
        (case4 / "packs.json").write_bytes(json_bytes(doc))
        with self.assertRaises(IntegrityError):
            player_site.verify(case4)

        # 5. Video key in `provides`.
        case5 = self.copy_site("video_provide")
        doc = json.loads((case5 / "packs.json").read_bytes())
        doc["items"][0]["provides"] = [self.info["video"]]
        (case5 / "packs.json").write_bytes(json_bytes(doc))
        with self.assertRaises(IntegrityError):
            player_site.verify(case5)

        # 6. Overlap of `provides` between global items and a chart-diff item.
        case6 = self.copy_site("overlap")
        doc = json.loads((case6 / "packs.json").read_bytes())
        doc["charts"]["1001_easy"][0]["provides"] = [doc["items"][0]["provides"][0]]
        (case6 / "packs.json").write_bytes(json_bytes(doc))
        with self.assertRaises(IntegrityError):
            player_site.verify(case6)

        # 7. Store blob tampering detected during `restore` (hashes != files or blob digest check).
        store2 = LocalStore(self.base / "store2")
        revision2 = player_site.stage(store2, self.root)
        stored_index = read_version(store2, revision2, "player", player_site.FORMAT)
        first_pack = sorted(n for n in stored_index["files"] if n.startswith("packs/") and n.endswith(".pack"))[0]
        (self.base / "store2" / Path(player_site.blob_key(stored_index["files"][first_pack]))).write_bytes(b"tampered")
        with self.assertRaises(IntegrityError):
            player_site.restore(store2, revision2)

    def test_symlink_pack_rejected_when_supported(self):
        case = self.copy_site("symlink_case")
        some_pack = next(p for p in (case / "packs").iterdir() if p.suffix == ".pack")
        outside = self.base / "outside.pack"
        outside.write_bytes(some_pack.read_bytes())
        link = case / "packs" / "linked.pack"
        try:
            os.symlink(outside, link)
        except OSError as error:
            self.skipTest(f"symlink creation not permitted on this host: {error}")
        with self.assertRaises((IntegrityError, ValueError)):
            player_site.verify(case)


class ProductionPlayerAndSitePublishTests(unittest.TestCase):
    COMMIT = "a" * 40
    ASSEMBLY = "b" * 64

    def test_fingerprint_includes_pack_recipe_and_publish_exports_packs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            store = LocalStore(base / "store")
            set_catalog(store)
            scores, jackets = snapshot(store)
            for publication_class, service in ((ScorePublication, scores), (Publication, jackets)):
                publication = publication_class(store)
                publication.activate(publication.stage({LANGUAGE: service}))
            template = make_player_template(base)
            apk_data = make_apk_data(base)
            master = make_master(base)
            player_source = make_player_source(base)
            source = FakePlayerSource(template)
            catalog = [(region, locale, "r1", f"snap-{lang}") for lang, (region, locale) in SOURCES.items()]

            fp1 = production_player.base_player_inputs_fingerprint(catalog, master, apk_data, player_commit=self.COMMIT)
            full1 = production_player.player_inputs_fingerprint(catalog, master, apk_data, skip_stories=True, assembly_sha256=self.ASSEMBLY)
            with patch.object(production_player.chart_pack, "CHART_PACK_RECIPE_VERSION", 999):
                self.assertNotEqual(
                    fp1,
                    production_player.base_player_inputs_fingerprint(catalog, master, apk_data, player_commit=self.COMMIT),
                )
                self.assertNotEqual(
                    full1,
                    production_player.player_inputs_fingerprint(catalog, master, apk_data, skip_stories=True, assembly_sha256=self.ASSEMBLY),
                )

            def run_build():
                with patch("subprocess.run", return_value=SimpleNamespace(stdout=self.COMMIT)):
                    return production_player.build(
                        source, store, apk_data, player_source, self.COMMIT, skip_stories=True,
                        assembly_sha256=self.ASSEMBLY, master_root=master, catalog_snapshots=catalog,
                    )

            first = run_build()
            self.assertFalse(first["player_reused"])
            restored_files, _ = player_site.restore(store, first["revision"])
            pack_keys = sorted(n for n in restored_files if n.startswith("packs/") and n.endswith(".pack"))
            self.assertIn("packs.json", restored_files)
            self.assertGreater(len(pack_keys), 0)

            release.publish(store, player_revision=first["revision"],
                            companions_revision=first["companions_revision"], verify_blobs=False)
            second = run_build()
            self.assertTrue(second["player_reused"])
            self.assertEqual(second["revision"], first["revision"])

            # Publish pinned release -> materialized versioned chart-site contains packs.json and packs/*.pack.
            release.publish(store, player_revision=first["revision"],
                            companions_revision=first["companions_revision"], verify_blobs=True)
            store_path = base / "store"
            out_dir = base / "publish-out"
            marker = site.publish(store_path, out_dir, link_manifest=False)
            version_chart_site = out_dir / marker["siteRoot"] / "chart-site"
            self.assertTrue((version_chart_site / "packs.json").is_file())
            for rel in pack_keys + ["packs.json"]:
                self.assertEqual(
                    (version_chart_site / rel).read_bytes(),
                    player_site.load(store, restored_files[rel]),
                )
            index_doc = json.loads((out_dir / marker["siteRoot"] / "index.json").read_bytes())
            for rel in pack_keys + ["packs.json"]:
                self.assertEqual(index_doc["files"][f"chart-site/{rel}"], restored_files[rel])

            # link_manifest=True exports `links` entries for every pack blob.
            out_links = base / "publish-links"
            site.publish(store_path, out_links, link_manifest=True)
            links = json.loads((out_links / site.LINKS_FILE).read_bytes())["links"]
            for rel in pack_keys + ["packs.json"]:
                self.assertTrue(any(k.endswith(f"/chart-site/{rel}") for k in links), rel)
            matched = {k: v for k, v in links.items() if "/chart-site/packs/" in k or k.endswith("/chart-site/packs.json")}
            self.assertEqual(len(matched), len(pack_keys) + 1)
            for key, blob_key in matched.items():
                self.assertTrue(blob_key.startswith("store/player/"))
                self.assertTrue(store_path.joinpath(*blob_key.split("/")).is_file())


if __name__ == "__main__":
    unittest.main()
