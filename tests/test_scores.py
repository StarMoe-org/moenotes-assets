import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import boto3
from moto import mock_aws
from nnnotes import deckdata, musicdata

from tests.test_updater import KEY, Replay
from updater.jackets import JacketEncoder
from updater.master import MasterData, MasterError
from updater.music import MusicEncoder
from updater.pipeline import ConflictDuringBuild, Updater, run_pipelines
from updater.publication import CURRENT, IntegrityError, Publication, digest, encode, object_key
from updater.scores import GZIP, JSON, PREFIX, SUS, ScorePublication, ScoreUpdater
from updater.source import SourceError
from updater.storage import Conflict, LocalStore, S3Store


EASY = PREFIX + "0001/0001_00"
HARD = PREFIX + "0001/0001_02"
SHORT = PREFIX + "short_music_hard"


def chart(bpm):
    return encode({"meta": {"version": 100}, "score": {
        "events": {"bpm": [{"t": 0, "bpm": bpm}], "sig": [{"t": 0, "sig": [4, 4]}]},
        "notes": [{"t": 480, "pos": 5, "size": 4}, {"t": 1440, "pos": 3, "size": 6}]}})


def file(data, mime, name=None):
    return dict(data=data, name=name, sha256=digest(data), bytes=len(data), media_type=mime)


class Scores:
    def __init__(self):
        self.items = {EASY: chart(120.0), HARD: chart(150.0), SHORT: b'#TITLE "short"\r\n#ARTIST "test"\r\n'}
        self.uncompressed = {HARD}
        self.work = []
        self.reject = set()
        self.stable = ["hk-tw-mo", "kr"]
        self.version = "v1"
        self.finished = 0

    def raw(self, key):
        data = self.items[key]
        return data if key in self.uncompressed else gzip.compress(data, mtime=1234)

    def plan_scores(self, region, locale, known=None):
        name = "hk-tw-mo" if region == "tw" else region
        items = []
        for key in self.items:
            bundle = digest(self.raw(key))
            items.append(dict(key=key, profile="score/1", dependencies=[bundle], identity=digest(encode([key, bundle]))))
        probe = digest(encode([region, locale, items]))
        if known == probe:
            return dict(unchanged=True, metadata_region=name, master_version=self.version, client_version="1.0")
        origin = dict(region=region, locale=locale, snapshot=probe, catalog_sha256=probe, metadata_region=name,
                      resource_version="r1", resource_hash=None, probe=probe)
        return dict(source=origin, items=items, master_version=self.version, client_version="1.0")

    def extract(self, key):
        self.work.append(key)
        if key in self.reject:
            raise SourceError("network")
        data, raw = self.items[key], self.raw(key)
        sha = digest(raw)
        mime, ext = (SUS, ".sus") if key == SHORT else (JSON, ".json")
        return dict(inputs=[dict(id=sha, plain_sha256=sha, download_sha256=sha)],
                    files=[file(data, mime, key.split("/")[-1] + ext)],
                    raw=None if key in self.uncompressed else file(raw, GZIP))

    def finish(self):
        self.finished += 1
        return dict(stable=self.stable, downloads=len(self.work), extractions=len(self.work))


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = LocalStore(self.root / "store")
        self.source = Scores()
        self.encoder = MusicEncoder()
        self.tables = {name: [] for name in musicdata.tables_of(False, False)}
        self.tables.update(
            MasterLiveMusic=[dict(_id=1, _easyID=11, _hardID=12, _musicSoundID=3, _titleTextID=4)],
            MasterLiveMusicScore=[dict(_id=sid, _musicScoreTextFileName=key.removeprefix(PREFIX),
                                       _musicScoreLevel=level, _musicScoreDisplayLevel=level + 0.5, _fullComboCount=2)
                                  for sid, key, level in [(11, EASY, 5), (12, HARD, 12)]],
            MasterSound=[dict(_id=3, _soundCueSheetID=5, _cueName="test")],
            MasterSoundCueSheet=[dict(_id=5, _cueSheetName="sheet")],
            MasterText=[dict(_id=4, _english="First")])
        self.regions = {}
        self.save()

    def save(self, region="tw"):
        folder = self.root / region / "master"
        folder.mkdir(exist_ok=True, parents=True)
        files = {k + ".json": encode({"_allData": rows}) for k, rows in self.tables.items()}
        files[deckdata.MANIFEST] = encode(dict(version=self.source.version, files=[
            dict(name=name.removesuffix(".json") + ".bin", hash=digest(b"binary" + data)) for name, data in files.items()]))
        for name, data in files.items():
            (folder / name).write_bytes(data)
        slug = "hk-tw-mo" if region == "tw" else region
        self.regions[slug] = dict(path=f"/{region}/master/", entry=dict(version=self.source.version, resource_version="r1"),
                                  files={name: digest(data) for name, data in files.items()})
        (self.root / "index.json").write_bytes(encode(dict(schema_version=1, regions=self.regions)))

    def updater(self, verify=False):
        master = MasterData(self.root, deck=self.encoder.deck is not None)
        return ScoreUpdater(self.store, master, self.encoder, verify=verify)

    def build(self, *languages, verify=False):
        self.source.work.clear()
        return self.updater(verify).run(self.source, languages or ["zh-tw"])

    def scope(self, language="zh-tw"):
        return ScorePublication(self.store).languages[language]

    def document(self, language="zh-tw"):
        pub = ScorePublication(self.store)
        return json.loads(pub.load(pub.languages[language]["document"]["file"]))

    def test_two_locales_match_nnnotes_and_share_json_gzip_and_sus(self):
        report = self.build("zh-tw", "zh-cn", "zh-cn")
        self.assertEqual((report["failures"], report["downloads"], report["conversions"], report["documents"]), ([], 3, 2, 2))
        self.assertEqual(self.source.finished, 1)
        scope = self.scope()
        self.assertEqual(scope["entries"], self.scope("zh-cn")["entries"])
        self.assertEqual(scope["facts"], self.scope("zh-cn")["facts"])
        self.assertNotEqual(scope["document"]["catalog"], self.scope("zh-cn")["document"]["catalog"])
        self.assertEqual(set(scope["facts"]), {"11", "12"})
        self.assertNotIn("raw", scope["entries"][HARD]["asset"])
        self.assertEqual(scope["facts"]["11"]["input"], digest(self.source.raw(EASY)))
        self.assertEqual(scope["facts"]["12"]["input"], digest(self.source.items[HARD]))
        ref = scope["entries"][SHORT]["asset"]["files"]["short_music_hard.sus"]
        self.assertEqual(self.store.read(object_key(ref))[0], self.source.items[SHORT])
        self.assertIsNone(self.store.read(CURRENT))
        master = deckdata.decoded_master(self.root / "tw/master")
        output = self.root / "reference.json"
        musicdata.export(output, master, None, lambda name: self.source.raw(PREFIX + name), None,
                         region="tw", client={"versionName": "1.0"},
                         catalog={"resourceVersion": "r1", "sha256": scope["source"]["catalog_sha256"]})
        self.assertEqual(digest(output.read_bytes()), scope["document"]["file"]["sha256"])
        with patch.object(MasterData, "load", side_effect=AssertionError("should only check the index")):
            rerun = self.build("zh-cn", "zh-tw")
        self.assertEqual((rerun["gets"], rerun["puts"], rerun["downloads"], rerun["conversions"]), (2, 0, 0, 0))
        self.assertEqual(rerun["revision"], report["revision"])

    def test_regions_share_identical_inputs_but_use_their_own_master(self):
        self.tables["MasterText"][0]["_english"] = "Second"
        self.tables["MasterLiveMusicScore"][1]["_musicScoreLevel"] = 13
        self.save("kr")
        report = self.build("zh-tw", "ko-kr")
        self.assertEqual((report["downloads"], report["conversions"], report["documents"]), (3, 3, 2))
        for language, title, level in [("zh-tw", "First", 12), ("ko-kr", "Second", 13)]:
            song = self.document(language)["songs"][0]
            self.assertEqual((song["title"]["en"], song["charts"][1]["level"]), (title, level))
        other = self.scope("ko-kr")
        self.source.items.pop(SHORT)
        self.build()
        self.assertNotIn(SHORT, self.scope()["entries"])
        self.assertEqual(self.scope("ko-kr"), other)

    def test_master_only_revision_recomputes_changed_rows(self):
        self.build()
        self.source.version = "v2"
        self.tables["MasterText"][0]["_english"] = "Revised"
        self.save()
        result = self.build()
        self.assertEqual((result["downloads"], result["conversions"], result["documents"]), (0, 0, 1))
        doc = self.document()
        self.assertEqual(doc["provenance"]["master"]["version"], "v2")
        self.assertEqual(doc["songs"][0]["title"]["en"], "Revised")
        self.tables["MasterLiveMusicScore"][0]["_musicScoreDisplayLevel"] = 6.5
        self.save()
        result = self.build()
        self.assertEqual((result["downloads"], result["conversions"], result["facts_hits"]), (0, 1, 1))
        self.assertEqual(self.document()["songs"][0]["charts"][0]["displayLevel"], 6.5)

    def test_failed_extraction_retains_provenance_and_retries_only_that_key(self):
        self.build()
        old = self.scope()
        self.source.items[EASY] = chart(130)
        self.source.reject.add(EASY)
        result = self.build()
        partial = self.scope()
        self.assertEqual(result["failures"], [dict(language="zh-tw", key=EASY, stage="extract", error="network")])
        self.assertNotIn("document", partial)
        self.assertEqual(partial["previous_document"], old["document"])
        self.assertEqual(partial["entries"][EASY]["retained_from"], old["source"])
        self.assertEqual(set(partial["facts"]), {"12"})
        offline = self.updater().replay()
        self.assertEqual(offline["failures"], result["failures"])
        self.assertFalse(offline["published"])
        self.source.reject.clear()
        result = self.build()
        self.assertEqual(self.source.work, [EASY])
        self.assertEqual((result["conversions"], result["documents"], result["failures"]), (1, 1, []))
        self.assertNotIn("previous_document", self.scope())
        self.assertEqual(self.document()["songs"][0]["charts"][0]["bpm"]["main"], 130)

    def test_unreferenced_failure_does_not_block_music(self):
        self.source.reject.add(SHORT)
        result = self.build()
        self.assertEqual(result["failures"][0]["key"], SHORT)
        self.assertEqual(len(self.document()["songs"][0]["charts"]), 2)
        old = self.scope()["document"]
        self.source.reject.clear()
        retry = self.build(verify=True)
        self.assertEqual((self.source.work, retry["conversions"], retry["documents"]), ([SHORT], 0, 0))
        self.assertEqual(self.scope()["document"], old)

    def test_offline_retry_from_raw_after_converter_failure(self):
        real = self.encoder.facts

        def fail_one(row, key, raw):
            if key == EASY:
                raise musicdata.MusicDataError("private input path")
            return real(row, key, raw)

        with patch.object(self.encoder, "facts", side_effect=fail_one):
            result = self.build()
        self.assertEqual(result["failures"][0]["stage"], "facts")
        self.assertNotIn("private", json.dumps(self.scope()))
        self.assertNotIn("document", self.scope())
        self.assertEqual(set(self.scope()["facts"]), {"12"})
        with patch.object(self.encoder, "facts", wraps=real) as convert:
            recovered = self.updater(verify=True).replay()
        self.assertEqual((recovered["downloads"], recovered["conversions"], recovered["documents"]), (0, 1, 1))
        self.assertEqual(convert.call_args.args[1:], (EASY, self.source.raw(EASY)))
        self.assertFalse(recovered["failures"])
        self.assertEqual(self.updater().replay()["gets"], 2)

    def test_document_failure_reuses_all_facts_offline(self):
        self.build()
        old = self.scope()["document"]
        self.tables["MasterSound"].clear()
        self.save()
        result = self.build()
        self.assertEqual(result["failures"][0]["stage"], "document")
        self.assertNotIn("document", self.scope())
        self.assertEqual(self.scope()["previous_document"], old)
        self.tables["MasterSound"].append(dict(_id=3, _soundCueSheetID=5, _cueName="changed"))
        self.save()
        retry = self.updater().replay()
        self.assertEqual((retry["downloads"], retry["conversions"], retry["documents"]), (0, 0, 1))
        self.assertEqual(self.document()["songs"][0]["bgm"]["cue"], "changed")

    def test_truncated_or_misbound_document_is_not_checkpointed(self):
        self.build()
        original = self.scope()["document"]
        self.tables["MasterText"][0]["_english"] = "New title"
        self.save()
        build = self.encoder.build

        def damaged(*args):
            doc = json.loads(build(*args))
            if problem == "song":
                doc["songs"].clear()
            elif problem == "difficulty":
                doc["songs"][0]["charts"].pop()
            else:
                doc["provenance"]["region"] = "jp"
            return encode(doc)

        for problem in ("song", "difficulty", "region"):
            with self.subTest(problem=problem), patch.object(self.encoder, "build", side_effect=damaged):
                report = self.build()
                self.assertEqual(report["failures"][0]["stage"], "document")
                self.assertNotIn("document", self.scope())
                self.assertEqual(self.scope()["previous_document"], original)
        retry = self.updater().replay()
        self.assertEqual((retry["failures"], retry["conversions"], retry["documents"]), ([], 0, 1))
        self.assertEqual(self.document()["songs"][0]["title"]["en"], "New title")

    def test_wrong_offline_mirror_cannot_replace_a_complete_snapshot(self):
        first = self.build()
        for version in ("v2", "v1"):
            self.source.version = version
            self.tables["MasterText"][0]["_english"] = "Different mirror"
            self.save()
            with self.subTest(version=version), self.assertRaises(MasterError):
                self.updater().replay()
            self.assertEqual(ScorePublication(self.store).revision, first["revision"])
            self.assertEqual(self.document()["songs"][0]["title"]["en"], "First")

    def test_missing_or_sus_required_chart_never_emits_partial_document(self):
        self.build()
        old = self.scope()["document"]
        for name, reason in [("absent", "MissingScore"), (SHORT.removeprefix(PREFIX), "UnsupportedScoreFormat")]:
            self.tables["MasterLiveMusicScore"][0]["_musicScoreTextFileName"] = name
            self.save()
            self.assertEqual(self.build()["failures"][0]["error"], reason)
            scope = self.scope()
            self.assertNotIn("document", scope)
            self.assertEqual(scope["previous_document"], old)
        self.tables["MasterLiveMusicScore"].pop()
        self.save()
        self.assertEqual(self.build()["failures"][0]["stage"], "master")
        self.assertNotIn("document", self.scope())

    def test_missing_master_keeps_assets_for_offline_recovery(self):
        (self.root / "index.json").unlink()
        result = self.build()
        self.assertEqual(result["failures"][0]["stage"], "master")
        self.assertEqual(len(self.scope()["entries"]), 3)
        self.assertNotIn("document", self.scope())
        self.save()
        recovered = self.updater().replay()
        self.assertEqual((recovered["downloads"], recovered["extractions"], recovered["conversions"]), (0, 0, 2))
        self.assertFalse(recovered["failures"])
        with self.assertRaises(IntegrityError):
            self.updater().replay(["ja-jp"])

    def test_compression_and_type_mismatches_do_not_advance_pointer(self):
        initial = self.build()
        self.source.items[EASY] = chart(180)
        original = self.source.extract(EASY)
        for bad in [dict(original, raw=file(gzip.compress(b"{}"), GZIP)),
                    dict(original, raw=file(b"truncated", GZIP)),
                    dict(original, files=[file(b"not SUS", SUS, "0001_00.sus")]),
                    dict(original, files=[file(b"{}", JSON, "other.json")]),
                    dict(original, files=[file(b"[]", JSON, "0001_00.json")]),
                    dict(original, inputs=[])]:
            with patch.object(self.source, "extract", return_value=bad), self.assertRaises(IntegrityError):
                self.build()
            self.assertEqual(ScorePublication(self.store).revision, initial["revision"])

    def test_verify_rejects_corrupted_score_fact_or_document_objects(self):
        first = self.build()
        scope = self.scope()
        for ref in (scope["entries"][EASY]["asset"]["raw"], scope["entries"][SHORT]["asset"]["files"]["short_music_hard.sus"],
                    scope["facts"]["11"]["file"], scope["document"]["file"]):
            path = self.root / "store" / object_key(ref)
            data = path.read_bytes()
            path.write_bytes(b"!" * len(data))
            with self.assertRaises(IntegrityError):
                self.updater(verify=True).replay()
            self.assertEqual(ScorePublication(self.store).revision, first["revision"])
            path.write_bytes(data)

    def test_source_or_master_changed_before_publication_reuses_checkpoints(self):
        self.source.stable.clear()
        with self.assertRaises(ConflictDuringBuild):
            self.build()
        self.source.stable.append("hk-tw-mo")
        finish = self.source.finish

        def change_index():
            self.tables["MasterText"][0]["_english"] = "New title"
            self.save()
            return finish()

        with patch.object(self.source, "finish", side_effect=change_index), self.assertRaises(MasterError):
            self.build()
        self.assertIsNone(self.store.read(ScorePublication.current))
        retry = self.build()
        self.assertEqual((retry["downloads"], retry["conversions"], retry["documents"]), (0, 0, 1))
        self.assertEqual(self.document()["songs"][0]["title"]["en"], "New title")

    def combined(self, jackets):
        jackets.work.clear()
        self.source.work.clear()
        extract_score = self.source.extract

        def extract(key):
            return extract_score(key) if key.startswith(PREFIX) else jackets.extract(key)

        with patch.object(self.source, "plan", jackets.plan, create=True), patch.object(self.source, "extract", extract):
            return run_pipelines(self.source, ["zh-tw"], [Updater(self.store, JacketEncoder()), self.updater(verify=True)])

    def test_deck_model_failure_keeps_both_publications_and_rejects_incomplete_results(self):
        jackets = Replay()
        for name in musicdata.tables_of(True, False):
            self.tables.setdefault(name, [])
        self.save()
        self.combined(jackets)
        before = [self.store.read(key) for key in (CURRENT, ScorePublication.current)]
        jackets.seeds[KEY] += 1
        self.encoder = MusicEncoder(musicdata.Deck(aptitude=True))
        with patch.object(self.encoder, "measure", side_effect=musicdata.MusicDataError("outside search domain")) as measure:
            with self.assertRaisesRegex(IntegrityError, "Deck conversion"):
                self.combined(jackets)
            self.assertEqual([c["scoreId"] for c in measure.call_args.args[-1]], [11, 12])
        with patch.object(self.encoder, "measure", return_value=dict(format=musicdata.DECK_STATS_FORMAT, charts=[])):
            with self.assertRaisesRegex(IntegrityError, "Deck conversion"):
                self.updater().replay()
        self.assertFalse((self.root / "store/state/deck").exists())
        self.assertEqual(before, [self.store.read(key) for key in (CURRENT, ScorePublication.current)])

    def test_deck_requires_matching_extended_mirror_and_optional_manifest(self):
        self.tables.update({k: [] for k in musicdata.tables_of(True, False) if k not in self.tables})
        self.save()
        before = self.build()["revision"]
        self.encoder = MusicEncoder(musicdata.Deck(aptitude=False))
        index = self.root / "index.json"
        files = self.regions["hk-tw-mo"]["files"]
        for name in ("MasterLiveSettings.json", "MasterArenaMusic.json", "MasterText.json"):
            saved = files.pop(name)
            if name == "MasterText.json":
                files[name] = digest(b"changed")
            index.write_bytes(encode(dict(schema_version=1, regions=self.regions)))
            with self.subTest(name=name), self.assertRaises(MasterError):
                self.updater().replay()
            files[name] = saved
        self.assertEqual(ScorePublication(self.store).revision, before)

    def test_combined_master_change_prevents_both_pointer_writes(self):
        jackets = Replay()
        finish = self.source.finish

        def change_index():
            self.tables["MasterText"][0]["_english"] = "Changed during extraction"
            self.save()
            return finish()

        with patch.object(self.source, "finish", side_effect=change_index), self.assertRaises(MasterError):
            self.combined(jackets)
        self.assertIsNone(self.store.read(CURRENT))
        self.assertIsNone(self.store.read(ScorePublication.current))
        retry = self.combined(jackets)
        self.assertEqual((jackets.work, self.source.work, retry["failures"]), ([], [], []))
        self.assertEqual(self.document()["songs"][0]["title"]["en"], "Changed during extraction")

    def test_combined_corrupt_score_does_not_move_jacket_pointer(self):
        jackets = Replay()
        self.combined(jackets)
        before = [self.store.read(key) for key in (CURRENT, ScorePublication.current)]
        jackets.seeds[KEY] += 1
        path = self.root / "store" / object_key(self.scope()["facts"]["11"]["file"])
        path.write_bytes(b"corrupt")
        with self.assertRaises(IntegrityError):
            self.combined(jackets)
        self.assertEqual(before, [self.store.read(key) for key in (CURRENT, ScorePublication.current)])

    def test_combined_score_index_write_failure_leaves_both_pointers_unchanged(self):
        jackets = Replay()
        self.combined(jackets)
        before = [self.store.read(key) for key in (CURRENT, ScorePublication.current)]
        jackets.seeds[KEY] += 1
        self.source.items[HARD] = chart(170)
        write = self.store.write

        def interrupt_index(key, data, expected=None):
            if key.startswith("published/scores/versions/"):
                raise OSError("score index upload interrupted")
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=interrupt_index), self.assertRaises(OSError):
            self.combined(jackets)
        self.assertEqual(before, [self.store.read(key) for key in (CURRENT, ScorePublication.current)])
        retry = self.combined(jackets)
        self.assertEqual((jackets.work, self.source.work, retry["failures"]), ([], [], []))
        self.assertTrue(all(r["published"] and not r["conversions"] for r in retry["collections"].values()))

    @mock_aws
    def test_combined_s3_retry_after_second_pointer_interruption(self):
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="combined-test")
        self.store = S3Store(client, "combined-test", "pilot/combined")
        jackets = Replay()
        first = self.combined(jackets)["collections"]
        jackets.seeds[KEY] += 1
        self.source.items[HARD] = chart(160)
        write = self.store.write
        attempted = []

        def interrupt(key, data, expected=None):
            if key in (CURRENT, ScorePublication.current):
                attempted.append((key, json.loads(data)["revision"]))
            if key == ScorePublication.current:
                raise OSError("interrupted after jacket publication")
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=interrupt), self.assertRaises(OSError):
            self.combined(jackets)
        self.assertEqual([key for key, _ in attempted], [CURRENT, ScorePublication.current])
        self.store = S3Store(client, "combined-test", "pilot/combined")
        jacket_revision = Publication(self.store).revision
        self.assertNotEqual(jacket_revision, first["jackets"]["revision"])
        self.assertEqual(jacket_revision, attempted[0][1])
        self.assertEqual(ScorePublication(self.store).revision, first["scores"]["revision"])
        self.assertEqual(self.document()["songs"][0]["charts"][1]["bpm"]["main"], 150)
        with patch.object(self.store, "write", wraps=self.store.write) as writes:
            retry = self.combined(jackets)
        pointers = [c.args[0] for c in writes.call_args_list if c.args[0] in (CURRENT, ScorePublication.current)]
        self.assertEqual(pointers, [ScorePublication.current])
        self.assertEqual((jackets.work, self.source.work, retry["failures"]), ([], [], []))
        images, scores = (retry["collections"][k] for k in ("jackets", "scores"))
        self.assertEqual((images["published"], images["revision"], images["puts"]), (False, jacket_revision, 0))
        self.assertEqual((scores["published"], scores["revision"]), (True, attempted[1][1]))
        self.assertEqual((images["conversions"], scores["conversions"], scores["documents"]), (0, 0, 0))
        self.assertEqual(self.document()["songs"][0]["charts"][1]["bpm"]["main"], 160)
        again = self.combined(jackets)
        self.assertTrue(all(not r["published"] and not r["puts"] for r in again["collections"].values()))

    @mock_aws
    def test_s3_interruption_and_stale_writer(self):
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="score-test")
        self.store = S3Store(client, "score-test", "pilot/music")
        first = self.build()
        self.source.items[HARD] = chart(160)
        write = self.store.write

        def interrupt(key, data, expected=None):
            if key == ScorePublication.current:
                raise OSError("interrupted")
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=interrupt), self.assertRaises(OSError):
            self.build()
        stale = self.updater()
        self.assertEqual(stale.pub.revision, first["revision"])
        self.store = S3Store(client, "score-test", "pilot/music")
        recovered = self.build()
        self.assertEqual((recovered["downloads"], recovered["conversions"], recovered["documents"]), (0, 0, 0))
        with self.assertRaises(Conflict):
            stale.run(self.source, ["zh-tw"])
        self.assertEqual(ScorePublication(self.store).revision, recovered["revision"])
