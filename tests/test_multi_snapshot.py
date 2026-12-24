"""Read-only acceptance of the five language stores and their matching master mirror."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nnnotes import deckdata, musicdata

from updater.master import MasterData
from updater.music import MusicEncoder
from updater.music_site import check_music, check_source, covers, selected
from updater.pipeline import SOURCES
from updater.publication import IntegrityError, Publication, object_key
from updater.replay import Replay
from updater.scores import ScorePublication, ScoreUpdater
from updater.storage import LocalStore


ROOT = os.environ.get("MOENOTES_MULTI_ROOT")
STORES = {"zh-cn": "replay-all", "zh-tw": "replay-all", "en-us": "multi-intl", "ko-kr": "multi-intl", "ja-jp": "multi-jp"}


def engine_packages(root):
    engines = root / "replay-engines"
    return (engines / "ournotes-replay-wasm-v0.0.12.tar.gz", engines / "ournotes-recommend-wasm-v0.0.12.tar.gz")


@unittest.skipUnless(ROOT, "Set MOENOTES_MULTI_ROOT to the local five-language snapshots")
class MultiSnapshotTests(unittest.TestCase):
    def test_native_music_and_replay_bindings(self):
        mirror = MasterData(Path(ROOT) / "multi-mirror", deck=True)
        catalogs, documents = set(), set()
        scopes = {}
        for language, directory in STORES.items():
            with self.subTest(language=language):
                store = LocalStore(Path(ROOT) / directory)
                scores, jackets = ScorePublication(store), Publication(store)
                scope, images = selected(scores, language), selected(jackets, language)
                check_source(language, scope, images)
                source = scope["source"]
                self.assertEqual((source["region"], source["locale"]), SOURCES[language])
                catalogs.add(source["catalog_sha256"])
                self.assertEqual(mirror.load(source).identity, scope["master"])
                self.assertEqual(len(images["entries"]), 204)
                self.assertEqual((len(scope["entries"]), len(scope["facts"])), (424, 404))
                self.assertEqual(len(scope["bgm"]["sheets"]), 101)
                scores.validate({language: scope}, verify=True, changed=False)
                jackets.validate({language: images}, verify=True, changed=False)
                record = scope["document"]
                doc = json.loads(scores.load(record["file"]))
                documents.add(record["file"]["sha256"])
                check_music(scores, scope, doc)
                self.assertEqual((len(doc["songs"]), doc["replay"]["charts"], len(record["replay_files"])), (101, 404, 413))
                self.assertEqual(len(covers(jackets, images, doc["songs"])), 101)
                self.assertEqual((scores.metrics["puts"], jackets.metrics["puts"]), (0, 0))
                scopes[language] = scope
        self.assertEqual((len(catalogs), len(documents)), (5, 5))
        self.assertTrue(scopes["zh-cn"]["entries"] == scopes["zh-tw"]["entries"])
        self.assertTrue(scopes["zh-cn"]["bgm"]["sheets"] == scopes["zh-tw"]["bgm"]["sheets"])
        labels = {lang: scope["document"]["replay_files"]["snap-labels.json"]["sha256"] for lang, scope in scopes.items()}
        self.assertEqual(labels["zh-cn"], labels["zh-tw"])
        self.assertEqual(len(set(labels.values())), 4)
        self.assertEqual(len({scope["document"]["replay_files"]["deck-data.json"]["sha256"] for scope in scopes.values()}), 5)
        mirror.verify()

    def test_offline_rerun_reuses_all_documents_without_writing(self):
        root = Path(ROOT)
        deck = musicdata.Deck(aptitude=False)
        encoder = MusicEncoder(deck, bgm=True, replay=Replay(deck, *engine_packages(root)))
        for directory in dict.fromkeys(STORES.values()):
            with self.subTest(directory=directory):
                store = LocalStore(root / directory)
                previous = ScorePublication(store).revision
                languages = [lang for lang, folder in STORES.items() if folder == directory]
                with patch.object(store, "write", side_effect=AssertionError("unexpected write")):
                    updater = ScoreUpdater(store, MasterData(root / "multi-mirror", deck=True), encoder)
                    report = updater.replay(languages)
                self.assertEqual(report["revision"], previous)
                self.assertFalse(report["published"])
                self.assertEqual(report["failures"], [])
                self.assertEqual((report["gets"], report["document_hits"]), (2, len(languages)))
                for metric in ("downloads", "extractions", "conversions", "bgm_reads", "deck_runs", "documents", "puts"):
                    self.assertEqual(report[metric], 0, metric)

    def test_matches_original_nnnotes_exports(self):
        root = Path(ROOT)
        replay_engine, recommend_engine = engine_packages(root)
        for language, directory in STORES.items():
            with self.subTest(language=language), tempfile.TemporaryDirectory() as tmp:
                pub = ScorePublication(LocalStore(root / directory))
                scope = selected(pub, language)
                source = scope["source"]
                region = source["region"]
                master = deckdata.decoded_master(root / "multi-mirror" / region / "master")

                def fetch(name):
                    return pub.load(scope["entries"][deckdata.chart_key(name)]["asset"]["raw"])

                def bgm(sheet, cue):
                    acb = pub.load(scope["bgm"]["sheets"][sheet]["file"])
                    return musicdata.cue_length(acb, cue, sheet)

                out = Path(tmp) / "music-data.json"
                result = musicdata.export(
                    out, master, None, fetch, bgm, region=region, client={"versionName": source["client_version"]},
                    catalog={"resourceVersion": source["resource_version"], "sha256": source["catalog_sha256"],
                             "resourceHash": source.get("resource_hash")},
                    deck=musicdata.Deck(aptitude=False), replay_dir=out.parent / "replay",
                    replay_engine=replay_engine, recommend_engine=recommend_engine,
                )
                record = scope["document"]
                self.assertTrue(out.read_bytes() == pub.load(record["file"]), "music-data.json")
                replay = out.parent / "replay" / result["replay"]["sha256"]
                paths = {p.relative_to(replay).as_posix() for p in replay.rglob("*") if p.is_file()}
                self.assertEqual(paths, set(record["replay_files"]))
                for name, ref in record["replay_files"].items():
                    self.assertTrue((replay / name).read_bytes() == pub.load(ref), name)
                self.assertEqual(pub.metrics["puts"], 0)

    def test_corrupted_runtime_is_rejected_without_writing(self):
        for language, directory in STORES.items():
            with self.subTest(language=language):
                store = LocalStore(Path(ROOT) / directory)
                pub = ScorePublication(store)
                doc = pub.languages[language]["document"]
                key = object_key(doc["replay_files"]["deck-data.json"])
                read = store.read

                def damaged(name):
                    return (b"bad", "bad") if name == key else read(name)

                with patch.object(store, "read", side_effect=damaged), self.assertRaisesRegex(IntegrityError, "damaged"):
                    pub.verify(doc)
                self.assertEqual(pub.metrics["puts"], 0)
                self.assertEqual(pub.revision, ScorePublication(store).revision)
