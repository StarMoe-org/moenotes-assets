"""Synthetic contract/security tests: no network or real game data is used."""
import copy
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from deploy.prepare_sites import locked_source, main, prepare
from updater import companions
from updater.companions import CompanionError
from updater.publication import ROOT, digest, encode, version_key
from updater.storage import Conflict, LocalStore


def write(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def ui_tree(root, region="tw", mutate=None):
    """An explicitly synthetic source consumer shape, never a production artifact."""
    camera = {"document": {"nodes": [
        {"path": "camera", "components": [{"class": "Camera"}]},
        {"path": "canvas", "components": [{"class": "Canvas"},
         {"class": "CanvasScaler", "m_ReferenceResolution": {"x": 1920, "y": 1080}}]},
    ]}, "resources": {"textures": {}}}
    resources = {
        "index.json": encode({}), "bindings.json": encode({"catalogs": {}}),
        "geometries.json": encode({"schema": "nnnotes.observed-sprite-geometries/1", "region": region,
                                   "client": {"versionName": "test", "versionCode": 1}, "sprites": {}}),
        "pack.json": encode(camera),
    }
    files = {name: dict(sha256=digest(data), size=len(data), mime="application/json")
             for name, data in resources.items()}

    def ref(name):
        return dict(file=name, **files[name])

    doc = dict(schema="moenotes.game-ui-library/1", region=region,
               client={"versionName": "test", "versionCode": 1},
               index=ref("index.json"), bindingSources=ref("bindings.json"), spriteGeometries=ref("geometries.json"),
               entries={name: {"id": name, "file": "pack.json"} for name in
                        ("formationSlot", "memberSquare", "supportSquare", "formationGroup")}, files=files,
               layout={"schema": "moenotes.game-ui-formation-layout/1", "sourcePack": ref("pack.json"),
                       "rootPath": "root", "rootRect": {"x": 0, "y": 0, "width": 100, "height": 100},
                       "leaderSlot": 2,
                       "slots": [{"slotIndex": i, "slotPath": f"root/{i}", "memberPath": f"root/{i}/m",
                                  "supportPath": f"root/{i}/s", "targetMemberRect": {"x": 0, "y": 0, "width": 10, "height": 10},
                                  "targetSupportRect": {"x": 0, "y": 0, "width": 10, "height": 10}} for i in range(5)],
                       "sourceCamera": dict(ref("pack.json"), cameraPath="camera", canvasPath="canvas", referenceViewport=[1920, 1080])})
    if mutate:
        mutate(doc, resources)
    data = encode(doc)
    base = f"game-ui/{region}/{digest(data)}"
    for name, value in resources.items():
        write(root, f"{base}/{name}", value)
    write(root, f"{base}/manifest.json", data)
    return f"{base}/manifest.json", doc


@contextmanager
def synthetic_pins(pins):
    runtime = {"glue": pins["runtime/ort.wasm.min.js"], "module": pins["runtime/ort-wasm-simd-threaded.mjs"],
               "wasm": pins["runtime/ort-wasm-simd-threaded.wasm"]}
    with patch.dict(companions.RECOGNITION_PINS, pins, clear=True), patch.dict(companions.MIT_RUNTIME, runtime, clear=True):
        yield


def recognition_tree(root, mutate=None, mutate_models=None):
    """A strict-schema synthetic bundle with test-only hash pin overrides."""
    files, runtime_pins = {}, {}

    def add(name, data, ext, mime):
        sha = digest(data)
        path = f"assets/{sha}.{ext}"
        write(root, path, data)
        files[name] = dict(path=path, sha256=sha, bytes=len(data), contentType=mime)
        return dict(file=f"{sha}.{ext}", sha256=sha, bytes=len(data))

    runtime = {}
    for role, logical, ext in (("glue", "runtime/ort.wasm.min.js", "js"),
                               ("module", "runtime/ort-wasm-simd-threaded.mjs", "mjs"),
                               ("wasm", "runtime/ort-wasm-simd-threaded.wasm", "wasm")):
        data = f"SYNTHETIC TEST ONLY: {role}".encode()
        runtime[role] = add(logical, data, ext, "application/wasm" if ext == "wasm" else "text/javascript; charset=utf-8")
        runtime_pins[logical] = digest(data), len(data), ext

    def add_model(logical):
        data = ("SYNTHETIC TEST MODEL: " + logical).encode()
        runtime_pins[logical] = digest(data), len(data), "onnx"
        return add(logical, data, "onnx", "application/octet-stream")

    locator = add_model("models/locator.onnx")
    encoders = {kind: add_model(f"models/{kind}-encoder.onnx") for kind in ("member", "snap")}
    fields = {kind: add_model(f"models/{kind}-fields.onnx") for kind in ("member", "snap")}
    ranks = {kind: add_model(f"models/{kind}-rank.onnx") for kind in ("member", "snap")}
    models = dict(format="moenotes.recognition-models/1", source="synthetic-test", runtime=runtime,
                  tiles={"member": [224, 294], "snap": [326, 184]},
                  locator={"model": locator, "longEdge": 640, "multiple": 32, "pad": 128,
                           "classes": ["member", "snap"], "stride": 8, "threshold": 0.4,
                           "minVisible": 0.5, "overlap": 0.5, "maxPeaks": 300, "maxDetections": 200},
                  encoders={kind: {"model": encoders[kind], "input": [160, 128], "inset": 6,
                                   "similarity": 0.88, "margin": 0.15} for kind in ("member", "snap")},
                  fields={kind: {"model": fields[kind], "input": [56, 144], "classes": 106, "left": -6,
                                 "bottom": 56, "width": 144, "height": 56, "edge": 2,
                                 "confidence": 0.9994, "margin": 0.5} for kind in ("member", "snap")},
                  ranks={kind: {"model": ranks[kind], "input": [48, 48], "classes": 6, "center": [194.5, 267.2],
                                "size": 96, "icon": [64, 59.6078431372549], "edge": 2,
                                "confidence": 0.9998, "margin": 0.5} for kind in ("member", "snap")})
    if mutate_models:
        mutate_models(models, {"locator": locator, "encoders": encoders, "fields": fields, "ranks": ranks})
    gallery = dict(format="moenotes.embedding-gallery/1", source="synthetic-test", builder="encoder-embed/1",
                   catalog=[{"region": "tw", "masterVersion": "test", "tables": {"MasterCharacter": digest(b"table")}}],
                   scope="synthetic test scope",
                   cards=[{"kind": "member", "id": "1", "identity": {"assetId": "1"}, "regions": ["tw"],
                           "levelLimit": 50, "art": {"assetPath": "test/card", "bytes": 1, "sha256": digest(b"art"),
                           "width": 1, "height": 1, "reference": [{"box": [0, 0, 1, 1], "size": [1, 1], "filter": "test"}]}},
                          {"kind": "snap", "id": "2", "identity": {"assetId": "2"}, "regions": ["tw"],
                           "levelLimit": 40, "art": {"assetPath": "test/card2", "bytes": 1, "sha256": digest(b"art2"),
                           "width": 1, "height": 1, "reference": [{"box": [0, 0, 1, 1], "size": [1, 1], "filter": "test"}]}}],
                   embeddings={})
    for kind, i in (("member", 0), ("snap", 1)):
        data = struct.pack("<f", 1.0)
        buffer = add(f"gallery/{kind}.f32.bin", data, "bin", "application/octet-stream")
        buffer["shape"] = [1, 1]
        gallery["embeddings"][kind] = dict(cards=[i], dimension=1, buffer=buffer,
                                            encoder=encoders[kind])
    gallery["galleryId"] = digest(encode(gallery))
    add("models/manifest.json", encode(models), "json", "application/json")
    add("gallery/manifest.json", encode(gallery), "json", "application/json")
    bundle = dict(format="moenotes.recognition-bundle/2", inputsSha256=digest(b"inputs"), previous=None,
                  entries={"models": "models/manifest.json", "gallery": "gallery/manifest.json"},
                  counts={"member": 1, "snap": 1}, files=files)
    if mutate:
        mutate(bundle)
    data = encode(bundle)
    write(root, f"assets/{digest(data)}.json", data)
    write(root, "recognition/current.json", encode(dict(format="moenotes.recognition-pointer/1",
                                                         bundle={"sha256": digest(data), "bytes": len(data)})))
    return runtime_pins, bundle


def site_asset(root, data, ext="json", compression=None, prefix=""):
    import gzip
    sha = digest(data)
    encoded = gzip.compress(data) if compression == "gz" else data
    suffix = f".{compression}" if compression else ""
    path = f"assets/{sha}.{ext}{suffix}"
    write(root, prefix + path, encoded)
    entry = dict(asset=path, size=len(data))
    if compression:
        entry["stored"] = len(encoded)
    return entry


def story_site_tree(root, prefix=""):
    model_key = "Character/Live2D/001_adv/m/model/m"
    model_data = encode(dict(format=2, name="m", key=model_key, moc3="m.moc3", prefab="m.prefab.json",
                             textures=["textures/body.png"], shaders="shaders/shaders.json"))
    model_files = {"model.json": site_asset(root, model_data, prefix=prefix)}
    for name, data, ext in (("m.moc3", b"synthetic moc3", "moc3"), ("m.prefab.json", b"{}", "json"),
                            ("textures/body.png", b"\x89PNG\r\nsynthetic", "png"),
                            ("shaders/shaders.json", b"[]", "json")):
        model_files[name] = site_asset(root, data, ext, prefix=prefix)
    model_manifest = dict(format=3, id="m", key=model_key, model={}, files=model_files)
    write(root, prefix + "models/m.json", encode(model_manifest))
    model_bytes = sum(record["size"] for record in model_files.values())
    write(root, prefix + "models.json", encode(dict(format=2, models=[dict(id="m", manifest="models/m.json", key=model_key,
                                                                             files=len(model_files), bytes=model_bytes)])))
    story_json = {
        "advId": 1, "episode": "episode.json", "scene": "scene.json", "ui": "ui/ui.json",
        "models": {}, "audio": {}, "frames": None, "effects": None, "postEffects": None,
        "stills": None, "talkWindows": None, "chat": None, "videos": None,
    }
    episode_json = {
        "advId": 1, "asset": "fixture", "commandCount": 0, "commands": [], "text": {},
        "sounds": {}, "cuesheets": {}, "videos": {}, "resources": [],
        "master": {"_id": 1, "_advEpisodeAsset": "fixture", "_titleTextId": "", "_playbackMode": 0},
        "title": None,
    }
    scene_json = {
        "cameraManager": {"nodes": [{"path": "CameraManager/MainCamera", "components": [{"type": "Camera"}]}]},
        "characterField": {}, "backgroundField": {}, "globalVolume": {},
        "settings": {"playerSettings": {}, "masterIdSettings": {}}, "stages": {},
        "resources": {}, "postTextures": {"Renderer": {"filmGrainTex": []}},
        "shaders": {"index": "shaders/index.json", "cameraRenderers": ["Renderer"]},
    }
    ui_json = {"nodes": [{"path": "UIAdvWidget/FrontCanvas"}, {"path": "UIAdvWidget/AdvLetterBoxCanvas"}],
               "sprites": {}, "textures": {}, "materials": {}, "materialKeywords": {}, "clips": {},
               "controllers": {}, "transitions": {}, "shaders": {"index": "shaders/ui.json"},
               "letterBoxSprite": None, "dotween": {}, "widget": {}, "videoAndStillCamera": None,
               "uiCamera": None, "videoAndStillScreenImage": None, "chatWidget": None, "dialogs": {},
               "frontCanvasOrder": []}
    story_files = {
        "story.json": site_asset(root, encode(story_json), prefix=prefix),
        "episode.json": site_asset(root, encode(episode_json), prefix=prefix),
        "scene.json": site_asset(root, encode(scene_json), prefix=prefix),
        "ui/ui.json": site_asset(root, encode(ui_json), prefix=prefix),
    }
    languages = {}
    fields = {"ja": "japanese", "en": "english", "zh-Hant": "traditionalChinese", "zh-Hans": "simplifiedChinese", "ko": "korean"}
    for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko"):
        fonts = {"format": "ournotes.story-fonts/1", "language": locale, "source": "open", "fonts": {},
                 "textures": {}, "materials": {}, "materialKeywords": {}, "texts": {},
                 "coverage": {"characters": 0, "missing": []}}
        language = {"format": "ournotes.story-language/1", "language": locale,
                    "mode": ("ja", "en", "zh-Hant", "zh-Hans", "ko").index(locale),
                    "field": fields[locale], "lineSpacing": 0, "fonts": "open", "roles": {}}
        languages[locale] = {"files": {
            "ui/fonts.json": site_asset(root, encode(fonts), "json", "gz", prefix=prefix),
            "ui/languages.json": site_asset(root, encode(language), "json", prefix=prefix),
        }}
    story_manifest = dict(format="ournotes.story-manifest/2", root="../", advId=1,
                          story={"advId": 1, "titles": {"en": "Fixture"}}, models={"m": "models/m.json"},
                          files=story_files, languages=languages)
    write(root, prefix + "stories/1.json", encode(story_manifest))
    write(root, prefix + "stories.json", encode(dict(format="ournotes.stories/1", stories=[
        dict(id="1", advId=1, manifest="stories/1.json")])))
    write(root, prefix + "charts.json", encode(dict(format=2, charts=[])))
    for name, text in (("story/index.html", "<html>story</html>"), ("story/player.js", "const story = true;"),
                       ("live2d/index.html", "<html>live2d</html>"), ("live2d/player.js", "const live2d = true;"),
                       ("ournotes-player.element.min.js", "const player = 1;"),
                       ("ournotes-player.story.element.min.js", "const storyPlayer = 1;"),
                       ("ournotes-player.live2d.element.min.js", "const live2dPlayer = 1;")):
        write(root, prefix + name, text.encode())


def songs_tree(root, *, player_commit="a" * 40):
    for name in sorted(companions._SONG_FILES):
        write(root, name, f"// synthetic local player file: {name}\n".encode())
    write(root, "build.json", encode(dict(player_commit=player_commit)))


def puzzle_tree(root):
    records = {}
    for name, data, mime in (("main.js", b"console.log('puzzle');", "text/javascript"),
                             ("assets/piece.png", b"\x89PNG\r\nsynthetic", "image/png")):
        write(root, f"slidepuzzle/dist/{name}", data)
        records[name] = dict(sha256=digest(data), bytes=len(data), mime=mime)
    write(root, "slidepuzzle/manifest.json", encode(dict(format="moenotes.slidepuzzle/1", files=records)))


class CompanionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.store = LocalStore(self.base / "store")

    def tearDown(self):
        self.temp.cleanup()

    def test_stage_restore_is_reproducible_and_does_not_activate_root(self):
        path, _ = ui_tree(self.source)
        expected, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.stage(self.store, self.source, revision), revision)
        self.assertEqual(companions.restore(self.store, revision), (expected, metadata))
        self.assertEqual(metadata["roots"], [path])
        self.assertEqual(metadata["game_ui"], {"tw": path})
        self.assertEqual(metadata["counts"], {"game_ui": 1})
        self.assertEqual(metadata["files"], 5)
        for name, sha in expected.items():
            self.assertEqual(companions.load(self.store, sha), (self.source / name).read_bytes())
        self.assertIsNone(self.store.read(ROOT))
        self.assertIsNone(self.store.read("published/companions/current.json"))

    def test_story_site_closure_stage_restore_and_content_addressed_parts(self):
        story_site_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))
        self.assertEqual(metadata["families"], ["story_site"])
        self.assertEqual(metadata["counts"]["stories"], 1)
        self.assertEqual(metadata["counts"]["models"], 1)
        self.assertEqual(metadata["roots"], ["stories.json"])
        self.assertTrue(any(name.endswith(".json.gz") for name in hashes))

    def test_story_site_rejects_each_missing_required_runtime_logical_file(self):
        required = [(None, logical) for logical in ("story.json", "episode.json", "scene.json")]
        required.extend((locale, logical)
                        for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko")
                        for logical in ("ui/fonts.json", "ui/languages.json"))
        for locale, logical in required:
            label = f"{locale}/{logical}" if locale else logical
            with self.subTest(missing=label), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                story_site_tree(root)
                manifest_path = root / "stories/1.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                file_map = manifest["files"] if locale is None else manifest["languages"][locale]["files"]
                entry = file_map.pop(logical)
                asset_paths = ([entry["asset"]] if "asset" in entry
                               else [part[1] for part in entry["parts"]])
                for asset_path in asset_paths:
                    (root / asset_path).unlink()
                write(root, "stories/1.json", encode(manifest))
                with self.assertRaisesRegex(CompanionError, "missing required"):
                    companions.verify(root)

    def test_story_site_requires_each_committed_language_group(self):
        for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko"):
            with self.subTest(missing=locale), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                story_site_tree(root)
                manifest_path = root / "stories/1.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                dropped = manifest["languages"].pop(locale)
                for entry in dropped["files"].values():
                    asset_paths = ([entry["asset"]] if "asset" in entry
                                   else [part[1] for part in entry["parts"]])
                    for asset_path in asset_paths:
                        (root / asset_path).unlink()
                write(root, "stories/1.json", encode(manifest))
                with self.assertRaisesRegex(CompanionError, "missing a required language group"):
                    companions.verify(root)

    def test_tw_and_jp_story_roots_are_independent_and_allow_same_model_ids(self):
        story_site_tree(self.source)
        story_site_tree(self.source, "jp/")
        hashes, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))
        self.assertEqual(metadata["roots"], ["jp/stories.json", "stories.json"])
        self.assertEqual(metadata["counts"]["stories"], 2)
        self.assertEqual(metadata["counts"]["models"], 2)
        self.assertEqual(sum(name.startswith("assets/") for name in hashes), 19)
        self.assertEqual(sum(name.startswith("jp/assets/") for name in hashes), 19)

    def test_story_roots_reject_cross_root_asset_refs_and_jp_orphans(self):
        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            story_site_tree(root, "jp/")
            jp_asset = next((root / "jp/assets").glob("*.json.gz"))
            jp_asset.unlink()
            with self.assertRaises(CompanionError):
                companions.verify(root)

        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            story_site_tree(root, "jp/")
            orphan = b"orphan jp asset"
            write(root, f"jp/assets/{digest(orphan)}.json", orphan)
            with self.assertRaises(CompanionError):
                companions.verify(root)

    def test_story_site_rejects_bad_references_assets_orphans_urls_and_unknown_files(self):
        mutations = [
            ("story path", lambda root: write(root, "stories.json", encode(dict(format="ournotes.stories/1", stories=[
                dict(id="1", advId=1, manifest="https://invalid.example/1.json")])))),
            ("story model", lambda root: write(root, "stories/1.json", encode(dict(
                format="ournotes.story-manifest/2", root="../", advId=1, story={}, files={}, languages={"en": {"files": {}}},
                models={"m": "models/missing.json"})))),
            ("external page URL", lambda root: write(root, "story/index.html", b'<a href="https://invalid.example">x</a>')),
            ("orphan manifest", lambda root: write(root, "stories/2.json", b"{}")),
            ("orphan asset", lambda root: write(root, f"assets/{digest(b'orphan')}.json", b"orphan")),
            ("unknown file", lambda root: write(root, "live2d/unknown.exe", b"not a producer file")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                story_site_tree(root)
                mutate(root)
                with self.assertRaises(CompanionError):
                    companions.verify(root)

        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            asset = next(root.glob("assets/*.json.gz"))
            asset.write_bytes(asset.read_bytes() + b"bad")
            with self.assertRaises(CompanionError):
                companions.verify(root)

    def test_song_page_exact_closure_metadata_and_attack_cases(self):
        songs_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        self.assertEqual(len([name for name in hashes if name.startswith("songs/")]), 10)
        self.assertEqual(metadata["songs"]["player_commit"], "a" * 40)
        self.assertEqual(len(metadata["songs"]["content_sha256"]), 64)
        self.assertEqual(metadata["counts"]["songs"], 1)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))

        cases = [
            ("extra song file", lambda root: write(root, "songs/extra.js", b"extra")),
            ("missing song file", lambda root: (root / "songs/replay-worker.js").unlink()),
            ("external URL", lambda root: write(root, "songs/catalog.js", b"fetch('https://invalid.example')")),
            ("invalid player commit", lambda root: write(root, "build.json", encode(dict(player_commit="short")))),
            ("content sha mismatch", lambda root: write(root, "build.json", encode(dict(
                player_commit="a" * 40, content_sha256="0" * 64)))),
        ]
        for label, mutate in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                songs_tree(root)
                mutate(root)
                with self.assertRaises(CompanionError):
                    companions.verify(root)

    def test_slidepuzzle_manifest_closure_stage_restore_and_attacks(self):
        puzzle_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        self.assertEqual(metadata["slidepuzzle"], {"files": 2})
        self.assertEqual(metadata["counts"]["slidepuzzle"], 1)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))

        cases = [
            ("unknown format", lambda root, doc: doc.update(format="unknown/1")),
            ("wrong sha", lambda root, doc: doc["files"]["main.js"].update(sha256="0" * 64)),
            ("unsafe mime", lambda root, doc: doc["files"]["main.js"].update(mime="application/vnd.android.package-archive")),
            ("orphan dist file", lambda root, doc: write(root, "slidepuzzle/dist/orphan.js", b"orphan")),
            ("external URL", lambda root, doc: write(root, "slidepuzzle/dist/main.js", b"fetch('https://invalid.example')")),
        ]
        for label, mutate in cases:
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                puzzle_tree(root)
                manifest_path = root / "slidepuzzle/manifest.json"
                doc = json.loads(manifest_path.read_bytes())
                mutate(root, doc)
                manifest_path.write_bytes(encode(doc))
                with self.subTest(label=label), self.assertRaises(CompanionError):
                    companions.verify(root)

    def test_both_game_ui_regions(self):
        ui_tree(self.source)
        ui_tree(self.source, "jp")
        _, metadata = companions.restore(self.store, companions.stage(self.store, self.source))
        self.assertEqual(set(metadata["game_ui"]), {"tw", "jp"})
        self.assertEqual(metadata["counts"]["game_ui"], 2)

    def test_missing_previously_published_region_is_rejected(self):
        ui_tree(self.source)
        ui_tree(self.source, "jp")
        prior = companions.stage(self.store, self.source)
        other = self.base / "other"
        other.mkdir()
        ui_tree(other)
        with self.assertRaises(CompanionError):
            companions.stage(self.store, other, prior)

    def test_metadata_is_revalidated_not_trusted(self):
        ui_tree(self.source)
        rev = companions.stage(self.store, self.source)
        data = json.loads(self.store.read(version_key(rev, "companions"))[0])
        data["metadata"]["bytes"] += 1
        changed = encode(data)
        forged = digest(changed)
        self.store.write(version_key(forged, "companions"), changed)
        with self.assertRaises(CompanionError):
            companions.restore(self.store, forged)

    def test_sha_objects_and_indexes_are_checked(self):
        ui_tree(self.source)
        revision = companions.stage(self.store, self.source)
        hashes, _ = companions.restore(self.store, revision)
        sha = next(iter(hashes.values()))
        key = companions.blob_key(sha)
        self.store.write(key, b"tampered", self.store.read(key)[1])
        with self.assertRaises(CompanionError):
            companions.restore(self.store, revision)
        with self.assertRaises(CompanionError):
            companions.stage(self.store, self.source)
        with self.assertRaises(CompanionError):
            companions.restore(self.store, "0" * 64)

    def test_changed_file_during_stage_fails(self):
        ui_tree(self.source)
        validated = companions.verify(self.source)
        target = next(self.source.rglob("pack.json"))
        target.write_bytes(b"changed")
        with patch.object(companions, "verify", return_value=validated):
            with self.assertRaises(Conflict):
                companions.stage(self.store, self.source)

    def test_missing_file_and_key(self):
        manifest, _ = ui_tree(self.source)
        pack = self.source / manifest.rsplit("/", 1)[0] / "pack.json"
        pack.unlink()
        with self.assertRaises(CompanionError):
            companions.verify(self.source)
        other = self.base / "other"
        other.mkdir()
        ui_tree(other, mutate=lambda doc, files: doc.pop("entries"))
        with self.assertRaises(CompanionError):
            companions.verify(other)

    def test_unreferenced_whitelisted_file_is_rejected(self):
        manifest, _ = ui_tree(self.source)
        write(self.source, manifest.rsplit("/", 1)[0] + "/orphan.json", b"{}")
        with self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_unreferenced_manifest_record_is_rejected(self):
        def mutate(doc, resources):
            resources["orphan.json"] = b"{}"
            doc["files"]["orphan.json"] = dict(sha256=digest(b"{}"), size=2, mime="application/json")
        ui_tree(self.source, mutate=mutate)
        with self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_unknown_schemas_and_raw_apk_are_rejected(self):
        for name in ("base.apk", "models/model.bin", "slidepuzzle/dist/main.apk", "songs/bonus.js", "assets/Cubism.js"):
            with self.subTest(name=name), self.assertRaises(CompanionError):
                companions.allowed_name(name)
        for schema in ("unknown/1", "moenotes.game-ui-library/2"):
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                ui_tree(Path(tmp), mutate=lambda doc, files: doc.update(schema=schema))
                with self.assertRaises(CompanionError):
                    companions.verify(Path(tmp))

    def test_traversal_and_redirect_references_are_rejected(self):
        for value in ("../private.json", "/private.json", "https://invalid.example/x.json", "//example/x.json",
                      "assets/%2e%2e/x", "assets/x?download=1", "C:/secret", "x\\secret", "x/../y", "NUL"):
            with self.subTest(value=value), self.assertRaises((CompanionError, ValueError)):
                companions.path_name(value)
        for path in ("../outside.json", "https://invalid.example/redirect"):
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                ui_tree(Path(tmp), mutate=lambda doc, files: doc["entries"]["formationSlot"].update(file=path))
                with self.assertRaises(CompanionError):
                    companions.verify(Path(tmp))

    def test_symlink_is_rejected_even_if_not_referenced(self):
        ui_tree(self.source)
        target = self.base / "outside.json"
        target.write_bytes(b"{}")
        link = self.source / "linked.json"
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("OS does not permit symlink creation")
        with self.assertRaises(ValueError):
            companions.verify(self.source)

    def test_duplicate_json_keys_nonfinite_and_unsafe_types(self):
        for data in (b'{"a":1,"a":2}', b'{"a":NaN}', b'\xff', b'{'):
            with self.subTest(data=data), self.assertRaises(CompanionError):
                companions.parse_json(data)
        with self.assertRaises(CompanionError):
            companions._integer(True, "test")
        for bad_sha in (None, "", "A" * 64, "../x", 3):
            with self.assertRaises(ValueError if False else Exception):
                companions.blob_key(bad_sha)

    def test_recognition_closed_bundle_and_counts(self):
        pins, _ = recognition_tree(self.source)
        with synthetic_pins(pins):
            hashes, metadata = companions.verify(self.source)
            rev = companions.stage(self.store, self.source)
            self.assertEqual(companions.restore(self.store, rev), (hashes, metadata))
        self.assertEqual(metadata["counts"], {"recognition": 1, "recognition_member": 1, "recognition_snap": 1})
        self.assertEqual(metadata["roots"], ["recognition/current.json"])

    def test_arbitrary_runtime_is_rejected_despite_self_consistent_hashes(self):
        recognition_tree(self.source)
        with self.assertRaisesRegex(CompanionError, "Runtime is outside"):
            companions.verify(self.source)

    def test_pinned_model_cannot_be_rebound_to_another_role(self):
        pins, _ = recognition_tree(self.source,
            mutate_models=lambda models, refs: models["locator"].update(model=refs["encoders"]["member"]))
        with synthetic_pins(pins), self.assertRaisesRegex(CompanionError, "exact MIT allowlist"):
            companions.verify(self.source)

    def test_missing_recognition_runtime_is_not_fetched(self):
        pins, _ = recognition_tree(self.source)
        (self.source / f"assets/{pins['runtime/ort-wasm-simd-threaded.wasm'][0]}.wasm").unlink()
        with synthetic_pins(pins):
            with self.assertRaisesRegex(CompanionError, "Missing referenced companion file"):
                companions.verify(self.source)

    def test_recognition_missing_keys_count_changes_redirect_and_extra_assets(self):
        mutations = [lambda b: b.pop("entries"), lambda b: b["counts"].update(member=2),
                     lambda b: b["files"]["models/locator.onnx"].update(path="https://invalid.example/redirect"),
                     lambda b: b.update(format="moenotes.recognition-bundle/1")]
        for mutate in mutations:
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                pins, _ = recognition_tree(root, mutate)
                with synthetic_pins(pins), self.assertRaises(CompanionError):
                    companions.verify(root)
        pins, _ = recognition_tree(self.source)
        write(self.source, f"assets/{digest(b'orphan')}.bin", b"orphan")
        with synthetic_pins(pins), self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_prepare_local_empty_output_and_external_pinned_lock(self):
        ui_tree(self.source)
        files, metadata = companions.verify(self.source)
        output = self.base / "out"
        output.mkdir()
        self.assertEqual(prepare(output, self.source), metadata)
        self.assertEqual(companions.verify(output), (files, metadata))
        lock_data = encode(dict(format=companions.LOCK_FORMAT, root="source", files=files))
        lock = self.base / "lock.json"
        lock.write_bytes(lock_data)
        locked_out = self.base / "locked-out"
        self.assertEqual(prepare(locked_out, locked_input=lock, locked_sha256=digest(lock_data)), metadata)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock, locked_sha256="0" * 64)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock)
        changed = copy.deepcopy(files)
        changed[next(iter(changed))] = "0" * 64
        lock_data = encode(dict(format=companions.LOCK_FORMAT, root="source", files=changed))
        lock.write_bytes(lock_data)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock, locked_sha256=digest(lock_data))
        self.assertFalse((self.base / "bad").exists())

    def test_prepare_cannot_replace_existing_files_or_overlap_source(self):
        ui_tree(self.source)
        output = self.base / "out"
        output.mkdir()
        (output / "keep").write_bytes(b"user")
        with self.assertRaises(CompanionError):
            prepare(output, self.source)
        self.assertEqual((output / "keep").read_bytes(), b"user")
        with self.assertRaises(CompanionError):
            prepare(self.source / "nested", self.source)
        with self.assertRaises(CompanionError):
            prepare(self.base / "out2")

    def test_lock_cannot_point_to_parent_or_url(self):
        lock = self.base / "lock.json"
        for root in ("../source", "/source", "https://invalid.example/data"):
            data = encode(dict(format=companions.LOCK_FORMAT, root=root, files={"x": "0" * 64}))
            lock.write_bytes(data)
            with self.assertRaises(CompanionError):
                locked_source(lock, digest(data))

    def test_module_cli_is_offline_and_reports_counts(self):
        ui_tree(self.source)
        result = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(self.source),
                                 "--output", str(self.base / "cli-out")], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["counts"]["game_ui"], 1)
        self.assertEqual(main(["--output", str(self.base / "no"), "--source", "https://invalid.example/private"]), 2)

    def test_module_cli_stages_synthetic_story_songs_and_puzzle_source(self):
        story_site_tree(self.source)
        songs_tree(self.source)
        puzzle_tree(self.source)
        result = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(self.source),
                                 "--output", str(self.base / "cli-site-out")], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        metadata = json.loads(result.stdout)
        self.assertEqual(set(metadata["families"]), {"story_site", "songs", "slidepuzzle"})
        self.assertEqual(metadata["counts"]["stories"], 1)
        self.assertEqual(metadata["counts"]["songs"], 1)
        self.assertEqual(metadata["counts"]["slidepuzzle"], 1)
        self.assertEqual(companions.verify(self.base / "cli-site-out")[1], metadata)

        bad_source = self.base / "cli-bad-source"
        bad_source.mkdir()
        story_site_tree(bad_source)
        songs_tree(bad_source)
        puzzle_tree(bad_source)
        write(bad_source, "songs/replay-worker.js", b"import('https://invalid.example/worker.js')")
        rejected = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(bad_source),
                                   "--output", str(self.base / "cli-bad-out")],
                                  capture_output=True, text=True, check=False)
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse((self.base / "cli-bad-out").exists())


if __name__ == "__main__":
    unittest.main()
