import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_music_site import LANGUAGE, JACKET, SCORE, snapshot
from updater import music_site, player_site, release, site
from updater.assets import AssetPublication
from updater.publication import ROOT, IntegrityError, Publication, digest
from updater.scores import ScorePublication
from updater.storage import Conflict, LocalStore


def sample(language, key, name, data, converter="text"):
    media = {"text": "application/json", "image": "image/png", "audio": "audio/mp4"}[converter]
    ref = dict(sha256=digest(data), bytes=len(data), media_type=media)
    entry = dict(converter=converter, files={name: ref})
    return SimpleNamespace(collection="assets", languages={language: dict(entries={key: entry})})


class RouteTests(unittest.TestCase):
    def test_region_and_language_collisions(self):
        script = "Adv/Episode/demo/demo-Text"
        pubs = []
        for language in site.SOURCES:
            for key, name, converter in [(script, "demo-Text.json", "text"), (SCORE, "0001_00.json", "text"),
                                          (JACKET, "cover 1_0.png", "image"), ("Cri/Sound/song", "song.m4a", "audio")]:
                pubs.append(sample(language, key, name, language.encode(), converter))
        paths = site.routes(reversed(pubs))
        for lang, prefix in [("zh-cn", "zh-Hans"), ("zh-tw", "zh-Hant"), ("ja-jp", "jp/ja"),
                             ("en-us", "en/en"), ("ko-kr", "kr/ko")]:
            for name in [f"{lang}/{JACKET}/cover 1_0.png", f"{prefix}/{script}/demo-Text.json",
                         f"{prefix}/{SCORE}/0001_00.json", f"{prefix}/Cri/Sound/song/song.m4a"]:
                self.assertEqual(paths[name]["sha256"], digest(lang.encode()))
        self.assertEqual(paths[f"en/zh-Hans/{SCORE}/0001_00.json"], paths[f"en/en/{SCORE}/0001_00.json"])
        self.assertEqual(paths["kr/en/Cri/Sound/song/song.m4a"], paths["kr/ko/Cri/Sound/song/song.m4a"])
        self.assertNotIn(f"en/zh-Hans/{script}/demo-Text.json", paths)
        self.assertNotIn(f"en/{script}/demo-Text.json", paths)
        self.assertNotIn(f"ja-jp/{SCORE}/0001_00.json", paths)

    def test_tw_chart_jacket_uses_same_server_when_only_traditional_is_available(self):
        png = sample("zh-tw", JACKET, "cover.png", b"tw", "image")
        other = sample("zh-tw", "Image/Card/cover", "cover.png", b"card", "image")
        paths = site.routes([png, other])
        self.assertEqual(paths[f"zh-cn/{JACKET}/cover.png"], paths[f"zh-tw/{JACKET}/cover.png"])
        self.assertNotIn("zh-cn/Image/Card/cover/cover.png", paths)
        self.assertNotIn(f"zh-cn/{JACKET}/cover.png", site.routes([sample("en-us", JACKET, "cover.png", b"en", "image")]))

    def test_reject_conflicts_and_unsafe_paths(self):
        one = sample(LANGUAGE, SCORE, "a.json", b"a")
        self.assertEqual(site.routes([one, one]), site.routes([one]))
        for name in ("a.json", "A.json", "../a.json", "aux.json"):
            with self.subTest(name=name), self.assertRaises((IntegrityError, ValueError)):
                site.routes([one, sample(LANGUAGE, SCORE, name, b"b")])


class SiteTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.output = base / "store", base / "site"
        self.store = LocalStore(self.root)
        scores, self.jackets = snapshot(self.store)
        self.stage(ScorePublication(self.store), scores)
        self.stage(Publication(self.store), self.jackets)

    def stage(self, pub, scope):
        pub.activate(pub.stage({LANGUAGE: scope}))

    def export(self):
        return site.publish(self.root, self.output)

    def change(self):
        pub = AssetPublication(self.store)
        key = "Adv/Episode/demo/demo-Text"
        ref = pub.blob(b"[]", "application/json")
        entry = dict(key=key, converter="text", files={"demo-Text.json": ref})
        self.stage(pub, dict(source=self.jackets["source"], entries={key: entry},
                             groups=[dict(converter="text", prefix="Adv/", keys=[key])]))
        return release.publish(self.store)

    def test_pinned_urls_index_zero_writes_and_rollback(self):
        with self.assertRaises(IntegrityError):
            self.export()
        root = release.publish(self.store)
        old = self.export()
        with self.assertRaises(IntegrityError):
            music_site.publish(self.root, LANGUAGE, self.output)
        with patch.object(LocalStore, "write", side_effect=AssertionError("unexpected write")):
            self.assertFalse(self.export()["published"])
        self.change()
        new = self.export()
        self.assertNotEqual(old["siteRoot"], new["siteRoot"])
        self.assertEqual(new["servers"], {"tw": "music/zh-tw"})
        directory = self.output / new["siteRoot"]
        raw = (directory / "index.json").read_bytes()
        self.assertEqual(new["siteRoot"], "versions/" + digest(raw))
        for name, sha in json.loads(raw)["files"].items():
            self.assertEqual(digest((directory / name).read_bytes()), sha)
        script = "zh-Hant/Adv/Episode/demo/demo-Text/demo-Text.json"
        self.assertEqual((directory / script).read_bytes(), b"[]")
        self.assertFalse((self.output / old["siteRoot"] / script).exists())
        release.publish(self.store, root["revision"])
        self.assertEqual(self.export(), dict(old, generation=3))

    def test_corruption_interruption_and_root_race_preserve_pointer(self):
        old = release.publish(self.store)
        self.export()
        marker = self.output / "build.json"
        before = marker.read_bytes()
        self.change()
        with patch.object(site, "immutable", side_effect=OSError), self.assertRaises(OSError):
            self.export()
        self.assertEqual(marker.read_bytes(), before)
        write = site.immutable

        def switch(target, name, data):
            write(target, name, data)
            if name.endswith("/index.json"):
                release.publish(self.store, old["revision"])

        with patch.object(site, "immutable", switch), self.assertRaises(Conflict):
            self.export()
        self.assertEqual(marker.read_bytes(), before)
        release.publish(self.store)
        next(self.output.rglob("demo-Text.json")).write_bytes(b"damaged")
        with self.assertRaises(IntegrityError):
            self.export()
        self.assertEqual(marker.read_bytes(), before)

    def player(self, data=b"{}"):
        folder = self.output.parent / "player"
        store = LocalStore(folder)
        name = f"assets/{digest(data)}.json"
        store.write(name, data)
        store.write("assets/unused.bin", b"unused")
        direct = dict(asset=name, size=len(data))
        parts = dict(size=len(b'{"a":' + data + b',"b":' + data + b'}'),
                     parts=[["a", name, len(data)], ["b", name, len(data)]])
        chart = dict(musicId=1, difficulty="easy")
        model = dict(id="m", key="Character/Live2D/001_adv/m/model/m")
        def document(value):
            raw = json.dumps(value).encode()
            path = f"assets/{digest(raw)}.json"
            store.write(path, raw)
            return dict(asset=path, size=len(raw))

        live = dict(chart, notes="notes.json", scene="scene.json", noteAssets="sprites.json",
                    liveAudio="sounds.json", audio=dict(file="song.m4a"))
        sound = dict(musicId=1, music=dict(soundId=1), sounds={"1": dict(layers=[dict(file="song.m4a")]),
                                                            "2": dict(layers=[dict(file="tap.flac")])})
        chart_files = {"live.json": document(live), "notes.json": direct, "scene.json": direct,
                       "sprites.json": direct, "sounds.json": document(sound), "song.m4a": direct, "tap.flac": direct}
        info = dict(format=1, name="m", key=model["key"], moc3="m.moc3", prefab="m.prefab.json",
                    textures=["body.png"], shaders="shaders.json")
        model_files = {"model.json": document(info), "m.prefab.json": parts, "m.moc3": direct,
                       "body.png": direct, "shaders.json": direct}
        for kind, key, fields, files in [("charts", "1_easy", chart, chart_files), ("models", "m", model, model_files)]:
            path = f"{kind}/{key}.json"
            row = dict(fields, id=key, manifest=path, files=len(files), bytes=sum(f["size"] for f in files.values()))
            store.write(path, json.dumps(dict(fields, format=2, files=files)).encode())
            store.write(kind + ".json", json.dumps({"format": 2, kind: [row]}).encode())
        return folder, name

    def test_root_player_restores_files_after_input_removal(self):
        folder, name = self.player()
        first = release.publish(self.store, player=folder)
        old = self.export()
        self.assertEqual(old["player"]["revision"], first["collections"]["player"])
        target = self.output / old["siteRoot"] / "chart-site"
        expected = {path: (folder / path).read_bytes() for path in
                    (name, "charts.json", "charts/1_easy.json", "models.json", "models/m.json")}
        self.assertEqual({path: (target / path).read_bytes() for path in expected}, expected)
        self.assertFalse((target / "assets/unused.bin").exists())
        with patch.object(LocalStore, "write", side_effect=AssertionError("unexpected write")):
            self.assertFalse(release.publish(self.store, player=folder)["published"])
            self.assertFalse(self.export()["published"])

        shutil.rmtree(folder)
        folder, other = self.player(b"[]")
        second = release.publish(self.store, player=folder)
        shutil.rmtree(folder)
        new = self.export()
        self.assertNotEqual(first["collections"]["player"], second["collections"]["player"])
        self.assertNotEqual(first["revision"], second["revision"])
        self.assertNotEqual(old["siteRoot"], new["siteRoot"])
        self.assertEqual((self.output / new["siteRoot"] / "chart-site" / other).read_bytes(), b"[]")

        shutil.rmtree(self.output / old["siteRoot"])
        restored = release.publish(self.store, first["revision"])
        self.assertEqual(restored["collections"], first["collections"])
        self.assertEqual(restored["previous"], second["revision"])
        self.assertEqual(self.export(), dict(old, generation=3))
        self.assertEqual({path: (target / path).read_bytes() for path in expected}, expected)

    def test_root_player_rejects_omission_category_loss_and_override(self):
        folder, _ = self.player()
        release.publish(self.store, player=folder)
        self.export()
        marker = self.output / "build.json"
        root, before = self.store.read(ROOT), marker.read_bytes()
        with self.assertRaises(IntegrityError):
            release.publish(self.store)
        self.assertEqual(self.store.read(ROOT), root)
        with self.assertRaises(IntegrityError):
            site.publish(self.root, self.output, player=folder)
        self.assertEqual(marker.read_bytes(), before)
        for kind in ("charts", "models"):
            index = folder / f"{kind}.json"
            original = index.read_bytes()
            for content in (None, json.dumps({"format": 2, kind: []}).encode()):
                with self.subTest(kind=kind, content=content):
                    if content is None:
                        index.unlink()
                    else:
                        index.write_bytes(content)
                    with self.assertRaises(IntegrityError):
                        release.publish(self.store, player=folder)
                    self.assertEqual(self.store.read(ROOT), root)
            index.write_bytes(original)
        self.assertEqual(marker.read_bytes(), before)

    def test_damaged_historical_player_blocks_rollback(self):
        folder, name = self.player()
        first = release.publish(self.store, player=folder)
        blob = self.root / player_site.blob_key(Path(name).stem)
        self.assertEqual(blob.read_bytes(), b"{}")
        shutil.rmtree(folder)
        folder, _ = self.player(b"[]")
        release.publish(self.store, player=folder)
        shutil.rmtree(folder)
        self.export()
        marker = self.output / "build.json"
        root, before = self.store.read(ROOT), marker.read_bytes()
        blob.write_bytes(b"[]")
        with self.assertRaises(IntegrityError):
            release.publish(self.store, first["revision"])
        self.assertEqual(self.store.read(ROOT), root)
        self.assertFalse(self.export()["published"])
        self.assertEqual(marker.read_bytes(), before)

    def test_release_cli_pins_player_and_rejects_combined_rollback(self):
        folder, _ = self.player()
        command = [sys.executable, "-B", "-m", "updater.release", "--store", str(self.root), "--player", str(folder)]
        first = json.loads(subprocess.check_output(command))
        self.assertRegex(first["collections"]["player"], r"^[a-f0-9]{64}$")
        self.assertEqual(self.export()["player"]["revision"], first["collections"]["player"])
        before = self.store.read(ROOT)
        failed = subprocess.run(command + ["--rollback", first["revision"]], capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.store.read(ROOT), before)

    def test_player_pins_verified_files_and_rejects_damage(self):
        release.publish(self.store)
        before = self.export()
        folder, name = self.player()
        def export():
            return site.publish(self.root, self.output, player=folder)
        marker = export()
        self.assertNotEqual(before["siteRoot"], marker["siteRoot"])
        self.assertEqual(marker["player"], dict(path="chart-site", models=1, charts=1))
        target = self.output / marker["siteRoot"] / "chart-site"
        self.assertEqual((target / name).read_bytes(), b"{}")
        self.assertFalse((target / "assets/unused.bin").exists())
        with patch.object(LocalStore, "write", side_effect=AssertionError("unexpected write")):
            self.assertFalse(export()["published"])
        with self.assertRaises(IntegrityError):
            self.export()
        models = folder / "models.json"
        saved = models.read_bytes()
        models.unlink()
        with self.assertRaisesRegex(IntegrityError, "player models"):
            export()
        models.write_bytes(saved)
        for content in (b"[]", None):
            if content is None:
                (folder / name).unlink()
            else:
                (folder / name).write_bytes(content)
            with self.assertRaises(IntegrityError):
                export()
        self.assertEqual(json.loads((self.output / "build.json").read_bytes())["siteRoot"], marker["siteRoot"])


    def test_player_rejects_broken_parts_indices_and_swapped_manifests(self):
        folder, name = self.player()
        for path, old, new in [("models/m.json", '"b",', '"a",'), ("models/m.json", '"size": 15', '"size": 16'),
                               ("models/m.json", name, "../outside"), ("charts.json", "charts/1_easy", "charts/2_easy"),
                               ("charts/1_easy.json", "easy", "hard"), ("models.json", '"format": 2', '"format": 3')]:
            with self.subTest(change=new):
                file = folder / path
                data = file.read_text()
                self.assertIn(old, data)
                file.write_text(data.replace(old, new))
                with self.assertRaises(IntegrityError):
                    site.player_site.verify(folder)
                file.write_text(data)

    def test_missing_internal_references_preserve_root_and_site(self):
        folder, _ = self.player()
        release.publish(self.store, player=folder)
        self.export()
        root = self.store.read(ROOT)
        marker = self.output / "build.json"
        before = marker.read_bytes()
        for kind, key, missing in [("charts", "1_easy", ["notes.json", "scene.json", "sprites.json", "sounds.json",
                                                        "song.m4a", "tap.flac"]),
                                   ("models", "m", ["m.moc3", "m.prefab.json", "body.png", "shaders.json"])]:
            manifest = folder / kind / f"{key}.json"
            original = manifest.read_bytes()
            for path in missing:
                with self.subTest(path=path):
                    doc = json.loads(original)
                    doc["files"]["unrelated.bin"] = doc["files"].pop(path)
                    manifest.write_text(json.dumps(doc))
                    with self.assertRaisesRegex(IntegrityError, "Missing logical player file"):
                        release.publish(self.store, player=folder)
                    self.assertEqual(self.store.read(ROOT), root)
                    self.assertEqual(marker.read_bytes(), before)
            manifest.write_bytes(original)

    def test_malformed_player_metadata_preserves_site(self):
        release.publish(self.store)
        self.export()
        marker = self.output / "build.json"
        before = marker.read_bytes()
        folder, _ = self.player()
        for paths, old, new in [(["models.json", "models/m.json"], "/m/model/m", "/other/model/other"),
                                (["charts.json", "charts/1_easy.json"], '"musicId": 1', '"musicId": true'),
                                (["charts.json"], '"charts": [', '"charts": {} ,"ignored": [')]:
            with self.subTest(change=new):
                originals = {folder / path: (folder / path).read_text() for path in paths}
                for path, text in originals.items():
                    self.assertIn(old, text)
                    path.write_text(text.replace(old, new))
                with self.assertRaises(IntegrityError):
                    site.publish(self.root, self.output, player=folder)
                self.assertEqual(marker.read_bytes(), before)
                for path, text in originals.items():
                    path.write_text(text)

    def test_refuses_overlapping_or_unrelated_output(self):
        with self.assertRaises(ValueError):
            site.publish(self.root, self.root / "bad")
        self.output.mkdir()
        (self.output / "build.json").write_bytes(b"{}")
        with self.assertRaises(IntegrityError):
            self.export()
