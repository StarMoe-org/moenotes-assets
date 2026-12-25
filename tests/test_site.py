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
from updater.storage import Conflict, LocalStore, _validate_key


_DEFAULT = object()


def released(*assets, **overrides):
    regions = {}
    for region in ("tw", "jp", "en", "kr"):
        names = overrides.get(region, list(assets))
        regions[region] = {"advIds": [10001], "assets": sorted(set(names))}
    return {"format": "moenotes.released-stories/1", "generatedAt": "2026-01-01T00:00:00.000Z", "byRegion": regions}


def story_table_pubs(keys):
    scopes = {}
    for language in site.SOURCES:
        entries = {}
        for key in keys:
            name = key.rsplit("/", 1)[-1] + ".json"
            ref = dict(sha256=digest(f"{language}:{key}".encode()), bytes=16, media_type="application/json")
            entries[key] = dict(key=key, converter="text", files={name: ref}, inputs=[])
        scopes[language] = dict(source=dict(resource_version="1", snapshot=f"snap-{language}"), entries=entries)
    scores_languages = {lang: dict(source=scope["source"], entries={}) for lang, scope in scopes.items()}
    return [SimpleNamespace(collection="assets", languages=scopes),
            SimpleNamespace(collection="scores", languages=scores_languages)]


def sample(language, key, name, data, converter="text"):
    media = {"text": "application/json", "image": "image/png", "audio": "audio/mp4",
             "cri": "video/mp4"}[converter]
    ref = dict(sha256=digest(data), bytes=len(data), media_type=media)
    entry = dict(converter=converter, files={name: ref})
    return SimpleNamespace(collection="assets", languages={language: dict(entries={key: entry})})


class RouteTests(unittest.TestCase):
    def test_region_and_language_collisions(self):
        script = "Adv/Episode/demo/demo-Text"
        pubs = []
        for language in site.SOURCES:
            for key, name, converter in [(script, "demo-Text.json", "text"), (SCORE, "0001_00.json", "text"),
                                          (JACKET, "cover 1_0.png", "image"), ("Cri/Sound/song", "song.m4a", "audio"),
                                          ("Cri/Video/song", "song.mp4", "cri")]:
                pubs.append(sample(language, key, name, language.encode(), converter))
        # Without a whitelist, Adv/Episode text tables fail closed even though scores/jackets still publish.
        closed_paths = site.routes(reversed(pubs))
        self.assertFalse(any("Adv/Episode/" in path for path in closed_paths))
        self.assertIn(f"zh-Hans/{SCORE}/0001_00.json", closed_paths)

        paths = site.routes(reversed(pubs), released_stories=released("demo"))
        for lang, prefix in [("zh-cn", "zh-Hans"), ("zh-tw", "zh-Hant"), ("ja-jp", "jp/ja"),
                             ("en-us", "en/en"), ("ko-kr", "kr/ko")]:
            for name in [f"{lang}/{JACKET}/cover 1_0.png", f"{prefix}/{script}/demo-Text.json",
                         f"{prefix}/{SCORE}/0001_00.json", f"{prefix}/Cri/Sound/song/song.m4a",
                         f"{prefix}/Cri/Video/song/song.mp4"]:
                self.assertEqual(paths[name]["sha256"], digest(lang.encode()))
        # Scores use canonical direct paths only (no cross-locale shared fan-out); Cri media keeps fan-out.
        score_paths = {p for p in paths if p.endswith(f"{SCORE}/0001_00.json")}
        self.assertEqual(score_paths, {f"{p}/{SCORE}/0001_00.json" for p in ("zh-Hans", "zh-Hant", "en/en", "kr/ko", "jp/ja")})
        self.assertNotIn(f"en/zh-Hans/{SCORE}/0001_00.json", paths)
        self.assertEqual(paths["kr/en/Cri/Sound/song/song.m4a"], paths["kr/ko/Cri/Sound/song/song.m4a"])
        self.assertEqual(paths["kr/en/Cri/Video/song/song.mp4"], paths["kr/ko/Cri/Video/song/song.mp4"])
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

    def test_accepts_real_unicode_and_punctuation_in_catalog_filenames(self):
        for key in (
            "zh-Hans/GachaAnimation/2_Screen/Texture/LensFlare/flare_08/flare_08 (1)_0.png",
            "zh-Hans/Image/Option/軽量モード背景_0.webp",
            "zh-Hans/Stamp/illust/stamp_uika&mutsumi_001/stamp_uika&mutsumi_001.png",
        ):
            _validate_key(key)

    def test_rejects_windows_path_syntax_and_trailing_names(self):
        for key in ("a\\b", "a:b", "a?.json", "a/.", "a/..", "a/file. ", "CON/file.json"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                _validate_key(key)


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

    def export(self, released_stories=_DEFAULT):
        whitelist = released("demo") if released_stories is _DEFAULT else released_stories
        return site.publish(self.root, self.output, released_stories=whitelist)

    def test_exports_static_browser_source_and_catalog_indexes(self):
        key = "Adv/Episode/demo/demo-Text"
        pub = AssetPublication(self.store)
        ref = pub.blob(b"[]", "application/json")
        entry = dict(key=key, converter="text", profile="fixture", identity="a" * 64,
                     inputs=[dict(id="bundle/one", plain_sha256="b" * 64, download_sha256="c" * 64)],
                     files={"demo-Text.json": ref})
        scope = dict(source=self.jackets["source"], entries={key: entry},
                     groups=[dict(converter="text", prefix="Adv/", keys=[key])])
        self.stage(pub, scope)
        release.publish(self.store)
        marker = self.export()
        root = self.output / marker["siteRoot"]
        index = json.loads((root / "browser/index.json").read_bytes())
        self.assertEqual(index["format"], "moenotes.browser/1")
        source = self.asserted_source(index["sources"], "zh-tw")
        self.assertEqual(source["path"], "browser/zh-tw.json")
        catalog = json.loads((root / source["path"]).read_bytes())
        row = next(item for item in catalog["entries"] if item["key"] == key)
        self.assertEqual(row["dependencies"], ["bundle/one"])
        self.assertEqual(row["files"][0]["path"], f"zh-Hant/{key}/demo-Text.json")
        self.assertEqual(row["files"][0]["sha256"], ref["sha256"])
        catalog_v2 = source["catalogV2"]
        for doc_path in [catalog_v2["tree"], catalog_v2["keys"], *catalog_v2["shards"].values(), *catalog_v2["shas"].values()]:
            self.assertTrue((root / doc_path).is_file(), doc_path)
            self.assertIn(doc_path, json.loads((root / "index.json").read_bytes())["files"])
        self.assertIn("browser/index.json", json.loads((root / "index.json").read_bytes())["files"])
        self.assertIn("versions/current_version.json", json.loads((root / "index.json").read_bytes())["files"])
        current = json.loads((root / "versions/current_version.json").read_bytes())
        self.assertEqual(set(current["regions"]), {source["region"] for source in index["sources"]})
        self.assertEqual(current["pending"], {})
        self.assertEqual(current["regions"]["tw"]["locales"]["zh-Hant"]["snapshot"], self.jackets["source"]["snapshot"])
        self.assertEqual(current["regions"]["tw"]["master_version"], "m1")

    @staticmethod
    def asserted_source(sources, language):
        return next(source for source in sources if source["language"] == language)

    def change(self):
        pub = AssetPublication(self.store)
        key = "Adv/Episode/demo/demo-Text"
        ref = pub.blob(b"[]", "application/json")
        entry = dict(key=key, converter="text", files={"demo-Text.json": ref})
        self.stage(pub, dict(source=self.jackets["source"], entries={key: entry},
                             groups=[dict(converter="text", prefix="Adv/", keys=[key])]))
        return release.publish(self.store)

    def test_current_version_manifest_covers_every_published_region(self):
        languages = {}
        for language, (region, locale) in site.SOURCES.items():
            origin = dict(self.jackets["source"], region=region, locale=locale, snapshot=f"snap-{language}")
            languages[language] = {"source": origin}
        manifest = site.asset_release_manifest(SimpleNamespace(languages=languages))
        self.assertEqual(set(manifest["regions"]), {"tw", "en", "kr", "jp"})
        self.assertEqual(manifest["pending"], {})
        self.assertEqual(manifest["regions"]["tw"]["locales"], {
            "zh-Hans": {"snapshot": "snap-zh-cn"}, "zh-Hant": {"snapshot": "snap-zh-tw"}})
        self.assertEqual(manifest["regions"]["jp"]["locales"], {"ja": {"snapshot": "snap-ja-jp"}})

        release.publish(self.store)
        marker = self.export()
        site_root = self.output / marker["siteRoot"]
        current = json.loads((site_root / "versions/current_version.json").read_bytes())
        self.assertEqual(set(current["regions"]), set(json.loads((site_root / "index.json").read_bytes())["servers"]))
        index = json.loads((site_root / "index.json").read_bytes())
        self.assertEqual(index["files"]["versions/current_version.json"], digest((site_root / "versions/current_version.json").read_bytes()))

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


    def test_apk_derived_data_is_verified_published_and_restorable_without_raw_apk(self):
        folder, _ = self.player()
        shader_dir = folder / "apk-data" / "shaders" / "Live2D_Cubism_Mask" / "gles3"
        shader_dir.mkdir(parents=True)
        parsed = folder / "apk-data" / "shaders" / "Live2D_Cubism_Mask.json"
        variant = shader_dir / "s0p0_vertex_0.glsl"
        parsed_bytes = b'{"name":"Live2D/Cubism/Mask"}'
        parsed.write_bytes(parsed_bytes)
        variant.write_bytes(b"void main() {}")
        apk_doc = dict(format=1, apk=dict(sha256=digest(b"synthetic-base-apk"), bytes=2048, unityVersion="6000.3"),
                       scripts=dict(file="shared.assets", classes=[[1, "Assembly", "Game", "Example"]]),
                       resources={"cubismMask": {"shader": "Live2D/Cubism/Mask"}},
                       shaders=[dict(name="Live2D/Cubism/Mask", source="globalgamemanagers",
                                     parsed=parsed.name, variants=[dict(file="Live2D_Cubism_Mask/gles3/s0p0_vertex_0.glsl")])])
        (folder / "apk-data" / "apk.json").write_text(json.dumps(apk_doc))
        source_doc = dict(format=1, package="com.bilibili.sirius", versionCode=1, versionName="fixture",
                          baseSha256=apk_doc["apk"]["sha256"], baseBytes=apk_doc["apk"]["bytes"],
                          playSha256=apk_doc["apk"]["sha256"], manifestSha256=digest(b"play manifest"))
        (folder / "apk-data" / "source.json").write_text(json.dumps(source_doc))

        hashes, counts = player_site.verify(folder)
        self.assertEqual(counts["apk_data"], 4)
        self.assertIn("apk-data/apk.json", hashes)
        (folder / "apk-data" / "base.apk").write_bytes(b"raw APK must not ship")
        with self.assertRaisesRegex(IntegrityError, "unreferenced files"):
            player_site.verify(folder)
        (folder / "apk-data" / "base.apk").unlink()

        release.publish(self.store, player=folder)
        shutil.rmtree(folder)
        marker = self.export()
        self.assertEqual(marker["player"]["apk_data"], 4)
        target = self.output / marker["siteRoot"] / "chart-site" / "apk-data"
        self.assertEqual((target / "apk.json").read_bytes(), json.dumps(apk_doc).encode())
        self.assertEqual(json.loads((target / "source.json").read_bytes()), source_doc)
        self.assertEqual((target / "shaders" / "Live2D_Cubism_Mask.json").read_bytes(), parsed_bytes)
        self.assertFalse((target / "base.apk").exists())

    def test_player_packages_and_restores_both_apk_regions(self):
        folder, _ = self.player()
        for prefix, package in (("apk-data", "com.bilibili.sirius"), ("apk-data/jp", "com.bushiroad.sirius")):
            root = folder / prefix
            (root / "shaders").mkdir(parents=True)
            apk_sha = digest(package.encode())
            apk = dict(sha256=apk_sha, bytes=2048, unityVersion="6000.3")
            source = dict(format=1, package=package, versionCode=1, versionName="fixture", baseSha256=apk_sha,
                          baseBytes=apk["bytes"], playSha256=apk_sha, manifestSha256=digest(b"manifest"))
            if prefix.endswith("/jp"):
                apk.update(scriptsSha256=digest(b"scripts split"), bootSha256=apk_sha)
                source.update(scriptsSha256=apk["scriptsSha256"])
            document = dict(format=1, apk=apk, resources={},
                            scripts=dict(file="shared.assets", classes=[[1, "Assembly", "Game", "Example"]]),
                            shaders=[dict(name="Mask", parsed="mask.json", variants=[])])
            (root / "apk.json").write_text(json.dumps(document))
            (root / "source.json").write_text(json.dumps(source))
            (root / "shaders" / "mask.json").write_text(json.dumps({"region": package}))

        hashes, counts = player_site.verify(folder)
        self.assertEqual(counts["apk_data"], 6)
        self.assertIn("apk-data/jp/shaders/mask.json", hashes)
        revision = player_site.stage(self.store, folder)
        self.assertEqual(player_site.restore(self.store, revision), (hashes, counts))
        with (folder / "apk-data/jp/base.apk").open("wb") as handle:
            handle.write(b"must not ship")
        with self.assertRaisesRegex(IntegrityError, "unreferenced files"):
            player_site.verify(folder)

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

    def test_companion_snapshot_exports_verified_files_and_game_ui_roots(self):
        revision = "f" * 64
        game_ui = f"game-ui/tw/{'a' * 64}/manifest.json"
        contents = {
            "recognition/current.json": b'{"format":"moenotes.recognition-pointer/1"}',
            game_ui: b'{"schema":"moenotes.game-ui-library/1","region":"tw"}',
        }
        files = {path: digest(data) for path, data in contents.items()}
        by_sha = {digest(data): data for data in contents.values()}
        metadata = dict(roots=sorted(contents), game_ui={"tw": game_ui},
                        counts={"recognition": 1, "recognition_member": 1, "recognition_snap": 0, "game_ui": 1},
                        files=len(files), bytes=sum(map(len, contents.values())))
        with patch.object(release.companions, "restore", return_value=(files, metadata)), \
                patch.object(site.companions, "load", side_effect=lambda _store, sha: by_sha[sha]):
            root = release.publish(self.store, companions_revision=revision)
            marker = self.export()
        self.assertEqual(root["collections"]["companions"], revision)
        self.assertEqual(marker["companions"], dict(metadata, revision=revision))
        target = self.output / marker["siteRoot"]
        for path, content in contents.items():
            self.assertEqual((target / path).read_bytes(), content)
        index = json.loads((target / "index.json").read_bytes())
        self.assertEqual(index["companions"]["game_ui"], {"tw": game_ui})
        self.assertEqual({path: index["files"][path] for path in files}, files)

    def test_slim_index_omits_files_table_and_supports_cli_flag(self):
        release.publish(self.store)
        marker = site.publish(self.root, self.output, link_manifest=True, omit_index_hashes=True)
        site_root = self.output / marker["siteRoot"]
        raw = (site_root / "index.json").read_bytes()
        self.assertLess(len(raw), 2048)
        index = json.loads(raw)
        self.assertEqual(index["format"], "moenotes.site/1")
        self.assertNotIn("files", index)
        for key in ("root", "generation", "music", "servers", "assets", "counts", "files_sha256"):
            self.assertIn(key, index)
        self.assertEqual(len(index["files_sha256"]), 64)
        self.assertEqual(index["generation"], marker["generation"])
        self.assertGreater(marker["files"], 0)
        # Unchanged republish reuses the exact same slim index directory.
        again = site.publish(self.root, self.output, link_manifest=True, omit_index_hashes=True)
        self.assertFalse(again["published"])
        self.assertEqual(again["siteRoot"], marker["siteRoot"])

        # Also supported on the full-copy (non link-manifest) publish path and via CLI flag.
        plain_out = self.output.parent / "plain-slim"
        plain_marker = site.publish(self.root, plain_out, omit_index_hashes=True)
        plain_index = json.loads((plain_out / plain_marker["siteRoot"] / "index.json").read_bytes())
        self.assertNotIn("files", plain_index)

        cli_out = self.output.parent / "cli-slim"
        argv = ["updater.site", "--store", str(self.root), "--output", str(cli_out),
                "--link-manifest", "--omit-site-index-hashes"]
        with patch("sys.argv", argv):
            self.assertEqual(site.main(), 0)
        cli_marker = json.loads((cli_out / "build.json").read_bytes())
        self.assertNotIn("files", json.loads((cli_out / cli_marker["siteRoot"] / "index.json").read_bytes()))


    def test_refuses_overlapping_or_unrelated_output(self):
        with self.assertRaises(ValueError):
            site.publish(self.root, self.root / "bad")
        self.output.mkdir()
        (self.output / "build.json").write_bytes(b"{}")
        with self.assertRaises(IntegrityError):
            self.export()

    def test_metadata_only_release_and_link_manifest_skip_absent_remote_media_blobs(self):
        # Remove large media blobs (.png/.mp4/.m4a/.acb) from local store to simulate pull-meta runner.
        removed = 0
        for ext in ("*.png", "*.mp4", "*.m4a", "*.acb"):
            for path in (self.root / "store").rglob(ext):
                path.unlink()
                removed += 1
        self.assertGreater(removed, 0)
        with self.assertRaises(IntegrityError):
            release.publish(self.store)
        root_result = release.publish(self.store, verify_blobs=False)
        self.assertTrue(root_result["published"])
        delta_out = self.output.parent / "delta-out"
        marker = site.publish(self.root, delta_out, link_manifest=True)
        self.assertTrue(marker["published"])
        links_doc = json.loads((delta_out / site.LINKS_FILE).read_bytes())
        self.assertEqual(links_doc["format"], site.LINKS_FORMAT)
        self.assertGreater(len(links_doc["links"]), 0)
        self.assertTrue((delta_out / marker["siteRoot"] / "browser" / "index.json").is_file())



class BrowserCatalogV2Tests(unittest.TestCase):
    def build_documents(self, per_language=180, heavy=False):
        import re
        self.path_re = re.compile(r"^[A-Za-z0-9_.\-/]+$")
        all_languages = {}
        for language, (region, locale) in sorted(site.SOURCES.items()):
            count = per_language * (8 if heavy and language == "zh-cn" else 1)
            entries = {}
            for i in range(count):
                key = f"Category{i % 9}/Group{i % 23}/item_{i:05d}_with_a_long_identifier_suffix"
                deps = [f"{(i + k) % 41:064x}" for k in range(3)]
                files = {}
                for name, media in [
                    (f"tex_{i}.png", "image/png"), (f"tex_{i}.webp", "image/webp"),
                    (f"score_{i}.sus", "text/plain; charset=utf-8"), (f"data_{i}.json", "application/json"),
                    (f"voice_{i}.m4a", "audio/mp4"), (f"movie_{i}.mp4", "video/mp4"),
                    (f"cue_{i}.acb", "application/x-cri-acb"), (f"raw_{i}.bin", "application/octet-stream"),
                    (f"custom_{i}.json", "application/x-custom+json"),
                ]:
                    payload = f"{language}:{key}:{name}".encode()
                    files[name] = dict(sha256=digest(payload), bytes=len(payload), media_type=media)
                entries[key] = dict(key=key, converter="text", files=files, inputs=[dict(id=d) for d in deps])
            source = dict(resource_version="2026-1", snapshot=f"{language}:snapshot")
            all_languages[language] = {"source": source, "entries": entries}
        scores_languages = {lang: {"source": scope["source"], "entries": {}}
                            for lang, scope in all_languages.items()}
        pubs = [SimpleNamespace(collection="assets", languages=all_languages),
                SimpleNamespace(collection="scores", languages=scores_languages)]
        return site.browser_documents(pubs)

    def check_reconstruction(self, docs, shard_limit):
        index = json.loads(docs["browser/index.json"])
        self.assertEqual(index["format"], "moenotes.browser/1")
        self.assertEqual(len(index["sources"]), 5)
        for source in index["sources"]:
            language, region, locale = source["language"], source["region"], source["locale"]
            self.assertEqual(source["path"], f"browser/{language}.json")
            self.assertIn(source["path"], docs)
            v1 = json.loads(docs[source["path"]])
            self.assertEqual(v1["format"], "moenotes.browser-catalog/1")
            cv2 = source["catalogV2"]
            self.assertEqual(cv2["format"], "moenotes.browser-catalog/2")
            for p in [cv2["tree"], cv2["keys"], *cv2["shards"].values(), *cv2["shas"].values()]:
                self.assertRegex(p, self.path_re)
                self.assertNotIn("..", p)
                self.assertIn(p, docs)

            tree = json.loads(docs[cv2["tree"]])
            self.assertEqual(tree["format"], "moenotes.browser-tree/2")
            self.assertEqual((tree["region"], tree["language"], tree["locale"], tree["snapshot"]),
                             (region, language, locale, source["snapshot"]))
            keys_doc = json.loads(docs[cv2["keys"]])
            self.assertEqual(keys_doc["format"], "moenotes.browser-keys/2")

            self.assertEqual(set(cv2["shards"]), set(cv2["shas"]))
            bucket_ids = sorted(cv2["shards"], key=lambda b: int(b))
            self.assertEqual(bucket_ids, [f"{i:02d}" for i in range(len(bucket_ids))])

            reconstructed = []
            dir_direct = {}
            total_files = declared_bytes = 0
            all_deps = set()
            expected_keys = []
            for b_idx, bid in enumerate(bucket_ids):
                shard_bytes = docs[cv2["shards"][bid]]
                self.assertLessEqual(len(shard_bytes), shard_limit)
                shard = json.loads(shard_bytes)
                self.assertEqual(shard["format"], "moenotes.browser-shard/2")
                sha_table = json.loads(docs[cv2["shas"][bid]])
                self.assertIsInstance(sha_table, list)
                self.assertEqual(len(sha_table), len(shard["entries"]))
                for row_idx, (key, type_idx, dep_idxs, file_rows) in enumerate(shard["entries"]):
                    expected_keys.append([key, b_idx])
                    self.assertEqual(len(sha_table[row_idx]), len(file_rows))
                    deps_unique = sorted({shard["dependencies"][i] for i in dep_idxs})
                    out_files = []
                    for f_idx, frow in enumerate(file_rows):
                        self.assertIn(len(frow), (2, 3, 4))
                        name, size = frow[0], frow[1]
                        media = frow[2] if len(frow) >= 3 and frow[2] is not None else (
                            site.BROWSER_V2_MEDIA_TYPES["." + name.rsplit(".", 1)[-1].lower()])
                        canonical = f"{'' if region == 'tw' else region + '/'}{locale}/{key}/{name}"
                        full_path = frow[3] if len(frow) == 4 else canonical
                        self.assertEqual(full_path, canonical)
                        out_files.append(dict(name=name, path=full_path, bytes=size,
                                              sha256=sha_table[row_idx][f_idx], media_type=media))
                    all_deps.update(deps_unique)
                    total_files += len(out_files)
                    declared_bytes += sum(f["bytes"] for f in out_files)
                    for f in out_files:
                        d = f"{key}/{f['name']}".rsplit("/", 1)[0]
                        dir_direct[d] = dir_direct.get(d, 0) + 1
                    reconstructed.append(dict(key=key, type=shard["types"][type_idx],
                                              dependencies=deps_unique, files=out_files))
            self.assertEqual(reconstructed, v1["entries"])
            self.assertEqual(tree["stats"], dict(bundles=len(all_deps), assets=total_files,
                                                 files=total_files, declared_bytes=declared_bytes))
            self.assertEqual(keys_doc["entries"], expected_keys)
            self.assertEqual(set(keys_doc["bundles"].keys()), all_deps)
            for dep, bucket_indices in keys_doc["bundles"].items():
                self.assertEqual(bucket_indices, sorted(set(bucket_indices)))
                self.assertTrue(all(0 <= i < len(bucket_ids) for i in bucket_indices))
            dirs_map = {row[0]: row for row in tree["dirs"]}
            self.assertIn("", dirs_map)
            self.assertEqual(dirs_map[""][2], total_files)
            for d, count in dir_direct.items():
                self.assertEqual(dirs_map[d][1], count)
                self.assertTrue(dirs_map[d][3])

            first_file = reconstructed[0]["files"][0]["path"]
            expected_prefix = f"{'' if region == 'tw' else region + '/'}{locale}/"
            self.assertTrue(first_file.startswith(expected_prefix), first_file)
            self.assertNotIn(f"/{language}/", first_file)
            if language == "zh-cn":
                self.assertTrue(first_file.startswith("zh-Hans/"))
            elif language == "zh-tw":
                self.assertTrue(first_file.startswith("zh-Hant/"))
            elif language == "ja-jp":
                self.assertTrue(first_file.startswith("jp/ja/"))
            elif language == "en-us":
                self.assertTrue(first_file.startswith("en/en/"))
            elif language == "ko-kr":
                self.assertTrue(first_file.startswith("kr/ko/"))
        return index

    def test_v2_dual_track_reconstructs_v1_across_all_languages(self):
        docs = self.build_documents(per_language=2200, heavy=True)
        index = self.check_reconstruction(docs, 512 * 1024)
        zh_cn = self.asserted_source(index["sources"], "zh-cn")
        self.assertGreater(len(zh_cn["catalogV2"]["shards"]), 3)

    @staticmethod
    def asserted_source(sources, language):
        return next(source for source in sources if source["language"] == language)

    def test_v2_tiny_bucket_budget_splits_deterministically_and_overrides_stay_lossless(self):
        docs_a = self.build_documents(per_language=30)
        with patch.object(site, "BROWSER_V2_SHARD_BYTES", 2048):
            docs = self.build_documents(per_language=30)
            self.check_reconstruction(docs, 2048)
        with patch.object(site, "BROWSER_V2_SHARD_BYTES", 2048):
            docs_again = self.build_documents(per_language=30)
        self.assertEqual(json.loads(docs_a["browser/index.json"])["sources"][0]["catalogV2"]["format"],
                         "moenotes.browser-catalog/2")
        for bid, path in json.loads(docs["browser/index.json"])["sources"][0]["catalogV2"]["shards"].items():
            self.assertEqual(docs[path], docs_again[path], f"non-deterministic shard {bid}")

        row_file, sha = site._browser_v2_file("clip.m4a", dict(bytes=10, media_type="audio/custom", sha256="a" * 64),
                                             "tw/zh-Hans/Other/clip.m4a", "zh-Hans/Key/clip.m4a")
        self.assertEqual(row_file, ["clip.m4a", 10, "audio/custom", "tw/zh-Hans/Other/clip.m4a"])
        self.assertEqual(sha, "a" * 64)
        row_std, _ = site._browser_v2_file("clip.m4a", dict(bytes=10, media_type="audio/mp4", sha256="a" * 64),
                                          "zh-Hans/Key/clip.m4a", "zh-Hans/Key/clip.m4a")
        self.assertEqual(row_std, ["clip.m4a", 10])
        row_reloc, _ = site._browser_v2_file("clip.m4a", dict(bytes=10, media_type="audio/mp4", sha256="a" * 64),
                                            "tw/zh-Hans/Other/clip.m4a", "zh-Hans/Key/clip.m4a")
        self.assertEqual(row_reloc, ["clip.m4a", 10, None, "tw/zh-Hans/Other/clip.m4a"])


class StoryTableReleaseTests(unittest.TestCase):
    TABLES = ("Episode", "Text", "Sound", "SoundCueSheet", "Video")

    def keys_for(self, asset):
        return [f"Adv/Episode/{asset}/{asset}-{table}" for table in self.TABLES]

    def test_routes_and_browser_v1_v2_fail_closed_and_filter_by_region(self):
        tw_only, both, secret = "adv_script_tw_only_01", "adv_script_both_01", "adv_script_unreleased_secret_01"
        pubs = story_table_pubs(self.keys_for(tw_only) + self.keys_for(both) + self.keys_for(secret))

        closed_routes = site.routes(pubs)
        self.assertFalse(any("Adv/Episode/" in path for path in closed_routes))
        closed_docs = site.browser_documents(pubs)
        for name, blob in closed_docs.items():
            if name.startswith("browser/"):
                for token in (tw_only, both, secret):
                    self.assertNotIn(token.encode(), blob, name)

        wl = released(tw=[tw_only, both], jp=[both], en=[], kr=[])
        paths = site.routes(pubs, released_stories=wl)
        for asset in (tw_only, both):
            for table in self.TABLES:
                for locale in ("zh-Hans", "zh-Hant"):
                    expected = f"{locale}/Adv/Episode/{asset}/{asset}-{table}/{asset}-{table}.json"
                    self.assertIn(expected, paths)
        self.assertIn(f"jp/ja/Adv/Episode/{both}/{both}-Text/{both}-Text.json", paths)
        self.assertFalse(any(path.startswith(("jp/ja/Adv/Episode/adv_script_tw_only_01",
                                              "en/en/Adv/Episode", "kr/ko/Adv/Episode", "tw/",
                                              "en/zh-Hans/Adv/Episode")) for path in paths))
        self.assertFalse(any(secret in path for path in paths))

        docs = site.browser_documents(pubs, released_stories=wl)
        index = json.loads(docs["browser/index.json"])
        for source in index["sources"]:
            region = source["region"]
            lang_docs = [source["path"], source["catalogV2"]["tree"], source["catalogV2"]["keys"],
                         *source["catalogV2"]["shards"].values(), *source["catalogV2"]["shas"].values()]
            joined = b"".join(docs[p] for p in lang_docs)
            self.assertNotIn(secret.encode(), joined, region)
            v1_keys = {item["key"] for item in json.loads(docs[source["path"]])["entries"]}
            v2_keys = {row[0] for row in json.loads(docs[source["catalogV2"]["keys"]])["entries"]}
            self.assertEqual(v1_keys, v2_keys)
            tree = json.loads(docs[source["catalogV2"]["tree"]])
            dir_names = " ".join(row[0] for row in tree["dirs"])
            self.assertNotIn(secret, dir_names)
            if region == "tw":
                expected = set(self.keys_for(tw_only) + self.keys_for(both))
                self.assertIn(tw_only, joined.decode())
            elif region == "jp":
                expected = set(self.keys_for(both))
                self.assertNotIn(tw_only, joined.decode("utf-8"))
            else:
                expected = set()
                self.assertNotIn(tw_only, joined.decode("utf-8"))
                self.assertNotIn(both, joined.decode("utf-8"))
            self.assertEqual(v1_keys, expected)
            prefix = "" if region == "tw" else region + "/"
            for key in v1_keys:
                self.assertIn(f"{prefix}{source['locale']}/{key}/{key.rsplit('/', 1)[-1]}.json",
                              [f["path"] for e in json.loads(docs[source["path"]])["entries"] if e["key"] == key
                               for f in e["files"]])

    def test_include_story_tables_emits_all_five_tables_in_routes_and_browser_v1_v2(self):
        asset = "adv_script_all_regions_01"
        keys = self.keys_for(asset)
        pubs = story_table_pubs(keys)

        closed = site.routes(pubs, include_story_tables=False)
        self.assertFalse(any("Adv/Episode/" in path for path in closed))

        paths = site.routes(pubs, include_story_tables=True)
        self.assertEqual(len(paths), 25)
        for locale_prefix in ("zh-Hans", "zh-Hant", "jp/ja", "en/en", "kr/ko"):
            for table in self.TABLES:
                name = f"{asset}-{table}"
                self.assertIn(f"{locale_prefix}/Adv/Episode/{asset}/{name}/{name}.json", paths)

        docs = site.browser_documents(pubs, include_story_tables=True)
        index = json.loads(docs["browser/index.json"])
        self.assertEqual(len(index["sources"]), 5)
        for source in index["sources"]:
            v1_keys = {item["key"] for item in json.loads(docs[source["path"]])["entries"]}
            v2_keys = {row[0] for row in json.loads(docs[source["catalogV2"]["keys"]])["entries"]}
            self.assertEqual(v1_keys, set(keys), source["language"])
            self.assertEqual(v2_keys, set(keys), source["language"])
            shard_keys = set()
            for shard_path in source["catalogV2"]["shards"].values():
                shard_keys.update(row[0] for row in json.loads(docs[shard_path])["entries"])
            self.assertEqual(shard_keys, set(keys))

        for bad_call in (
            lambda: site.routes(pubs, released_stories=released(asset), include_story_tables=True),
            lambda: site.browser_documents(pubs, released_stories=released(asset), include_story_tables=True),
        ):
            with self.assertRaises(ValueError):
                bad_call()

    def test_no_shared_fanout_across_locales_for_text_tables(self):
        asset = "adv_script_single_locale"
        key = f"Adv/Episode/{asset}/{asset}-Text"
        all_pubs = story_table_pubs([key])
        zh_cn_scope = all_pubs[0].languages["zh-cn"]
        one_pub = [SimpleNamespace(collection="assets", languages={"zh-cn": zh_cn_scope})]
        paths = site.routes(one_pub, released_stories=released(tw=[asset], jp=[], en=[], kr=[]))
        self.assertEqual(list(paths), [f"zh-Hans/{key}/{asset}-Text.json"])

    def test_story_table_routes_match_frontend_script_table_urls(self):
        asset = "adv_script_mygo_001_1_01"
        for table in self.TABLES:
            key = f"Adv/Episode/{asset}/{asset}-{table}"
            paths = site.routes(story_table_pubs([key]), released_stories=released(asset))
            expected = {
                "zh-cn": f"zh-Hans/{key}/{asset}-{table}.json",
                "zh-tw": f"zh-Hant/{key}/{asset}-{table}.json",
                "ja-jp": f"jp/ja/{key}/{asset}-{table}.json",
                "en-us": f"en/en/{key}/{asset}-{table}.json",
                "ko-kr": f"kr/ko/{key}/{asset}-{table}.json",
            }
            self.assertEqual(set(paths), set(expected.values()))
            for relative in expected.values():
                self.assertEqual(paths[relative]["media_type"], "application/json")

    def test_load_released_stories_validation(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        good = base / "good.json"
        good.write_text(json.dumps(released("adv_script_ok_1")), encoding="utf-8")
        loaded = site.load_released_stories(good)
        self.assertEqual(loaded["byRegion"]["tw"]["assets"], ["adv_script_ok_1"])

        bad_docs = [
            {},
            dict(released("a"), format="moenotes.released-stories/0"),
            {"format": site.RELEASED_STORIES_FORMAT, "byRegion": {"tw": {"assets": []}}},
        ]
        wrong_type = released("a")
        wrong_type["byRegion"]["tw"]["assets"] = "not-a-list"
        bad_docs.append(wrong_type)
        for bad_asset in ("", "../escape", "dir/name", "name.json", "has space", "dash-name", 123, None):
            doc = released("ok")
            doc["byRegion"]["jp"]["assets"] = [bad_asset]
            bad_docs.append(doc)
        for i, doc in enumerate(bad_docs):
            path = base / f"bad-{i}.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.subTest(doc=doc), self.assertRaises(IntegrityError):
                site.load_released_stories(path)
        broken = base / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        with self.assertRaises(IntegrityError):
            site.load_released_stories(broken)
        with self.assertRaises(IntegrityError):
            site.load_released_stories(base / "missing.json")
        with self.assertRaises(IntegrityError):
            site.routes([], released_stories={"format": "wrong", "byRegion": {}})


class StoryTablePublishTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.output = base / "store", base / "site"
        self.store = LocalStore(self.root)
        scores, self.jackets = snapshot(self.store)
        self.stage(ScorePublication(self.store), scores)
        self.stage(Publication(self.store), self.jackets)
        self.pub = AssetPublication(self.store)
        self.entries = {}
        for asset in ("adv_script_pub_ok", "adv_script_pub_secret"):
            key = f"Adv/Episode/{asset}/{asset}-Text"
            ref = self.pub.blob(b'{"_allData":[]}', "application/json")
            self.entries[key] = dict(key=key, converter="text", files={f"{asset}-Text.json": ref})
        self.stage(self.pub, dict(source=self.jackets["source"], entries=self.entries,
                                 groups=[dict(converter="text", prefix="Adv/", keys=list(self.entries))]))
        release.publish(self.store)

    def stage(self, pub, scope):
        pub.activate(pub.stage({"zh-tw": scope}))

    def assert_public_leak_free(self, site_root, allow_ok):
        ok_rel = "zh-Hant/Adv/Episode/adv_script_pub_ok/adv_script_pub_ok-Text/adv_script_pub_ok-Text.json"
        secret_rel = "zh-Hant/Adv/Episode/adv_script_pub_secret/adv_script_pub_secret-Text/adv_script_pub_secret-Text.json"
        self.assertEqual((site_root / ok_rel).is_file(), allow_ok)
        self.assertFalse((site_root / secret_rel).exists())
        for path in site_root.rglob("browser/*"):
            if path.is_file():
                self.assertNotIn(b"adv_script_pub_secret", path.read_bytes(), str(path))
                if not allow_ok:
                    self.assertNotIn(b"adv_script_pub_ok", path.read_bytes(), str(path))

    def test_publish_default_fail_closed_and_whitelisted(self):
        marker = site.publish(self.root, self.output)
        self.assert_public_leak_free(self.output / marker["siteRoot"], allow_ok=False)

        wl_path = self.output.parent / "released.json"
        wl_path.write_text(json.dumps(released(tw=["adv_script_pub_ok"])), encoding="utf-8")
        loaded = site.load_released_stories(wl_path)
        out2 = self.output.parent / "whitelisted"
        marker2 = site.publish(self.root, out2, released_stories=loaded)
        self.assert_public_leak_free(out2 / marker2["siteRoot"], allow_ok=True)
        index2 = json.loads((out2 / marker2["siteRoot"] / "index.json").read_bytes())
        self.assertIn("zh-Hant/Adv/Episode/adv_script_pub_ok/adv_script_pub_ok-Text/adv_script_pub_ok-Text.json",
                      index2["files"])

    def test_include_story_tables_publish_and_cli_end_to_end(self):
        marker = site.publish(self.root, self.output, include_story_tables=True)
        site_root = self.output / marker["siteRoot"]
        for asset in ("adv_script_pub_ok", "adv_script_pub_secret"):
            rel = f"zh-Hant/Adv/Episode/{asset}/{asset}-Text/{asset}-Text.json"
            self.assertTrue((site_root / rel).is_file(), rel)
            catalog = (site_root / "browser/zh-tw.json").read_text(encoding="utf-8")
            self.assertIn(asset, catalog)

        with self.assertRaises(ValueError):
            site.publish(self.root, self.output.parent / "never",
                         released_stories=released("adv_script_pub_ok"), include_story_tables=True)

        wl_path = self.output.parent / "released-both.json"
        wl_path.write_text(json.dumps(released("adv_script_pub_ok")), encoding="utf-8")
        cli_out = self.output.parent / "cli-both"
        with patch("sys.argv", ["updater.site", "--store", str(self.root), "--output", str(cli_out),
                                "--released-stories", str(wl_path), "--include-story-tables"]):
            self.assertEqual(site.main(), 2)
        self.assertFalse((cli_out / "build.json").exists())

        cli_all = self.output.parent / "cli-all"
        with patch("sys.argv", ["updater.site", "--store", str(self.root), "--output", str(cli_all),
                                "--include-story-tables"]):
            self.assertEqual(site.main(), 0)
        built = json.loads((cli_all / "build.json").read_bytes())["siteRoot"]
        self.assertTrue((cli_all / built / "zh-Hant/Adv/Episode/adv_script_pub_secret/adv_script_pub_secret-Text/adv_script_pub_secret-Text.json").is_file())

    def test_cli_released_stories_flag_end_to_end(self):
        wl_path = self.output.parent / "cli-released.json"
        wl_path.write_text(json.dumps(released(tw=["adv_script_pub_ok"])), encoding="utf-8")
        cli_out = self.output.parent / "cli-out"
        argv = ["updater.site", "--store", str(self.root), "--output", str(cli_out),
                "--released-stories", str(wl_path)]
        with patch("sys.argv", argv):
            self.assertEqual(site.main(), 0)
        marker = json.loads((cli_out / "build.json").read_bytes())
        self.assert_public_leak_free(cli_out / marker["siteRoot"], allow_ok=True)

        # A corrupted whitelist file aborts the CLI fail-closed and preserves the published marker.
        before = (cli_out / "build.json").read_bytes()
        wl_path.write_text('{"format":"wrong","byRegion":{}}', encoding="utf-8")
        with patch("sys.argv", argv):
            self.assertEqual(site.main(), 2)
        self.assertEqual((cli_out / "build.json").read_bytes(), before)

        proc = subprocess.run(
            [sys.executable, "-B", "-m", "updater.site", "--store", str(self.root), "--output", str(cli_out),
             "--released-stories", str(wl_path)],
            capture_output=True, cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual((cli_out / "build.json").read_bytes(), before)
