import gzip
import io
import os
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import brotli
from nnnotes import musicdata, replaydata
from PIL import Image

from updater import music_site
from updater.publication import IntegrityError, Publication, digest, encode, object_key, version_key
from updater.replay import reference
from updater.scores import ScorePublication, document_task
from updater.storage import Conflict, LocalStore


LANGUAGE = "zh-tw"
JACKET = "Image/Jacket/cover"
SCORE = "Live/MusicScore/0001/0001_00"
JSON = "application/json"


def webp(color):
    output = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(output, format="WEBP")
    return output.getvalue()


def snapshot(store):
    pub = ScorePublication(store)
    origin = dict(region="tw", locale="zh-Hant", metadata_region="hk-tw-mo", catalog_sha256="a" * 64,
                  resource_version="r1", resource_hash=None, snapshot="b" * 64, probe="probe-1")
    texture = pub.blob(b"texture", "image/png")
    cover = dict(source=origin.copy(), fallback=False, asset=dict(texture=texture["sha256"], files={"cover.png": texture}),
                 music=dict(input=texture["sha256"], file=pub.blob(webp("red"), "image/webp")))
    jackets = dict(entries={JACKET: cover}, source=origin, failures={})
    model = dict(commit="c" * 40)
    master = dict(region="tw", metadata_region="hk-tw-mo", version="m1", resource_version="r1", resource_hash=None)
    hashes = {name: digest(name.encode()) for name in replaydata.LABEL_TABLES}
    provenance = dict(region="tw", client=dict(versionName="1"), exporter=dict(version="0.2.7"), deck=model,
                      catalog=dict(sha256=origin["catalog_sha256"], resourceVersion="r1"),
                      master=dict(version="m1", tables={k: dict(sha256=v) for k, v in hashes.items()}))
    score = pub.blob(b"{}", JSON)
    asset = dict(identity="e" * 64, files={"0001_00.json": score})
    fact = dict(scoreId=11, asset=dict(key=SCORE, sha256=score["sha256"]))
    stats = dict(identity="d" * 64, key=SCORE, input=score["sha256"], file=pub.blob(encode(fact), JSON))
    length = dict(lengthMs=90000, samples=None, sampleRate=None, durationMs=None)
    acb = dict(key="Cri/Sound/track", file=pub.blob(b"acb", "application/x-cri-acb"))
    bgm = dict(sheets=dict(track=acb), lengths=dict(track=dict(song=length)))
    recipe = dict(deck=dict(model=model), bgm=True, replay=dict(engines={}))
    scores = dict(source=dict(origin, client_version="1", master_version="m1", probe="probe-2"), master=master,
                  entries={SCORE: dict(asset=asset)}, facts={"11": stats}, bgm=bgm, recipe=recipe, failures={})
    row = dict(_id=1, _musicSoundID=3, _jacketAssetName="cover", _easyID=11)
    song = dict(id=1, jacket="cover", master=dict(MasterLiveMusic=row), bandIds=[], vocalCharacterIds=[],
                bestMusicTagIds=[], bgm=dict(soundId=3, cueSheet="track", cue="song", length=length),
                charts=[dict(fact, difficulty="easy", deck=dict.fromkeys(musicdata.DECK_CHART_KEYS))])
    doc = dict(format=musicdata.FORMAT, provenance=provenance, songs=[song], deck=dict(model=model),
               bands=[], characters=[], tags=[])
    labels = replaydata.labels({name: [] for name in hashes}, hashes, provenance)
    runtime = dict(doc, master=dict(table=[]), charts=[dict(fact, notes=dict(id=[1]))])
    files, _ = replaydata.bundle(runtime, label_source=labels)
    doc["replay"] = reference(files, 1)
    task = document_task(scores)
    scores["document"] = dict(task, identity=digest(encode(task)), file=pub.blob(encode(doc), JSON),
                              replay_files={name: pub.blob(data, JSON) for name, data in files.items()})
    return scores, jackets


class MusicSiteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "store"
        self.output = Path(temp.name) / "site"
        self.store = LocalStore(self.root)
        self.scores, self.jackets = snapshot(self.store)
        self.activate(ScorePublication, self.scores)
        self.activate(Publication, self.jackets)

    def activate(self, cls, scope, language=LANGUAGE):
        pub = cls(self.store)
        raw = encode(dict(format=pub.format, languages={language: scope}))
        revision = digest(raw)
        pub.immutable(version_key(revision, pub.collection), raw)
        pub.activate(revision)

    def publish(self):
        return music_site.publish(self.root, LANGUAGE, self.output)

    def change_cover(self):
        thumb = self.jackets["entries"][JACKET]["music"]
        thumb["file"] = Publication(self.store).blob(webp("blue"), "image/webp")
        self.activate(Publication, self.jackets)

    def test_sparse_validation_reuses_verified_dependencies_only(self):
        from updater import release
        from deploy import store_cache
        requests = []
        def restore(root, keys, group, *, public_urls=None):
            for key in keys:
                requests.append(key)
                (root / key).write_bytes(originals[key])
        def validate():
            scores, jackets = ScorePublication(self.store), Publication(self.store)
            release.validate(jackets, scores, verify_blobs=False)
            return music_site.site_music_bundle(scores, jackets, LANGUAGE, "b" * 64, verify_blobs=False)
        with patch.dict(os.environ, MOENOTES_LAZY_STORE="1", MOENOTES_LAZY_ROOT=str(self.root)), \
                patch.object(store_cache, "ensure_blobs", side_effect=restore):
            first = validate()
            self.assertEqual(requests, [])  # local generated inputs win
            originals = {path.relative_to(self.root).as_posix(): path.read_bytes()
                         for path in (self.root / "store").rglob("*") if path.is_file()}
            for key in originals:
                (self.root / key).unlink()
            self.assertEqual(validate(), first)
            self.assertEqual(requests, [])
            self.scores["source"]["probe"] = "new-display-value"
            self.activate(ScorePublication, self.scores)
            validate()
            self.assertEqual(requests, [])
            self.change_cover()
            validate()
            self.assertEqual(requests, [])  # replacement already produced on this runner
            for path in (self.root / "state/music-validation").glob("*.json"):
                path.write_bytes(b"bad")
            validate()
            record = self.scores["document"]
            # Sparse default trusts immutable covers and replay packages: only the legacy
            # document and fact bodies without embedded summary are fetched again.
            expected = [record["file"], self.scores["facts"]["11"]["file"]]
            self.assertEqual(set(requests), {object_key(ref) for ref in expected})
            self.assertEqual(len(requests), len(set(requests)))
            # Forced validation restores the full per-item body verification.
            requests.clear()
            originals.update({path.relative_to(self.root).as_posix(): path.read_bytes()
                              for path in (self.root / "store").rglob("*") if path.is_file()})
            for path in (self.root / "store").rglob("*"):
                if path.is_file():
                    path.unlink()
            with patch.dict(os.environ, MOENOTES_FORCE_VALIDATION="1"):
                validate()
            forced = [record["file"], self.scores["facts"]["11"]["file"],
                      *record["replay_files"].values(),
                      self.jackets["entries"][JACKET]["music"]["file"]]
            self.assertEqual(set(requests), {object_key(ref) for ref in forced})

    def test_score_restore_runtime_passes_published_deck_url(self):
        from updater import demand, scores as scores_module

        record = self.scores["document"]
        doc = json.loads(self.store.read(object_key(record["file"]))[0])
        self.assertEqual(scores_module._replay_sha(record), doc["replay"]["sha256"])
        deck_ref = Publication(self.store).blob(b'{"charts":[]}', "application/json")
        replay_sha = "a" * 64
        refs = [dict(sha256=c * 64, bytes=5, media_type=JSON) for c in "12"]
        scope = {
            "recipe": {"facts": {"stage": "test"}},
            "entries": {f"k{i}": {"asset": {"files": {"x.json": ref}}}
                        for i, ref in enumerate(refs)},
        }
        facts = {str(10 + i): {"asset": {"key": f"k{i}", "sha256": ref["sha256"]}}
                 for i, ref in enumerate(refs)}
        prior = {
            "recipe": {"facts": {"stage": "test"}},
            "facts": {"10": {"input": refs[0]["sha256"]}, "11": {"input": refs[1]["sha256"]}},
            "document": {"replay_files": {
                "deck-data.json": deck_ref,
                "manifest.json": {"sha256": replay_sha, "bytes": 1, "media_type": JSON},
            }},
        }

        store = self.store

        class FakePub:
            def __init__(self):
                self.store = store
                self.languages = {"ja-jp": prior}

            def load(self, ref):
                return self.store.read(object_key(ref))[0]

        updater = type("FakeUpdater", (), {"pub": FakePub(), "records": {}})()
        captured = []

        def fake_require_refs(pub, refs, group, *, public_urls=None):
            captured.append((group, list(refs), public_urls))

        with patch.object(demand, "require_refs", fake_require_refs):
            scores_module.ScoreUpdater._restore_runtime(updater, scope, facts)
        runtime = [item for item in captured if item[0] == "score-model-rebuild-runtime-records"]
        self.assertEqual(len(runtime), 1)
        self.assertEqual(runtime[0][2], {
            object_key(deck_ref): f"music/ja-jp/replay/{replay_sha}/deck-data.json"})

    def test_embedded_summary_validates_without_historical_reads(self):
        from deploy import store_cache
        record = self.scores["document"]
        doc = json.loads(self.store.read(object_key(record["file"]))[0])
        record["summary"] = dict(provenance=doc["provenance"], replay=doc["replay"],
                                 songs=len(doc["songs"]),
                                 jackets=sorted({song["jacket"] for song in doc["songs"]}))
        self.activate(ScorePublication, self.scores)
        originals = {path.relative_to(self.root).as_posix(): path.read_bytes()
                     for path in (self.root / "store").rglob("*") if path.is_file()}
        requests = []
        def restore(root, keys, group, *, public_urls=None):
            for key in keys:
                requests.append(key)
                (root / key).write_bytes(originals[key])
        def validate():
            scores, jackets = ScorePublication(self.store), Publication(self.store)
            return music_site.site_music_bundle(scores, jackets, LANGUAGE, "b" * 64, verify_blobs=False)
        with patch.dict(os.environ, MOENOTES_LAZY_STORE="1", MOENOTES_LAZY_ROOT=str(self.root)), \
                patch.object(store_cache, "ensure_blobs", side_effect=restore):
            for key in originals:
                (self.root / key).unlink()
            first = validate()
            self.assertEqual(requests, [])  # embedded summary needs no historical body at all
            self.assertEqual(first["marker"]["replay"], doc["replay"])
            # Legacy records without the summary still pull the document and facts.
            saved = record.pop("summary")
            self.activate(ScorePublication, self.scores)
            validate()
            self.assertEqual(set(requests), {object_key(record["file"]),
                                             object_key(self.scores["facts"]["11"]["file"])})
            record["summary"] = saved
            self.activate(ScorePublication, self.scores)
            # A malformed summary is rejected rather than silently trusted or bypassed.
            bad = deepcopy(saved)
            bad["songs"] = 0
            record["summary"] = bad
            self.activate(ScorePublication, self.scores)
            with self.assertRaisesRegex(IntegrityError, "summary"):
                validate()
            record["summary"] = saved
            self.activate(ScorePublication, self.scores)
            # Forced validation reloads and re-hashes every referenced body.
            requests.clear()
            for path in (self.root / "store").rglob("*"):
                if path.is_file():
                    path.unlink()
            with patch.dict(os.environ, MOENOTES_FORCE_VALIDATION="1"):
                validate()
            expected = [record["file"], self.scores["facts"]["11"]["file"],
                        *record["replay_files"].values(),
                        self.jackets["entries"][JACKET]["music"]["file"]]
            self.assertEqual(set(requests), {object_key(ref) for ref in expected})
            self.assertEqual(len(requests), len(set(requests)))

    def test_cli_and_compatible_site(self):
        command = [sys.executable, "-B", "-m", "updater.music_site", "--store", str(self.root),
                   "--language", LANGUAGE, "--output", str(self.output)]
        report = json.loads(subprocess.check_output(command))
        pointer = json.loads((self.output / "build.json").read_bytes())
        self.assertEqual(report, dict(pointer, published=True))
        root = self.output / pointer["siteRoot"]
        build = json.loads((root / "build.json").read_bytes())
        self.assertEqual(build["format"], "moenotes.music-data-build/1")
        self.assertEqual((build["songs"], build["charts"], build["jackets"]), (1, 1, 1))
        raw = (root / "music-data.json").read_bytes()
        self.assertEqual((digest(raw), len(raw)), (build["sha256"], build["bytes"]))
        self.assertEqual(raw, (self.output / pointer["file"]).read_bytes())
        self.assertEqual(raw, (self.output / pointer["archive"]).read_bytes())
        self.assertEqual(raw, (root / "archive" / "m1" / f"{digest(raw)}.json").read_bytes())
        self.assertEqual(raw, brotli.decompress((root / "music-data.json.br").read_bytes()))
        self.assertEqual(build["replay"], json.loads(raw)["replay"])
        manifest = root / build["replay"]["manifestUrl"]
        self.assertEqual(manifest, self.output / pointer["replay"]["manifestUrl"])
        self.assertEqual(digest(manifest.read_bytes()), build["replay"]["sha256"])
        for name, ref in self.scores["document"]["replay_files"].items():
            self.assertEqual((manifest.parent / name).read_bytes(), self.store.read(object_key(ref))[0])
        for path in root.rglob("*.json"):
            self.assertEqual(path.read_bytes(), gzip.decompress(path.with_suffix(".json.gz").read_bytes()))
        self.assertEqual((root / "jackets/cover.webp").read_bytes(), webp("red"))
        with patch.object(LocalStore, "write", side_effect=AssertionError("unexpected rewrite")):
            self.assertEqual(self.publish(), dict(pointer, published=False))

    def test_rejects_absent_locale_and_overlapping_store(self):
        self.activate(Publication, self.jackets, "zh-cn")
        with self.assertRaises(IntegrityError):
            self.publish()
        for path in (self.root, self.root / "site", self.root.parent):
            with self.assertRaises(ValueError):
                music_site.publish(self.root, LANGUAGE, path)
        self.assertFalse((self.output / "build.json").exists())

    def test_rejects_stale_or_inconsistent_sources(self):
        for field in ("catalog_sha256", "resource_version", "resource_hash", "locale", "region", "snapshot"):
            with self.subTest(field=field):
                scope = deepcopy(self.jackets)
                scope["source"][field] = scope["entries"][JACKET]["source"][field] = "different"
                self.activate(Publication, scope)
                with self.assertRaisesRegex(IntegrityError, "source"):
                    self.publish()
        for change in (dict(fallback=True), dict(previous_music={}), dict(source={}), dict(retained_from={})):
            with self.subTest(change=change):
                scope = deepcopy(self.jackets)
                scope["entries"][JACKET].update(change)
                self.activate(Publication, scope)
                with self.assertRaises(IntegrityError):
                    self.publish()
        self.activate(Publication, self.jackets)
        stale = deepcopy(self.scores)
        stale["entries"][SCORE]["retained_from"] = {}
        for scope in (stale, dict(self.scores, previous_document={}), dict(self.scores, failures={SCORE: {}})):
            self.activate(ScorePublication, scope)
            with self.assertRaises(IntegrityError):
                self.publish()
        self.assertFalse((self.output / "build.json").exists())

    def test_rejects_missing_and_damaged_dependencies(self):
        self.activate(Publication, dict(self.jackets, entries={}))
        with self.assertRaisesRegex(IntegrityError, "thumbnail"):
            self.publish()
        self.activate(Publication, self.jackets)
        record = self.scores["document"]
        for ref in (record["file"], *record["replay_files"].values(), self.scores["facts"]["11"]["file"],
                    self.jackets["entries"][JACKET]["music"]["file"], self.scores["bgm"]["sheets"]["track"]["file"]):
            path = self.root / object_key(ref)
            data = path.read_bytes()
            path.write_bytes(bytes(len(data)))
            with self.subTest(path=path), self.assertRaises(IntegrityError):
                self.publish()
            path.write_bytes(data)
        record["replay_files"].pop("snap-labels.json")
        self.activate(ScorePublication, self.scores)
        with self.assertRaises(IntegrityError):
            self.publish()
        self.assertFalse((self.output / "build.json").exists())

    def test_rejects_changed_song_references_even_with_a_valid_blob_hash(self):
        record = self.scores["document"]
        pub = ScorePublication(self.store)
        doc = json.loads(pub.load(record["file"]))
        for change in (dict(jacket="../cover"), dict(bandIds=[9]), dict(charts=[]), dict(id=2)):
            altered = dict(doc, songs=[dict(doc["songs"][0], **change)])
            record["file"] = pub.blob(encode(altered), JSON)
            self.activate(ScorePublication, self.scores)
            with self.subTest(change=change), self.assertRaises(IntegrityError):
                self.publish()
        self.assertFalse((self.output / "build.json").exists())

    def test_interrupted_activation_preserves_previous_site_and_retries(self):
        previous = self.publish()
        old_root = self.output / previous["siteRoot"]
        old_files = {p: p.read_bytes() for p in old_root.rglob("*") if p.is_file()}
        marker = self.output / "build.json"
        old_pointer = marker.read_bytes()
        self.change_cover()
        write = LocalStore.write

        def interrupt(site, key, *args):
            if key == "build.json":
                raise OSError("interrupted")
            write(site, key, *args)

        with patch.object(LocalStore, "write", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            self.publish()
        self.assertEqual(marker.read_bytes(), old_pointer)
        current = self.publish()
        self.assertNotEqual(previous["siteRoot"], current["siteRoot"])
        self.assertEqual((self.output / current["siteRoot"] / "jackets/cover.webp").read_bytes(), webp("blue"))
        for path, data in old_files.items():
            self.assertEqual(path.read_bytes(), data)

    def test_damaged_partial_upload_blocks_activation(self):
        self.publish()
        marker = self.output / "build.json"
        before = marker.read_bytes()
        self.change_cover()
        write = LocalStore.write

        def interrupt(site, key, *args):
            if key.endswith("/jackets/cover.webp"):
                write(site, key, b"damaged")
                raise OSError("interrupted")
            write(site, key, *args)

        with patch.object(LocalStore, "write", interrupt), self.assertRaises(OSError):
            self.publish()
        with self.assertRaisesRegex(IntegrityError, "damaged site file"):
            self.publish()
        self.assertEqual(marker.read_bytes(), before)

    def test_concurrent_publisher_wins_without_lost_update(self):
        self.publish()
        self.change_cover()
        write = LocalStore.write
        winner = encode(dict(siteRoot="versions/concurrent"))

        def race(site, key, data, expected=None):
            if key == "build.json":
                write(site, key, winner, expected)
            write(site, key, data, expected)

        with patch.object(LocalStore, "write", race), self.assertRaises(Conflict):
            self.publish()
        self.assertEqual((self.output / "build.json").read_bytes(), winner)

    def test_source_change_before_switch_aborts(self):
        self.publish()
        before = (self.output / "build.json").read_bytes()
        self.change_cover()
        immutable = music_site.immutable

        def advance(site, key, data):
            immutable(site, key, data)
            if key.endswith("/build.json"):
                self.activate(Publication, dict(self.jackets, entries={}))

        with patch.object(music_site, "immutable", advance), self.assertRaisesRegex(IntegrityError, "changed"):
            self.publish()
        self.assertEqual((self.output / "build.json").read_bytes(), before)
