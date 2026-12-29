"""Synthetic production player closure tests; no network or real game data is used."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_companions import songs_tree
from updater import companions, music_compact, production_player
from updater.pipeline import SOURCES
from updater.storage import LocalStore


def synthetic_songs_js():
    """Minimal songs.js fixture carrying the three upstream anchors byte-for-byte."""
    return (
        b'const q = new URLSearchParams(location.search);\n'
        b'const site = new URL(q.get("site") || "../music-data/", location.href);\n'
        b'const load = async () => ({});\n'
        b'// ---------------------------------------------------------------- app\n'
        b'const main = async () => {\n'
        b'  const songs = await load("music-data.json");\n'
        b'};\n'
    )


class ProductionPlayerClosureTests(unittest.TestCase):
    @staticmethod
    def _write(root: Path, relative: str, value=b"fixture"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)

    def _story_root(self, root: Path, prefix: str):
        base = root / prefix
        self._write(base, "stories.json", json.dumps({
            "format": "ournotes.stories/1",
            "stories": [{"id": "1", "advId": 1, "manifest": "stories/1.json"}],
        }).encode())
        self._write(base, "models.json", json.dumps({
            "format": 2,
            "models": [{"id": "m", "manifest": "models/m.json"}],
        }).encode())
        self._write(base, "charts.json", b'{"format":2,"charts":[]}')
        descriptor = {
            "kind": "stage",
            "artifacts": [{"asset": "assets/artifact.png"}],
        }
        self._write(base, "assets/descriptor.json", json.dumps(descriptor).encode())
        self._write(base, "assets/artifact.png")
        self._write(base, "stories/1.json", json.dumps({
            "files": {"resources/stage/main.json": {"asset": "assets/descriptor.json"}},
            "languages": {},
            "models": {"m": "models/m.json"},
        }).encode())
        self._write(base, "models/m.json", b'{"files":{}}')
        self._write(base, "story/index.html")
        self._write(base, "live2d/index.html")
        for bundle in companions._PLAYER_BUNDLES:
            self._write(base, bundle)

    def test_collects_songs_and_both_story_regions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._story_root(root, "")
            self._story_root(root, "jp")
            for name in companions._SONG_FILES:
                self._write(root, name)

            names = production_player._story_companion_source(root)

            self.assertTrue(companions._SONG_FILES <= names)
            self.assertIn("assets/descriptor.json", names)
            self.assertIn("assets/artifact.png", names)
            self.assertIn("jp/assets/descriptor.json", names)
            self.assertIn("jp/assets/artifact.png", names)
            self.assertIn("stories.json", names)
            self.assertIn("jp/stories.json", names)
            self.assertIn("jp/story/index.html", names)
            self.assertIn("jp/ournotes-player.story.element.min.js", names)

    def test_manifest_refs_decodes_gzip_resource_descriptor_and_four_tuple_parts(self):
        import gzip
        from updater.publication import digest
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw_descriptor = json.dumps({"artifacts": [{"asset": "assets/art.png"}]}).encode()
            gz_descriptor = gzip.compress(raw_descriptor, mtime=0)
            descriptor_asset = f"assets/{digest(raw_descriptor)}.json.gz"
            self._write(root, descriptor_asset, gz_descriptor)

            part_raw = b"\"a\":1"
            gz_part = gzip.compress(part_raw, mtime=0)
            gz_part_asset = f"assets/{digest(part_raw)}.json.gz"
            self._write(root, gz_part_asset, gz_part)
            model = {
                "format": 3,
                "files": {
                    "m.prefab.json": {"size": len(b"{" + part_raw + b"}"),
                                      "parts": [["a", gz_part_asset, len(part_raw), len(gz_part)]]},
                },
            }
            self._write(root, "models/m.json", json.dumps(model).encode())
            assets = set()
            production_player._manifest_refs(root, "models/m.json", assets)
            self.assertIn(gz_part_asset, assets)

            story = {"files": {"resources/stage/main.json": {
                "asset": descriptor_asset, "size": len(raw_descriptor), "stored": len(gz_descriptor),
            }}}
            self._write(root, "stories/1.json", json.dumps(story).encode())
            assets = set()
            production_player._manifest_refs(root, "stories/1.json", assets)
            self.assertIn(descriptor_asset, assets)
            self.assertIn("assets/art.png", assets)

    def test_rejects_story_output_without_songs_page(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._story_root(root, "")
            with self.assertRaisesRegex(production_player.PlayerBuildError, "songs page"):
                production_player._story_companion_source(root)

    def test_copies_shared_songs_and_story_pages_into_two_regions(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "player"
            output = base / "output"
            commit = "a" * 40
            self._write(source, "examples/story-list/index.html", b"story")
            self._write(source, "examples/live2d/index.html", b"live2d")
            self._write(source, "examples/songs/index.html", b"songs")
            self._write(source, "examples/songs/songs.js", synthetic_songs_js())
            for bundle in companions._PLAYER_BUNDLES:
                self._write(source, f"dist/{bundle}", bundle.encode())

            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
                production_player._copy_player_pages(output, source, commit)

            self.assertEqual(b"songs", (output / "songs/index.html").read_bytes())
            patched_songs_js = (output / "songs/songs.js").read_text(encoding="utf-8")
            self.assertIn("function decodeMusicFactsView(", patched_songs_js)
            self.assertIn('await load("build.json", true)', patched_songs_js)
            self.assertFalse((output / "jp/songs").exists())
            for prefix in ("", "jp/"):
                self.assertEqual(b"story", (output / f"{prefix}story/index.html").read_bytes())
                self.assertEqual(b"live2d", (output / f"{prefix}live2d/index.html").read_bytes())
                for bundle in companions._PLAYER_BUNDLES:
                    self.assertEqual(bundle.encode(), (output / f"{prefix}{bundle}").read_bytes())

    def test_non_story_stage_keeps_songs_and_does_not_touch_story_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, output = base / "player", base / "output"
            commit = "b" * 40
            self._write(source, "examples/live2d/index.html", b"live2d")
            for name in companions._SONG_FILES:
                data = synthetic_songs_js() if name == "songs/songs.js" else name.encode()
                self._write(source, "examples/" + name, data)
            for kind in ("ournotes-player", "ournotes-player.live2d"):
                self._write(source, f"dist/{kind}.element.min.js")
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
                production_player._copy_player_pages(output, source, commit, skip_stories=True)
            store = LocalStore(base / "store")
            revision = production_player._stage_story_companions(store, output, skip_stories=True)
            files, metadata = companions.restore(store, revision)
            self.assertEqual(set(files), companions._SONG_FILES | {"build.json"})
            self.assertEqual(metadata["songs"]["player_commit"], commit)
            self.assertTrue((output / "live2d/index.html").is_file())
            self.assertFalse((output / "story").exists())
            self.assertFalse((output / "jp").exists())

    def test_build_accepts_existing_local_store_instance(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            player_out = base / "player-out"
            player_src = base / "player-src"
            apk_dir = base / "apk-data"
            commit = "c" * 40
            self._write(player_out, "charts.json", b'{"format":2,"charts":[]}')
            self._write(player_src, "examples/live2d/index.html", b"live2d")
            for name in companions._SONG_FILES:
                data = synthetic_songs_js() if name == "songs/songs.js" else name.encode()
                self._write(player_src, "examples/" + name, data)
            for kind in ("ournotes-player", "ournotes-player.live2d"):
                self._write(player_src, f"dist/{kind}.element.min.js")
            intl_sha = "1" * 64
            jp_sha = "2" * 64
            self._write(apk_dir, "apk.json", json.dumps({"apk": {"sha256": intl_sha}}).encode())
            self._write(apk_dir, "jp/apk.json", json.dumps({"apk": {"sha256": jp_sha}}).encode())
            fake_source = SimpleNamespace(
                build_player=lambda skip_stories=False: {
                    "path": str(player_out),
                    "charts": 1,
                    "models": 1,
                    "apk_sha256": intl_sha,
                    "jp_apk_sha256": jp_sha,
                    "story_count": 0,
                    "story_models": 0,
                }
            )
            store = LocalStore(base / "store")
            fake_files = {"charts.json": "3" * 64}
            fake_counts = {"charts": 1, "models": 1, "apk_data": 4}
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)), \
                    patch("updater.production_player.player_site.verify", return_value=(fake_files, fake_counts)), \
                    patch("updater.production_player.player_site.stage", return_value="4" * 64), \
                    patch("updater.production_player.player_site.restore", return_value=(fake_files, fake_counts)):
                result = production_player.build(fake_source, store, apk_dir, player_src, commit, skip_stories=True)
            self.assertEqual(result["revision"], "4" * 64)
            self.assertEqual(result["charts"], 1)
            self.assertEqual(result["models"], 1)
            self.assertEqual(result["apk_data"], 4)


class BasePlayerFingerprintTests(unittest.TestCase):
    def test_base_fingerprint_excludes_story_tables_and_assembly_but_tracks_base_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            master = root / "master"
            apk_data = root / "apk"
            master.mkdir()
            apk_data.mkdir()
            (master / "MasterLiveMusic.json").write_bytes(b'{"music":1}')
            (master / "MasterText.json").write_bytes(b'{"text":1}')
            (master / "MasterAdv.json").write_bytes(b'{"adv":1}')
            (master / "current_version.json").write_bytes(b'{"v":1}')
            (master / "MasterManifest.json").write_bytes(b'{"m":1}')
            (apk_data / "apk.json").write_bytes(b'{"apk":"sha"}')
            catalog = [(region, locale, "r1", f"snap-{language}")
                       for language, (region, locale) in SOURCES.items()]
            commit = "a" * 40

            base = production_player.base_player_inputs_fingerprint(catalog, master, apk_data, player_commit=commit)
            full = production_player.player_inputs_fingerprint(catalog, master, apk_data, skip_stories=True,
                                                               assembly_sha256="b" * 64)
            self.assertEqual(production_player.BASE_PLAYER_RECIPE_VERSION, "moenotes.base-player/2")

            (master / "MasterAdv.json").write_bytes(b'{"adv":2}')
            (master / "MasterAdvChat.json").write_bytes(b'{"chat":1}')
            (master / "current_version.json").write_bytes(b'{"v":2}')
            (master / "MasterManifest.json").write_bytes(b'{"m":2}')
            self.assertEqual(production_player.base_player_inputs_fingerprint(catalog, master, apk_data,
                                                                              player_commit=commit), base)
            self.assertNotEqual(production_player.player_inputs_fingerprint(
                catalog, master, apk_data, skip_stories=True, assembly_sha256="b" * 64), full)
            self.assertNotEqual(production_player.player_inputs_fingerprint(
                catalog, master, apk_data, skip_stories=True, assembly_sha256="c" * 64), full)

            (master / "MasterLiveMusic.json").write_bytes(b'{"music":2}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit=commit), base)
            (master / "MasterLiveMusic.json").write_bytes(b'{"music":1}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit="d" * 40), base)
            (apk_data / "apk.json").write_bytes(b'{"apk":"other"}')
            self.assertNotEqual(production_player.base_player_inputs_fingerprint(
                catalog, master, apk_data, player_commit=commit), base)


REAL_UPSTREAM_SONGS_JS = Path("D:/Python_Project/moenotes/node_modules/ournotes-player/examples/songs/songs.js")
MOENOTES_FACTS_ADAPTER = Path("D:/Python_Project/moenotes/src/lib/chart-data/facts-adapter.ts")
REAL_SAMPLE_ROOT = Path("D:/Python_Project/moenotes-assets/artifacts/score-check/replay-ref")


class StoryListImportTests(unittest.TestCase):
    def test_story_list_imports_are_rewritten_to_bundle(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            story = root / 'story'
            story.mkdir()
            (story / 'story-list.js').write_text('\n'.join(['import "../../src/story/define.js";', 'import { loadStoryList } from "./listing.js";', '']), encoding='utf-8')
            (story / 'listing.js').write_text('import { fetchStoryIndex, STORY_POOL_INDEX_FORMAT } from "../../src/story/pool-index.js";\n', encoding='utf-8')
            production_player._rewrite_story_list_imports(story, root)
            text = (story / 'story-list.js').read_text(encoding='utf-8')
            self.assertIn('import "../ournotes-player.story.element.min.js";', text)
            listing = (story / 'listing.js').read_text(encoding='utf-8')
            self.assertIn('from "../ournotes-player.story.element.min.js"', listing)
            self.assertIn('./listing.js', text)

            jp_story = root / 'jp' / 'story'
            jp_story.mkdir(parents=True)
            (jp_story / 'listing.js').write_text('import { fetchStoryIndex } from "../../src/story/pool-index.js";\n', encoding='utf-8')
            production_player._rewrite_story_list_imports(jp_story, root)
            self.assertIn('from "../../ournotes-player.story.element.min.js"', (jp_story / 'listing.js').read_text(encoding='utf-8'))

    def test_story_list_unknown_source_import_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            story = root / 'story'
            story.mkdir()
            (story / 'broken.js').write_text('import { X } from "../../src/story/other.js";\n', encoding='utf-8')
            with self.assertRaises(production_player.PlayerBuildError):
                production_player._rewrite_story_list_imports(story, root)


class SongsPagePatchTests(unittest.TestCase):
    def _base_songs_text(self) -> str:
        if REAL_UPSTREAM_SONGS_JS.is_file():
            return REAL_UPSTREAM_SONGS_JS.read_text(encoding="utf-8")
        return synthetic_songs_js().decode("utf-8")

    def test_patch_succeeds_on_real_structure_and_fails_closed_on_missing_or_duplicate_anchors(self):
        anchors = (
            production_player._SONGS_SITE_ANCHOR,
            production_player._SONGS_APP_ANCHOR,
            production_player._SONGS_BOOT_ANCHOR,
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "songs.js"
            for label, base in (("real", self._base_songs_text()), ("fixture", synthetic_songs_js().decode("utf-8"))):
                path.write_bytes(base.encode("utf-8"))
                patched = production_player._patch_songs_page(path)
                self.assertEqual(patched, path.read_text(encoding="utf-8"))
                self.assertIn('function decodeMusicFactsView(facts, master, build, site)', patched)
                self.assertIn('load("build.json", true)', patched)
                self.assertIn('../music/zh-cn/', patched)
                self.assertNotIn(production_player._SONGS_SITE_ANCHOR, patched)
                self.assertEqual(len(companions._SONG_FILES), 10)
                self.assertIn("songs/songs.js", companions._SONG_FILES)

                # Re-patching an already patched file must fail closed (anchors consumed).
                with self.assertRaises(production_player.PlayerBuildError, msg=f"{label} double patch"):
                    production_player._patch_songs_page(path)

            base = self._base_songs_text()
            for i, anchor in enumerate(anchors):
                with self.subTest(anchor=i, kind="missing"):
                    path.write_bytes(base.replace(anchor, "/* removed anchor */", 1).encode("utf-8"))
                    with self.assertRaises(production_player.PlayerBuildError):
                        production_player._patch_songs_page(path)
                with self.subTest(anchor=i, kind="duplicate"):
                    path.write_bytes(base.replace(anchor, f"{anchor}\n{anchor}", 1).encode("utf-8"))
                    with self.assertRaises(production_player.PlayerBuildError):
                        production_player._patch_songs_page(path)
            with self.assertRaises(production_player.PlayerBuildError):
                production_player._patch_songs_page(Path(temp) / "does-not-exist.js")

    def test_songs_site_patch_matches_versions_and_current_deploy_paths(self):
        import re
        match = re.search(r"\(/(.*?)/\.test\(location\.pathname\)", production_player._SONGS_SITE_PATCH)
        self.assertIsNotNone(match)
        pattern = re.compile(match.group(1).replace("\\/", "/"))
        for path in (
            "/versions/deadbeef/songs/",
            "/versions/deadbeef/songs/songs.js",
            "/moenotes-assets/current/songs/",
            "/moenotes-assets/current/songs/songs.js",
            "/current/songs/",
        ):
            with self.subTest(path=path):
                self.assertIsNotNone(pattern.search(path))
        for path in ("/songs/", "/songs/songs.js", "/current/songs-other/", "/currentmusic/songs/"):
            with self.subTest(path=path):
                self.assertIsNone(pattern.search(path))

    def test_companions_song_closure_and_url_policy_pass_on_patched_real_songs_js(self):
        self.assertTrue(REAL_UPSTREAM_SONGS_JS.is_file(), "Real upstream songs.js fixture is required")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            songs_tree(root, player_commit="a" * 40)
            (root / "songs/songs.js").write_bytes(REAL_UPSTREAM_SONGS_JS.read_bytes())
            names_before = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
            production_player._patch_songs_page(root / "songs/songs.js")
            names_after = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
            self.assertEqual(names_before, names_after)  # zero new files in songs/
            self.assertEqual({n for n in names_after if n.startswith("songs/")}, companions._SONG_FILES)

            data = (root / "songs/songs.js").read_bytes()
            companions._reject_external_urls(data, "songs/songs.js")
            hashes, metadata = companions.verify(root)
            self.assertEqual(metadata["songs"]["player_commit"], "a" * 40)
            self.assertEqual({n for n in hashes if n.startswith("songs/")}, companions._SONG_FILES)

    def test_copy_player_pages_applies_songs_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, output = base / "player", base / "out"
            commit = "c" * 40
            (source / "examples/songs").mkdir(parents=True)
            (source / "examples/songs/songs.js").write_bytes(REAL_UPSTREAM_SONGS_JS.read_bytes())
            (source / "examples/songs/index.html").write_bytes(b"songs")
            (source / "examples/live2d").mkdir(parents=True)
            (source / "examples/live2d/index.html").write_bytes(b"live2d")
            for bundle in companions._PLAYER_BUNDLES:
                (source / "dist").mkdir(exist_ok=True)
                (source / f"dist/{bundle}").write_bytes(bundle.encode())
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
                production_player._copy_player_pages(output, source, commit, skip_stories=True)
            self.assertIn("decodeMusicFactsView", (output / "songs/songs.js").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("node") or shutil.which("bun"), "Requires node or bun to execute songs.js decoder")
    def test_js_decoder_matches_ts_assembly_and_static_page_helpers(self):
        from updater.music_compact import build_music_facts, build_music_master, compute_range_judged

        if (REAL_SAMPLE_ROOT / "music-data.json").is_file():
            raw = (REAL_SAMPLE_ROOT / "music-data.json").read_bytes()
            doc = json.loads(raw)
            decks = sorted((REAL_SAMPLE_ROOT / "replay").glob("*/deck-data.json"))
            records = json.loads(decks[0].read_bytes())["charts"]
            deck_ranges = {c["scoreId"]: c["deck"]["ranges"] for s in doc["songs"] for c in s["charts"]}
            rj = compute_range_judged(records, deck_ranges)
        else:
            from tests.test_music_compact import synthetic_doc
            doc = synthetic_doc()
            raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            rj = None

        facts_raw = build_music_facts(doc, rj)
        master_raw = build_music_master(doc)
        prov = doc.get("provenance") or {}
        build_doc = {
            "format": "moenotes.music-data-build/1", "file": "music-data.json",
            "provenance": {
                "region": prov.get("region", "tw"),
                "client": prov.get("client"),
                "masterVersion": (prov.get("master") or {}).get("version", "mv-test"),
                "deckCommit": (prov.get("deck") or {}).get("commit", "dc-test"),
            },
        }
        if doc.get("replay"):
            build_doc["replay"] = doc["replay"]

        js_runtime = shutil.which("node") or shutil.which("bun")
        bun_runtime = shutil.which("bun")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "facts.json").write_bytes(facts_raw)
            (root / "master.json").write_bytes(master_raw)
            (root / "build.json").write_text(json.dumps(build_doc, ensure_ascii=False), encoding="utf-8")

            songs_path = root / "songs.js"
            songs_path.write_bytes(REAL_UPSTREAM_SONGS_JS.read_bytes() if REAL_UPSTREAM_SONGS_JS.is_file() else synthetic_songs_js())
            production_player._patch_songs_page(songs_path)
            patched_text = songs_path.read_text(encoding="utf-8")
            begin = patched_text.index("// moenotes:begin decodeMusicFactsView")
            end = patched_text.index("// moenotes:end decodeMusicFactsView")
            fn_block = patched_text[begin:end]
            (root / "decoder.js.txt").write_text(fn_block, encoding="utf-8")

            example_dir = REAL_UPSTREAM_SONGS_JS.parent.as_posix()
            node_script = root / "run_decoder.mjs"
            node_script.write_text(r'''
import fs from "node:fs";
import { pathToFileURL } from "node:url";
const [rootDir, exampleDir] = process.argv.slice(2);
const fnSrc = fs.readFileSync(`${rootDir}/decoder.js.txt`, "utf8");
const decodeMusicFactsView = new Function(`${fnSrc}\nreturn decodeMusicFactsView;`)();
const facts = JSON.parse(fs.readFileSync(`${rootDir}/facts.json`, "utf8"));
const master = JSON.parse(fs.readFileSync(`${rootDir}/master.json`, "utf8"));
const build = JSON.parse(fs.readFileSync(`${rootDir}/build.json`, "utf8"));
const site = new URL("https://cdn.invalid/music/zh-cn/");
const view = decodeMusicFactsView(facts, master, build, site);
const viewNoReplay = decodeMusicFactsView(facts, master, { ...build, replay: null }, site);

const patched = fs.readFileSync(`${rootDir}/songs.js`, "utf8");
const siteLine = patched.split("\n").find((l) => l.startsWith("const site ="));
const evalSite = (href, pathname, search) => {
  const location = { href: href + search, pathname };
  const q = new URLSearchParams(search);
  return new Function("location", "q", siteLine + "\nreturn site.href;")(location, q);
};
const siteChecks = {
  versionsDefault: evalSite("https://cdn.invalid/versions/deadbeef/songs/", "/versions/deadbeef/songs/", ""),
  currentDefault: evalSite("https://cdn.invalid/moenotes-assets/current/songs/", "/moenotes-assets/current/songs/", ""),
  nonVersionsDefault: evalSite("https://cdn.invalid/songs/", "/songs/", ""),
  explicitQuery: evalSite("https://cdn.invalid/versions/deadbeef/songs/", "/versions/deadbeef/songs/", "?site=https://cdn.invalid/custom-root/"),
};

let helpers = null;
if (exampleDir && fs.existsSync(`${exampleDir}/catalog.js`) && fs.existsSync(`${exampleDir}/ranking.js`)) {
  const catalog = await import(pathToFileURL(`${exampleDir}/catalog.js`).href);
  const ranking = await import(pathToFileURL(`${exampleDir}/ranking.js`).href);
  const rows = catalog.chartRows(view);
  const has = ranking.scenarioData(view);
  helpers = {
    rowCount: rows.length,
    nonNullBaseCount: rows.filter((r) => r.base !== null).length,
    has,
    kind: ranking.plainKind(view),
    power: ranking.modelPower(view),
    aptitudeShapesCount: ranking.aptitudeShapes(view).size,
  };
}
fs.writeFileSync(`${rootDir}/js_out.json`, JSON.stringify({ view, viewNoReplay, siteChecks, helpers }));
''', encoding="utf-8")
            subprocess.run([js_runtime, str(node_script), str(root), example_dir], check=True, timeout=90)
            js_out = json.loads((root / "js_out.json").read_text(encoding="utf-8"))

            self.assertEqual(js_out["view"]["format"], "nnnotes.music-data/2")
            self.assertEqual(js_out["view"]["languages"], ["ja", "en", "zh-Hant", "zh-Hans", "ko"])
            self.assertNotIn("replay", js_out["viewNoReplay"])
            self.assertEqual(js_out["siteChecks"], {
                "versionsDefault": "https://cdn.invalid/versions/deadbeef/music/zh-cn/",
                "currentDefault": "https://cdn.invalid/moenotes-assets/current/music/zh-cn/",
                "nonVersionsDefault": "https://cdn.invalid/music-data/",
                "explicitQuery": "https://cdn.invalid/custom-root/",
            })

            # Legacy fields match original music-data.json where preserved.
            legacy_by_id = {s["id"]: s for s in doc["songs"]}
            for s in js_out["view"]["songs"]:
                ls = legacy_by_id[s["id"]]
                self.assertEqual(s["title"], ls.get("title"))
                self.assertEqual(s["scoreRanks"], ls.get("scoreRanks") or [])
                self.assertEqual(s["bandIds"], ls["bandIds"])
                self.assertEqual([(c["scoreId"], c["difficulty"]) for c in s["charts"]],
                                 [(c["scoreId"], c["difficulty"]) for c in ls["charts"]])

            if js_out["helpers"] is not None:
                helpers = js_out["helpers"]
                self.assertEqual(helpers["rowCount"], sum(len(s["charts"]) for s in doc["songs"]))
                self.assertEqual(helpers["kind"], json.loads(facts_raw)["plainKind"])
                self.assertEqual(helpers["power"], json.loads(facts_raw)["power"])
                self.assertFalse(helpers["has"]["aptitude"])
                self.assertEqual(helpers["aptitudeShapesCount"], 0)
                if (REAL_SAMPLE_ROOT / "music-data.json").is_file():
                    self.assertEqual(helpers["rowCount"], 404)
                    self.assertTrue(helpers["has"]["free"] and helpers["has"]["ranks"] and helpers["has"]["just"])

            # Cross-check against TS assembleMusicDataFromFacts with Bun on the exact same wire JSON.
            if bun_runtime and MOENOTES_FACTS_ADAPTER.is_file():
                ts_script = root / "run_ts.ts"
                ts_script.write_text(
                    "import { readFileSync, writeFileSync } from 'node:fs';\n"
                    f"import {{ assembleMusicDataFromFacts, parseMusicFacts, parseMusicMaster }} from {json.dumps(MOENOTES_FACTS_ADAPTER.as_posix())};\n"
                    "const [rootDir] = process.argv.slice(2);\n"
                    "const facts = parseMusicFacts(JSON.parse(readFileSync(`${rootDir}/facts.json`, 'utf8')));\n"
                    "const master = parseMusicMaster(JSON.parse(readFileSync(`${rootDir}/master.json`, 'utf8')));\n"
                    "const b = JSON.parse(readFileSync(`${rootDir}/build.json`, 'utf8'));\n"
                    "const buildUrl = 'https://cdn.invalid/music/zh-cn/build.json';\n"
                    "const view = assembleMusicDataFromFacts(facts, master, { buildUrl, ...(b.replay ? { replay: b.replay } : {}), provenance: b.provenance });\n"
                    "const viewNoReplay = assembleMusicDataFromFacts(facts, master, { buildUrl, provenance: b.provenance }, 'no-replay-test');\n"
                    "writeFileSync(`${rootDir}/ts_out.json`, JSON.stringify({ view, viewNoReplay }));\n",
                    encoding="utf-8",
                )
                subprocess.run([bun_runtime, str(ts_script), str(root)], check=True, timeout=90)
                ts_out = json.loads((root / "ts_out.json").read_text(encoding="utf-8"))

                js_view = {k: v for k, v in js_out["view"].items() if k != "format"}
                ts_view = {k: v for k, v in ts_out["view"].items() if k != "format"}
                self.assertEqual(ts_out["view"]["format"], "moenotes.music-facts/1")
                self.assertEqual(js_view, ts_view)  # deep equality of all assembled fields across JS and TS decoders

                js_nr = {k: v for k, v in js_out["viewNoReplay"].items() if k != "format"}
                ts_nr = {k: v for k, v in ts_out["viewNoReplay"].items() if k != "format"}
                self.assertEqual(js_nr, ts_nr)


if __name__ == "__main__":
    unittest.main()
