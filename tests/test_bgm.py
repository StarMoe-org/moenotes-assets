import io
import json
import os
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from nnnotes import musicdata

from tests import test_scores
from updater.bgm import ACB, PREFIX
from updater.music import MusicEncoder
from updater.publication import IntegrityError, digest, encode, object_key
from updater.scores import ScorePublication
from updater.source import SourceError
from updater.storage import LocalStore


class Source(test_scores.Scores):
    def __init__(self):
        super().__init__()
        self.sheets = {"sheet": b"one", "second": b"two"}

    def plan_bgm(self, region, locale, keys, known):
        plan = self.plan_scores(region, locale)
        items = []
        for key in keys:
            sha = digest(self.sheets[key.removeprefix(PREFIX)])
            items.append(dict(key=key, identity=digest(encode([key, sha])), profile="acb", dependencies=[sha]))
        probe = digest(encode([locale, items]))
        if probe == known:
            return dict(unchanged=True, metadata_region="hk-tw-mo", master_version=self.version, client_version="1.0")
        plan["source"]["probe"] = probe
        return dict(plan, items=items)

    def extract(self, key):
        if not key.startswith(PREFIX):
            return super().extract(key)
        self.work.append(key)
        name = key.removeprefix(PREFIX)
        data = self.sheets[name]
        sha = digest(data)
        return dict(inputs=[dict(id=sha, plain_sha256=sha, download_sha256=sha)],
                    files=[test_scores.file(data, ACB, name + ".acb")])


def length(data, cue, sheet):
    return dict(lengthMs=len(data) * 1000, samples=48010, sampleRate=48000, durationMs=1000)


class BgmTests(unittest.TestCase):
    save = test_scores.ScoreTests.save
    updater = test_scores.ScoreTests.updater
    build = test_scores.ScoreTests.build
    scope = test_scores.ScoreTests.scope
    document = test_scores.ScoreTests.document

    def setUp(self):
        test_scores.ScoreTests.setUp(self)
        self.source = Source()
        self.encoder = MusicEncoder(bgm=True)

    def test_two_locales_and_incremental_changes(self):
        self.tables["MasterLiveMusic"].append(dict(_id=2, _musicSoundID=6, _titleTextID=4))
        self.tables["MasterSound"].append(dict(_id=6, _soundCueSheetID=7, _cueName="another"))
        self.tables["MasterSoundCueSheet"].append(dict(_id=7, _cueSheetName="second"))
        self.save()
        with patch.object(musicdata, "cue_length", side_effect=length) as parsed:
            result = self.build("zh-cn", "zh-tw")
            self.assertEqual((result["bgm_reads"], result["acb_hits"], parsed.call_count), (2, 2, 2))
            self.assertEqual(self.document()["songs"][0]["bgm"]["length"]["lengthMs"], 3000)
            self.source.sheets["sheet"] = b"changed"
            changed = self.build("zh-cn", "zh-tw")
            self.assertEqual((changed["conversions"], changed["documents"], parsed.call_count), (0, 2, 3))
            self.assertEqual(self.source.work, [PREFIX + "sheet"])
            self.assertEqual(self.document()["songs"][0]["bgm"]["length"]["lengthMs"], 7000)
            self.tables["MasterSound"][0]["_cueName"] = "other"
            self.save()
            updated = self.build("zh-cn", "zh-tw")
            self.assertEqual((updated["downloads"], parsed.call_count), (0, 4))
            parsed.assert_called_with(b"changed", "other", "sheet")
            for repeat in (self.build("zh-cn", "zh-tw"), self.updater().replay()):
                self.assertEqual((repeat["gets"], repeat["puts"], repeat["revision"]), (2, 0, updated["revision"]))

    def test_offline_upgrade_restores_nnnotes_length_order_from_sorted_checkpoint(self):
        self.encoder.document_recipe["bgm"] = True  # Legacy recipe before field order was versioned.
        with patch.object(musicdata, "cue_length", side_effect=length):
            old = self.build()
        self.encoder = MusicEncoder(bgm=True)
        upgraded = self.updater().replay()
        self.assertNotEqual(upgraded["revision"], old["revision"])
        self.assertEqual((upgraded["documents"], upgraded["bgm_reads"], upgraded["conversions"]), (1, 0, 0))
        actual = self.document()["songs"][0]["bgm"]["length"]
        self.assertEqual(list(actual.items()), list(length(b"one", "", "").items()))
        repeat = self.updater().replay()
        self.assertEqual((repeat["revision"], repeat["puts"]), (upgraded["revision"], 0))

    def test_missing_or_invalid_cue_keeps_pointer_and_retry_uses_acb_checkpoint(self):
        self.encoder = MusicEncoder()
        self.build()
        old = self.store.read(ScorePublication.current)
        self.encoder = MusicEncoder(bgm=True)
        with self.assertRaisesRegex(IntegrityError, "Offline BGM"):
            self.updater().replay()
        with patch.object(musicdata, "cue_length", side_effect=musicdata.MusicDataError("missing cue")):
            with self.assertRaisesRegex(musicdata.MusicDataError, "missing cue"):
                self.build()
        for value in (None, 0, -1, True, 1.5):
            bad = dict(length(b"1", "", ""), lengthMs=value)
            with patch.object(musicdata, "cue_length", return_value=bad), self.assertRaises(IntegrityError):
                self.build()
            self.assertEqual(self.store.read(ScorePublication.current), old)
        with patch.object(musicdata, "cue_length", side_effect=length):
            self.assertEqual(self.build()["downloads"], 0)
        ref = self.scope()["bgm"]["sheets"]["sheet"]["file"]
        path = object_key(ref)
        self.store.write(path, b"broken", self.store.read(path)[1])
        with self.assertRaises(IntegrityError):
            self.updater(verify=True).replay()

    def test_reject_wrong_catalog_or_inventory_before_extracting(self):
        self.encoder = MusicEncoder()
        self.build()
        old = self.store.read(ScorePublication.current)
        self.encoder = MusicEncoder(bgm=True)
        for field in ("snapshot", "catalog_sha256", "region", "locale", "resource_version", "resource_hash", "items", "master_version"):
            plan = self.source.plan_bgm("tw", "zh-Hant", [PREFIX + "sheet"], None)
            if field in plan:
                plan[field] = []
            else:
                plan["source"][field] = "wrong"
            with patch.object(self.source, "plan_bgm", return_value=plan), self.assertRaises(IntegrityError):
                self.build()
            self.assertEqual(self.source.work, [])
        diagnostics = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(diagnostics):
            with patch.object(self.source, "extract", side_effect=SourceError("failed")), self.assertRaises(IntegrityError):
                self.build()
        self.assertIn("stage=bgm.extract", diagnostics.getvalue())
        self.assertIn("key=Cri/Sound/sheet", diagnostics.getvalue())
        self.assertIn("error_type=SourceError", diagnostics.getvalue())
        self.assertEqual(self.store.read(ScorePublication.current), old)


@unittest.skipUnless(os.environ.get("MOENOTES_BGM_SNAPSHOT"), "Set MOENOTES_BGM_SNAPSHOT to the TW deck + BGM store")
class BgmSnapshotTests(unittest.TestCase):
    def test_both_languages_match_independent_nnnotes_exports(self):
        pub = ScorePublication(LocalStore(Path(os.environ["MOENOTES_BGM_SNAPSHOT"])))
        expected = {
            "zh-cn": "92239da04b813dfab422ed08d681348f7cd66c6ccd1ff00af7f0ea736aac28b0",
            "zh-tw": "fb9dc11be7db1b83f20cd284acee398f030aa01902d340e7586ac88704292778",
        }
        for lang, sha in expected.items():
            scope = pub.languages[lang]
            data = pub.load(scope["document"]["file"])
            self.assertEqual(digest(data), sha)
            songs = json.loads(data)["songs"]
            self.assertEqual((len(songs), sum(len(s["charts"]) for s in songs)), (101, 404))
            for song in songs:
                bgm = song["bgm"]
                sheet = bgm["cueSheet"]
                acb = pub.load(scope["bgm"]["sheets"][sheet]["file"])
                self.assertEqual(bgm["length"], musicdata.cue_length(acb, bgm["cue"], sheet))
                self.assertGreater(bgm["length"]["lengthMs"], 0)
