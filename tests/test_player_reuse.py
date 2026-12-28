"""Tests for metadata-only player restore and fingerprint-based player reuse."""
import argparse
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy import remote
from tests.test_companions import recognition_tree, synthetic_pins
from tests.test_music_site import LANGUAGE, snapshot
from tests.test_production_player import synthetic_songs_js
from tests.test_site import SiteTests
from updater import companions, player_site, production_player, release, site
from updater.pipeline import SOURCES
from updater.publication import ROOT, IntegrityError, Publication, digest, encode, version_key
from updater.scores import ScorePublication
from updater.storage import LocalStore

COMMIT = "a" * 40
ASSEMBLY = "b" * 64
APK_INTL = digest(b"synthetic-intl-apk")
APK_JP = digest(b"synthetic-jp-apk")
CATALOG = [(region, locale, "r1", f"snap-{language}")
           for language, (region, locale) in SOURCES.items()]


def write(root: Path, relative: str, data: bytes):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def write_mutable(store: LocalStore, key: str, data: bytes):
    existing = store.read(key)
    store.write(key, data, existing[1] if existing else None)


def make_player_template(base: Path) -> Path:
    holder = SimpleNamespace(output=base / "dummy-site")
    folder, _ = SiteTests.player(holder)
    lock = folder / ".storage.lock"
    if lock.exists():
        lock.unlink()
    return folder


def add_apk(root: Path, package: str, apk_sha: str):
    root.mkdir(parents=True, exist_ok=True)
    apk_doc = dict(
        format=1,
        apk=dict(sha256=apk_sha, bytes=2048, unityVersion="6000.3"),
        scripts=dict(file="shared.assets", classes=[[1, "Assembly", "Game", "Example"]]),
        resources={},
        shaders=[],
    )
    source_doc = dict(
        format=1, package=package, versionCode=1, versionName="fixture",
        baseSha256=apk_sha, baseBytes=2048, playSha256=apk_sha,
        manifestSha256=digest(b"play-manifest"),
    )
    (root / "apk.json").write_text(json.dumps(apk_doc, sort_keys=True), encoding="utf-8")
    (root / "source.json").write_text(json.dumps(source_doc, sort_keys=True), encoding="utf-8")


def make_apk_data(base: Path) -> Path:
    root = base / "apk-data"
    add_apk(root, "com.example.intl", APK_INTL)
    add_apk(root / "jp", "com.example.jp", APK_JP)
    return root


def make_master(base: Path) -> Path:
    root = base / "master"
    root.mkdir()
    regions = {}
    for slug in ("hk-tw-mo", "en", "kr", "jp"):
        folder = root / slug
        folder.mkdir()
        regions[slug] = {"version": "v1", "data_path": slug}
        write(folder, "MasterManifest.json", json.dumps({"files": [{"name": "MasterLiveMusic.json", "hash": "c" * 64}]}).encode())
        write(folder, "MasterLiveMusic.json", b'{"rows":[]}')
        write(folder, "MasterMemberCard.json", b'{"rows":[]}')
    write(root, "current_version.json", json.dumps({"schema_version": 1, "regions": regions}).encode())
    return root


def make_player_source(base: Path) -> Path:
    root = base / "player-source"
    write(root, "examples/live2d/index.html", b"live2d")
    for name in sorted(companions._SONG_FILES):
        data = synthetic_songs_js() if name == "songs/songs.js" else f"// {name}\n".encode()
        write(root, name.replace("songs/", "examples/songs/", 1), data)
    for bundle in companions._PLAYER_BUNDLES:
        write(root, f"dist/{bundle}", bundle.encode())
    return root


def set_catalog(store: LocalStore, snaps=None):
    snaps = snaps or {language: f"snap-{language}" for language in SOURCES}
    languages = {}
    for language, (region, locale) in SOURCES.items():
        languages[language] = {"source": dict(region=region, locale=locale, resource_version="r1",
                                              snapshot=snaps[language])}
    data = encode({"format": "moenotes.scores/1", "languages": languages})
    revision = digest(data)
    key = version_key(revision, "scores")
    if store.read(key) is None:
        store.write(key, data)
    write_mutable(store, "published/scores/current.json", encode({"revision": revision}))


def set_root(store: LocalStore, collections) -> str:
    data = encode({"format": "moenotes.root/1", "collections": collections})
    revision = digest(data)
    if store.read(version_key(revision, "root")) is None:
        store.write(version_key(revision, "root"), data)
    existing = store.read(ROOT)
    store.write(ROOT, encode({"revision": revision, "generation": 1}), existing[1] if existing else None)
    return revision


class FakePlayerSource:
    def __init__(self, template: Path):
        self.template = template
        self.calls = 0
        self.story_calls = []

    def build_stories(self, *, story_ids=None, story_skip_ids=None, story_batch_limit=None):
        self.story_calls.append(dict(story_ids=story_ids, story_skip_ids=story_skip_ids,
                                     story_batch_limit=story_batch_limit))
        return dict(path=None, story_count=0, story_models=0, story_ids=[], story_deferred=[])

    def build_player(self, *, skip_stories=False):
        self.calls += 1
        output = self.template.parent / f"build-output-{self.calls}"
        if output.exists():
            shutil.rmtree(output)
        shutil.copytree(self.template, output)
        return dict(path=str(output), charts=1, models=1, apk_sha256=APK_INTL,
                    jp_apk_sha256=APK_JP, story_count=0, story_models=0)


class PlayerPlanProtocolTests(unittest.TestCase):
    def setUp(self):
        from updater.__main__ import PlayerPlanSource, SOURCES
        from unittest.mock import Mock
        self.source = Mock()
        self.snapshots = [(r, loc, "version", "snapshot") for r, loc in SOURCES.values()]
        self.source.plan_scores.side_effect = lambda r, loc: {"source": {
            "region": r, "locale": loc, "resource_version": "version", "snapshot": "snapshot", "metadata_region": r}}
        self.source.finish.return_value = {"stable": [r for r, _ in SOURCES.values()]}
        self.wrapper = PlayerPlanSource(self.source, self.snapshots)

    def test_cold_player_pins_once_before_build_and_checks_finish(self):
        from updater.pipeline import ConflictDuringBuild
        self.source.build_player.side_effect = lambda **kw: self.assertEqual(self.source.plan_scores.call_count, 5)
        self.wrapper.build_player(skip_stories=True)
        self.wrapper.build_stories(story_ids=[1])
        self.assertEqual(self.source.plan_scores.call_count, 5)
        self.wrapper.finish()
        self.source.finish.return_value = {"stable": []}
        with self.assertRaisesRegex(ConflictDuringBuild, "during assembly"):
            self.wrapper.finish()

    def test_missing_scope_and_changed_snapshot_stop_before_build(self):
        from updater.__main__ import PlayerPlanSource, IntegrityError, ConflictDuringBuild
        with self.assertRaises(IntegrityError):
            PlayerPlanSource(self.source, self.snapshots[:-1]).build_player()
        self.source.plan_scores.assert_not_called()
        self.source.plan_scores.side_effect = None
        self.source.plan_scores.return_value = {"source": {"snapshot": "changed"}}
        with self.assertRaisesRegex(ConflictDuringBuild, "before assembly"):
            self.wrapper.build_player()
        self.source.build_player.assert_not_called()

    def test_reused_player_has_no_plan_or_extract_requests(self):
        self.wrapper.finish()
        self.source.plan_scores.assert_not_called()
        self.source.build_player.assert_not_called()


class PlayerMetadataRestoreTests(unittest.TestCase):
    def make_player(self, base: Path):
        return SiteTests.player(SimpleNamespace(output=base / "site"))

    def test_metadata_restore_skips_blobs_and_rejects_corruption(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder, _ = self.make_player(base)
        store = LocalStore(base / "store")
        files, counts = player_site.verify(folder)
        revision = player_site.stage(store, folder)
        self.assertEqual(player_site.restore(store, revision, verify_blobs=False), (files, counts))
        shutil.rmtree(base / "store" / "store" / "player")
        self.assertEqual(player_site.restore(store, revision, verify_blobs=False), (files, counts))
        with self.assertRaises(IntegrityError):
            player_site.restore(store, revision)

        version_path = base / "store" / version_key(revision, "player")
        original = version_path.read_bytes()
        version_path.write_bytes(original + b" ")
        with self.assertRaises(IntegrityError):
            player_site.restore(store, revision, verify_blobs=False)
        version_path.write_bytes(original)

        for bad_files, bad_counts in (
            ({"../escape": "a" * 64}, {"charts": 1}),
            ({"charts.json": "not-a-sha256"}, {"charts": 1}),
            ({"charts.json": "a" * 64}, {"charts": -1}),
            ({"charts.json": "a" * 64}, {"charts": True}),
            ({"charts.json": "a" * 64}, {"unknown": 1}),
        ):
            data = encode({"format": player_site.FORMAT, "files": bad_files, "counts": bad_counts})
            revision2 = digest(data)
            store.write(version_key(revision2, "player"), data)
            with self.subTest(files=bad_files, counts=bad_counts), self.assertRaises(IntegrityError):
                player_site.restore(store, revision2, verify_blobs=False)


class ProductionPlayerReuseTests(unittest.TestCase):
    def setup_environment(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = LocalStore(base / "store")
        template = make_player_template(base)
        apk_data = make_apk_data(base)
        master = make_master(base)
        player_source = make_player_source(base)
        source = FakePlayerSource(template)
        set_catalog(store)
        return base, store, template, apk_data, master, player_source, source

    def build(self, source, store, apk_data, player_source, master, **options):
        commit = options.pop("player_commit", COMMIT)
        with patch("subprocess.run", return_value=SimpleNamespace(stdout=commit)):
            return production_player.build(
                source, store, apk_data, player_source, commit, skip_stories=True,
                assembly_sha256=options.pop("assembly_sha256", ASSEMBLY),
                master_root=master, **options)

    def test_version_bound_receipt_survives_interrupted_pointer_and_archive(self):
        from deploy import store_cache
        base, store, _, apk, master, player_src, source = self.setup_environment()
        first = self.build(source, store, apk, player_src, master)
        set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                         "player": first["revision"], "companions": first["companions_revision"]})
        state = production_player._read_fingerprint_state(store)
        other = dict(state, player_revision="f" * 64)
        production_player._write_fingerprint_state(store, other)
        arc = base / "archive.tar.gz"
        sha, size = store_cache._build_state_archive(base / "store", arc)
        shutil.rmtree(base / "store" / "state")
        store_cache._unpack_state_archive(base / "store", arc, sha, size)
        self.assertTrue(self.build(source, store, apk, player_src, master)["player_reused"])
        self.assertEqual(source.calls, 1)
        key = production_player._player_receipt_key(first["revision"], state["inputs_sha256"])
        self.assertIsNone(production_player._read_fingerprint_state(store, revision=first["revision"], inputs="e" * 64))
        (base / "store" / key).write_bytes(b"{}")
        self.assertFalse(self.build(source, store, apk, player_src, master)["player_reused"])
        self.assertEqual(source.calls, 2)

    def test_component_diagnostics_are_optional_and_do_not_invalidate_legacy_state(self):
        import io
        from contextlib import redirect_stderr
        base, store, _, apk, master, player_src, source = self.setup_environment()
        first = self.build(source, store, apk, player_src, master)
        set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                         "player": first["revision"], "companions": first["companions_revision"]})
        state_path = base / "store" / production_player.FINGERPRINT_STATE_KEY
        state = json.loads(state_path.read_bytes())
        self.assertIn("assembly_sha256", state["component_sha256"])
        with redirect_stderr(io.StringIO()) as output:
            self.assertTrue(self.build(source, store, apk, player_src, master)["player_reused"])
        self.assertIn("full_input_changes=none", output.getvalue())
        self.assertIn("reuse=hit index=verified counts=verified", output.getvalue())
        state.pop("component_sha256")
        state_path.write_text(json.dumps(state))
        with redirect_stderr(io.StringIO()) as output:
            self.assertTrue(self.build(source, store, apk, player_src, master)["player_reused"])
        self.assertIn("full_input_changes=unknown", output.getvalue())
        self.assertEqual(source.calls, 1)

    def test_fingerprint_reuses_verified_player_and_rebuilds_on_any_input_change(self):
        base, store, template, apk_data, master, player_source, source = self.setup_environment()
        first = self.build(source, store, apk_data, player_source, master)
        self.assertFalse(first["player_reused"])
        self.assertEqual(source.calls, 1)
        state = json.loads((base / "store" / production_player.FINGERPRINT_STATE_KEY).read_bytes())
        self.assertEqual(state["format"], "moenotes.player-fingerprint/1")
        self.assertEqual(state["player_revision"], first["revision"])
        self.assertTrue(state["skip_stories"])
        self.assertEqual(state["counts"], dict(charts=1, models=1, apk_data=4))
        set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                         "player": first["revision"], "companions": first["companions_revision"]})

        second = self.build(source, store, apk_data, player_source, master)
        self.assertTrue(second["player_reused"])
        self.assertEqual(source.calls, 1)
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(second["companions_revision"], first["companions_revision"])

        # Changed songs and recognition recompute companions while still skipping the C# build.
        recognition1 = base / "recognition-1"
        pins, _ = recognition_tree(recognition1)
        recognition2 = base / "recognition-2"
        recognition_tree(recognition2, mutate=lambda bundle: bundle.__setitem__("inputsSha256", digest(b"changed")))
        songs_file = player_source / "examples/songs/index.html"
        with synthetic_pins(pins):
            third = self.build(source, store, apk_data, player_source, master,
                               extra_companions=[recognition1])
        set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                         "player": third["revision"], "companions": third["companions_revision"]})
        songs_file.write_bytes(b"// changed songs page\n")
        with synthetic_pins(pins):
            fourth = self.build(source, store, apk_data, player_source, master,
                                extra_companions=[recognition2])
        self.assertTrue(fourth["player_reused"])
        self.assertEqual(source.calls, 1)
        self.assertEqual(fourth["revision"], first["revision"])
        self.assertNotEqual(fourth["companions_revision"], third["companions_revision"])
        with synthetic_pins(pins):
            restored_files, _ = companions.restore(store, fourth["companions_revision"])
        self.assertEqual(restored_files["songs/index.html"], digest(b"// changed songs page\n"))
        self.assertEqual(restored_files["recognition/current.json"],
                         digest((recognition2 / "recognition/current.json").read_bytes()))

    def test_mutations_force_full_rebuild(self):
        cases = ("master", "apk", "catalog", "assembly", "force")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                store = LocalStore(base / "store")
                template = make_player_template(base)
                apk_data = make_apk_data(base)
                master = make_master(base)
                player_source = make_player_source(base)
                source = FakePlayerSource(template)
                set_catalog(store)
                first = self.build(source, store, apk_data, player_source, master)
                set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                                 "player": first["revision"], "companions": first["companions_revision"]})
                self.assertEqual(source.calls, 1)
                options = {}
                if case == "master":
                    write(master / "hk-tw-mo", "MasterLiveMusic.json", b'{"rows": []}')
                elif case == "apk":
                    path = apk_data / "apk.json"
                    path.write_bytes(path.read_bytes() + b"\n")
                elif case == "catalog":
                    set_catalog(store, {language: (f"new-{language}" if language == "ja-jp" else f"snap-{language}")
                                        for language in SOURCES})
                elif case == "assembly":
                    options["assembly_sha256"] = "d" * 64
                elif case == "force":
                    options["force_rebuild"] = True
                second = self.build(source, store, apk_data, player_source, master, **options)
                self.assertFalse(second["player_reused"])
                self.assertEqual(source.calls, 2)

    def test_story_mode_reuses_base_player_decoupled_from_story_tables_and_assembly(self):
        base, store, template, apk_data, master, player_source, source = self.setup_environment()
        first = self.build(source, store, apk_data, player_source, master)
        self.assertFalse(first["player_reused"])
        self.assertEqual(source.calls, 1)
        state = json.loads((base / "store" / production_player.FINGERPRINT_STATE_KEY).read_bytes())
        self.assertIn("base_inputs_sha256", state)
        base_hash = state["base_inputs_sha256"]
        set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                         "player": first["revision"], "companions": first["companions_revision"]})

        def pin(result):
            set_root(store, {"jackets": "0" * 64, "scores": "1" * 64,
                             "player": result["revision"], "companions": result["companions_revision"]})

        # Legacy state without base_inputs_sha256 falls back to full inputs_sha256 when inputs are unchanged.
        state_path = base / "store" / production_player.FINGERPRINT_STATE_KEY
        legacy = dict(state)
        legacy.pop("base_inputs_sha256")
        write_mutable(store, production_player.FINGERPRINT_STATE_KEY, encode(legacy))
        legacy_reuse = self.build(source, store, apk_data, player_source, master, story_batch_limit=5)
        self.assertTrue(legacy_reuse["player_reused"])
        self.assertEqual(source.calls, 1)
        write_mutable(store, production_player.FINGERPRINT_STATE_KEY, encode(state))

        # Story-only master changes and assembly (C# Story code) changes do not invalidate base charts/models.
        write(master / "hk-tw-mo", "MasterAdv.json", b'{"rows":[{"id":1}]}')
        write(master / "hk-tw-mo", "MasterAdvChat.json", b'{"rows":[{"id":2}]}')
        write(master / "hk-tw-mo", "MasterManifest.json", b'{"files":[],"storyRevision":2}')
        second = self.build(source, store, apk_data, player_source, master,
                            assembly_sha256="c" * 64, story_batch_limit=5)
        self.assertTrue(second["player_reused"])
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(source.calls, 1)
        self.assertEqual(len(source.story_calls), 2)

        pin(second)
        third = self.build(source, store, apk_data, player_source, master,
                           assembly_sha256="e" * 64, story_ids=[1001])
        self.assertTrue(third["player_reused"])
        self.assertEqual(source.calls, 1)
        self.assertEqual(len(source.story_calls), 3)
        pin(third)

        # Non-story master changes invalidate base_inputs_sha256 and trigger source.build_player again.
        write(master / "hk-tw-mo", "MasterLiveMusic.json", b'{"rows":[{"_id":7}]}')
        rebuilt_master = self.build(source, store, apk_data, player_source, master, story_batch_limit=5)
        self.assertFalse(rebuilt_master["player_reused"])
        self.assertEqual(source.calls, 2)
        new_state = json.loads(state_path.read_bytes())
        self.assertNotEqual(base_hash, new_state["base_inputs_sha256"])
        pin(rebuilt_master)

        # APK data change triggers base rebuild.
        (apk_data / "apk.json").write_bytes((apk_data / "apk.json").read_bytes() + b"\n")
        rebuilt_apk = self.build(source, store, apk_data, player_source, master, story_batch_limit=5)
        self.assertFalse(rebuilt_apk["player_reused"])
        self.assertEqual(source.calls, 3)
        pin(rebuilt_apk)

        # Player checkout commit change triggers base rebuild.
        rebuilt_commit = self.build(source, store, apk_data, player_source, master,
                                    story_batch_limit=5, player_commit="f" * 40)
        self.assertFalse(rebuilt_commit["player_reused"])
        self.assertEqual(source.calls, 4)

    def test_metadata_reuse_full_release_site_and_publish_delta_chain(self):
        base, store, template, apk_data, master, player_source, source = self.setup_environment()
        store_root = base / "store"
        scores, jackets = snapshot(store)
        for publication_class, service in ((ScorePublication, scores), (Publication, jackets)):
            publication = publication_class(store)
            publication.activate(publication.stage({LANGUAGE: service}))
        first = self.build(source, store, apk_data, player_source, master, catalog_snapshots=CATALOG)
        self.assertFalse(first["player_reused"])
        release.publish(store, player_revision=first["revision"],
                        companions_revision=first["companions_revision"], verify_blobs=False)

        # Simulate a metadata-only runner: player blobs are not present locally.
        server = base / "server"
        store_cache = server / "store-cache"
        shutil.copytree(store_root / "store", store_cache / "store")
        shutil.rmtree(store_root / "store" / "player")
        self.assertFalse((store_root / "store" / "player").exists())

        second = self.build(source, store, apk_data, player_source, master, catalog_snapshots=CATALOG)
        self.assertTrue(second["player_reused"])
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(source.calls, 1)
        release.publish(store, player_revision=second["revision"],
                        companions_revision=second["companions_revision"], verify_blobs=False)
        delta = base / "delta"
        marker = site.publish(store_root, delta, link_manifest=True)
        self.assertTrue((delta / marker["siteRoot"] / "index.json").is_file())
        links = json.loads((delta / site.LINKS_FILE).read_bytes())["links"]
        player_links = {target for target in links.values() if target.startswith("store/player/")}
        self.assertGreater(len(player_links), 0)

        staging_id = digest((delta / site.LINKS_FILE).read_bytes() + (delta / "build.json").read_bytes())[:32]
        staging = server / "incoming" / staging_id
        shutil.copytree(delta, staging)
        result = remote.publish_delta(argparse.Namespace(
            command="publish-delta", revision=staging_id, root=server, store_cache=store_cache,
            source="test", keep=3, max_files=100_000, max_bytes=1 << 30,
            upload_owner=None, upload_group=None, serve_group=None))
        self.assertTrue(result["published"])
        target = next(iter(player_links))
        published_file = server / "current"
        published_file = published_file.joinpath(*next(name for name, value in links.items() if value == target).split("/")[2:])
        original = store_cache.joinpath(*target.split("/"))
        self.assertEqual(published_file.read_bytes(), original.read_bytes())
        self.assertEqual(published_file.stat().st_ino, original.stat().st_ino)


if __name__ == "__main__":
    unittest.main()
