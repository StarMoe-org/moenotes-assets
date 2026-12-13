"""Set MOENOTES_SCORE_SNAPSHOT to the directory containing trial/, mirror/ and reference.json."""
import gzip
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nnnotes import deckdata, musicdata

from updater.master import MasterData
from updater.music import MusicEncoder, bindings, canonical, check_document, decode_facts, metadata
from updater.publication import digest, encode
from updater.scores import JSON, SUS, ScorePublication, ScoreUpdater
from updater.storage import LocalStore


SNAPSHOT = os.environ.get("MOENOTES_SCORE_SNAPSHOT")
DECK_MIRROR = os.environ.get("MOENOTES_DECK_MIRROR")
# SHA-256 of independent nnnotes 0.2.7 exports with --no-bgm --no-gekisou-aptitude.
DECK_EXPORTS = {
    "zh-cn": "ff5a5b6309a649022324a92545d6dc053f02c204691c43a9e4abbb8283379cc0",
    "zh-tw": "2fc93e15deadd9e946889fc7015289aed6a75ffaa571465a2538d07ccfaaefcc",
}
CATALOGS = {
    "zh-cn": "163ee9eb7a12025d9b4e085d3829ad8484e77d955e2ffd76fdefe1d1028edc55",
    "zh-tw": "0d90dc60bf4c762e84b845422acd09657979624a7f6572a432bea3953521ead6",
}


def charts(document):
    return {c["scoreId"]: {k: v for k, v in c.items() if k != "deck"}
            for song in document["songs"] for c in song["charts"]}


@unittest.skipUnless(SNAPSHOT, "Set MOENOTES_SCORE_SNAPSHOT to replay the saved TW score store")
class ScoreSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(SNAPSHOT)
        self.assertTrue((self.root / "trial" / ScorePublication.current).is_file())
        self.pub = ScorePublication(LocalStore(self.root / "trial"))
        self.tw = self.pub.languages["zh-tw"]

    def test_shared_text_assets_and_original_nnnotes_export(self):
        raw = {}
        hashes = {}
        sus = set()
        self.assertEqual(len(self.tw["entries"]), 424)
        for key, entry in self.tw["entries"].items():
            asset = entry["asset"]
            name, file = next(iter(asset["files"].items()))
            original = self.pub.load(asset["raw"])
            data = self.pub.load(file)
            self.assertTrue(gzip.decompress(original) == data, key)
            hashes[key] = [digest(original), digest(data)]
            if file["media_type"] == SUS:
                self.assertTrue(name.endswith(".sus") and data.startswith(b"#TITLE "))
                sus.add(key.split("/")[-1])
            else:
                self.assertEqual(file["media_type"], JSON)
                self.assertTrue(name.endswith(".json"))
                raw[key] = original
        self.assertEqual(sus, {"performance_music_expert", "short_music_expert", "short_music_hard", "short_music_normal"})
        self.assertEqual(len(raw), 420)
        self.assertEqual(digest(encode(hashes)), "b3b3b4c7929189fa31b7ccf8fca0afd18efe939d7624925faa29c56d5d4d3ac3")
        master = deckdata.decoded_master(self.root / "mirror/tw/master")
        self.assertEqual(master.version, "942eb22fedbb47397a5153774cdbfe3e")
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for language, catalog in CATALOGS.items():
            with self.subTest(language=language):
                scope = self.pub.languages[language]
                self.assertFalse(scope["failures"])
                self.assertEqual(scope["source"]["catalog_sha256"], catalog)
                self.assertTrue(self.tw["entries"] == scope["entries"])
                self.assertTrue(self.tw["facts"] == scope["facts"])
                self.assertEqual(len(scope["facts"]), 404)
                out = tmp / f"{language}.json"
                # Independent reference: the unmodified exporter reads the mirror and every shipped gzip itself.
                result = musicdata.export(out, master, None, lambda name: raw[deckdata.chart_key(name)], None,
                                          region="tw", client={"versionName": "1.3.1"},
                                          catalog={"resourceVersion": "1.3.0.102.2f6b8331", "sha256": catalog})
                self.assertEqual((result["songs"], result["charts"]), (101, 404))
                actual = self.pub.load(scope["document"]["file"])
                self.assertEqual(result["sha256"], digest(actual))
                self.assertTrue(out.read_bytes() == actual)
        self.assertEqual(self.pub.metrics["puts"], 0)

    @unittest.skipUnless(DECK_MIRROR, "Set MOENOTES_DECK_MIRROR to the matching extended mirror")
    def test_aptitude_matches_original_and_preserves_model_bounds(self):
        origin = self.tw["source"]
        snapshot = MasterData(DECK_MIRROR, deck=True).load(origin)
        encoder = MusicEncoder(musicdata.Deck(aptitude=True))

        def fetch(name):
            return self.pub.load(self.tw["entries"][deckdata.chart_key(name)]["asset"]["raw"])

        for music_id in (100001, 100091):
            songs = [s for s in snapshot.tables["MasterLiveMusic"] if s["_id"] == music_id]
            sample = replace(snapshot, tables={**snapshot.tables, "MasterLiveMusic": songs})
            rows = bindings(sample.tables)
            records = deckdata.charts(list(rows.values()), fetch)
            if music_id == 100091:
                with self.assertRaisesRegex(musicdata.MusicDataError, "chart 10009100: chart expectation check"):
                    encoder.measure(origin, sample, records)
                continue
            facts = {}
            for sid in rows:
                record = self.tw["facts"][str(sid)]
                facts[sid] = decode_facts(record, self.pub.load(record["file"]), sid)
            stats = encoder.measure(origin, sample, records)
            data = encoder.build(origin, sample, facts, stats)
            check_document(data, origin, sample, facts, encoder.deck)
            expected = musicdata.build(sample.tables, sample.shas, fetch, None, deck=musicdata.Deck(aptitude=True),
                                       **metadata(origin, sample))
            self.assertTrue(expected["songs"][0]["charts"][0]["deck"]["gekisouAptitude"])
            self.assertTrue(data == canonical(expected))

    @unittest.skipUnless(DECK_MIRROR, "Set MOENOTES_DECK_MIRROR to the matching extended mirror")
    def test_deck_upgrade_recovers_after_measurement_and_matches_nnnotes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "copy"
        shutil.copytree(self.root / "trial", root)
        store = LocalStore(root)
        deck = musicdata.Deck(aptitude=False)

        def replay(verify=False):
            return ScoreUpdater(store, MasterData(DECK_MIRROR, deck=True), MusicEncoder(deck), verify=verify).replay()

        write = store.write

        def interrupt(key, data, expected=None):
            if key.startswith("state/document/"):
                raise OSError("interrupted after deck checkpoint")
            write(key, data, expected)

        with patch.object(store, "write", side_effect=interrupt), self.assertRaisesRegex(OSError, "after deck"):
            replay()
        self.assertEqual(ScorePublication(store).revision, self.pub.revision)
        with patch.object(deck, "stats", side_effect=AssertionError("recomputed deck")):
            result = replay(verify=True)
            self.assertFalse(result["failures"])
            self.assertEqual((result["deck_runs"], result["deck_hits"], result["documents"]), (0, 2, 2))
            self.assertEqual((result["downloads"], result["extractions"], result["conversions"]), (0, 0, 0))
            pub = ScorePublication(store)
            for language, expected in DECK_EXPORTS.items():
                scope = pub.languages[language]
                self.assertTrue(scope["facts"] == self.tw["facts"])
                self.assertEqual(digest(pub.load(scope["document"]["file"])), expected)
            repeat = replay()
            self.assertEqual((repeat["gets"], repeat["puts"], repeat["documents"]), (2, 0, 0))

    def test_historical_charts_except_one_revised_fever(self):
        reference = (self.root / "reference.json").read_bytes()
        self.assertEqual(digest(reference), "95ec368d3ebb388bdd2f610c2bd06204ac73fffe06d7aca0471879edab618c8a")
        old = charts(json.loads(reference))
        current = charts(json.loads(self.pub.load(self.tw["document"]["file"])))
        self.assertEqual((len(old), len(current), len(old.keys() & current.keys())), (372, 404, 372))
        sid = 10003603
        self.assertEqual([i for i in old if old[i] != current[i]], [sid])
        self.assertEqual({k for k in old[sid] if old[sid][k] != current[sid][k]}, {"asset", "fevers"})
        self.assertEqual(old[sid]["asset"]["sha256"], "e541a0470181fae743f8ab88f111ddbbdb52730e3fa849e0c100ca5161033b8b")
        self.assertEqual(current[sid]["asset"]["sha256"], "93dc446beadc1dc11985237366b3adb27d031b6a9b5547f88feeff63471f704e")
        self.assertEqual(old[sid]["fevers"][-1], [78016, 84097])
        self.assertEqual(current[sid]["fevers"][-1], [78016, 90786])
        score = self.tw["entries"]["Live/MusicScore/0036/0036_03"]["asset"]
        self.assertEqual(json.loads(gzip.decompress(self.pub.load(score["raw"])))["score"]["events"]["fever"][-1],
                         [92160, 107280])
