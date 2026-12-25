import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nnnotes import deckdata, musicdata, replaydata

from updater.master import MasterData
from updater.music import MusicEncoder
from updater.publication import IntegrityError, digest, encode
from updater.replay import Replay, reference, validate_files
from updater.scores import ScorePublication, ScoreUpdater
from updater.storage import LocalStore


class ReplayTests(unittest.TestCase):
    def setUp(self):
        hashes = {name: digest(name.encode()) for name in replaydata.LABEL_TABLES}
        provenance = dict(region="tw", master=dict(version="m", tables={k: dict(sha256=v) for k, v in hashes.items()}),
                          deck=dict(commit="a" * 40))
        chart = dict(scoreId=1, asset=dict(key="score", sha256=digest(b"score")))
        self.songs = [dict(id=1, bgm=dict(length=dict(lengthMs=1234)), charts=[chart])]
        doc = dict(songs=self.songs, master=dict(example=[]), charts=[dict(chart, notes=dict(id=[1]))], provenance=provenance)
        labels = replaydata.labels({key: [] for key in hashes}, hashes, provenance)
        self.files, self.manifest = replaydata.bundle(doc, label_source=labels)
        self.pointer = reference(self.files, 1)

    def test_missing_corrupt_or_extra_file_and_mismatched_chart(self):
        validate_files(self.files, self.pointer, self.songs)
        for name in self.files:
            files = self.files.copy()
            files.pop(name)
            with self.assertRaises(IntegrityError):
                validate_files(files, self.pointer, self.songs)
            files[name] = b"wrong"
            with self.assertRaises(IntegrityError):
                validate_files(files, self.pointer, self.songs)
        with self.assertRaises(IntegrityError):
            validate_files(dict(self.files, unexpected=b"extra"), self.pointer, self.songs)
        self.manifest["charts"][0]["musicLengthMs"] += 1
        self.files["manifest.json"] = encode(self.manifest)
        with self.assertRaises(IntegrityError):
            validate_files(self.files, reference(self.files, 1), self.songs)

    def test_engine_must_match_pinned_model(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "build-info.json").write_bytes(encode(dict(kind="wasm", module="replay", commit="other")))
        with self.assertRaisesRegex(deckdata.DeckDataError, "commit"):
            Replay(musicdata.Deck(aptitude=False), root)

    def test_invalid_length_or_asset_binding(self):
        for value in (True, -1, 0, 4000):
            self.songs[0]["bgm"]["length"]["lengthMs"] = value
            with self.assertRaises(IntegrityError):
                validate_files(self.files, self.pointer, self.songs)
        self.songs[0]["bgm"]["length"]["lengthMs"] = 1234
        self.songs[0]["charts"][0]["asset"]["sha256"] = digest(b"other")
        with self.assertRaises(IntegrityError):
            validate_files(self.files, self.pointer, self.songs)

    def test_nine_file_build_and_legacy_opt_in(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        commit = "a" * 40
        engine_dirs = []
        for module, prefix in (("replay", "engine"), ("recommend", "recommend")):
            pkg = root / module
            (pkg / "web").mkdir(parents=True)
            js = f"// {module}\n".encode()
            wasm = b"\x00asm\x01\x00\x00\x00test"
            (pkg / "web" / f"ournotes_{module}_wasm.js").write_bytes(js)
            (pkg / "web" / f"ournotes_{module}_wasm_bg.wasm").write_bytes(wasm)
            (pkg / "build-info.json").write_bytes(encode(dict(
                kind="wasm", module=module, commit=commit,
                files={f"web/ournotes_{module}_wasm.js": digest(js),
                       f"web/ournotes_{module}_wasm_bg.wasm": digest(wasm)})))
            engine_dirs.append(pkg)
        deck_model = {"commit": commit, "name": "ournotes-deck"}
        hashes = {name: digest(name.encode()) for name in replaydata.LABEL_TABLES}
        provenance = dict(region="tw", master=dict(version="m", tables={k: dict(sha256=v) for k, v in hashes.items()}),
                          deck=deck_model, exporter=dict(version="0.2.7"), client=dict(versionName="1"))
        songs = [dict(id=1, bgm=dict(length=dict(lengthMs=1234)),
                      charts=[dict(scoreId=1, difficulty="easy", asset=dict(key="k", sha256=digest(b"score")))])]
        doc = dict(format=musicdata.FORMAT, songs=songs, deck=dict(model=deck_model), provenance=provenance,
                   bands=[], characters=[], tags=[])
        tables = {name: [] for name, _ in deckdata.TABLES}
        for name in replaydata.LABEL_TABLES:
            tables[name] = []
        raw_doc = deckdata.encode(doc)
        snapshot = SimpleNamespace(tables=tables, shas=hashes)
        records = [dict(songs[0]["charts"][0], asset=dict(key="k", sha256=digest(b"score")),
                        notes=dict(id=[1, 2], op=[1, 20], timeMs=[100, 200]))]
        pub = SimpleNamespace(blob=lambda data, mime: {"data": data, "mime": mime})

        replay = Replay(SimpleNamespace(info=lambda: deck_model), *engine_dirs)
        built_raw, refs = replay.build(pub, raw_doc, snapshot, records)
        self.assertEqual(len(refs), 9)
        self.assertFalse(any(name.startswith("charts/") for name in refs))
        built_doc = json.loads(built_raw)
        self.assertEqual(built_doc["replay"]["charts"], 1)
        files = {name: ref["data"] for name, ref in refs.items()}
        provenance_checked = validate_files(files, built_doc["replay"], songs)
        self.assertEqual(provenance_checked["replay"]["musicLengthsMs"], {"1": 1234})
        manifest = json.loads(files["manifest.json"])
        self.assertEqual((manifest["charts"], manifest["chartCount"]), ([], 1))

        # Tampering with embedded chart count or scoreId set fails validation.
        bad_deck = json.loads(files["deck-data.json"])
        bad_deck["charts"][0]["scoreId"] = 999
        bad_files = dict(files, **{"deck-data.json": deckdata.encode(bad_deck)})
        bad_manifest = dict(manifest, deckData=dict(manifest["deckData"], sha256=digest(bad_files["deck-data.json"]),
                                                    bytes=len(bad_files["deck-data.json"])))
        bad_files["manifest.json"] = encode(bad_manifest)
        with self.assertRaises(IntegrityError):
            validate_files(bad_files, reference(bad_files, 1), songs)

        legacy_doc, legacy_refs = replay.build(pub, raw_doc, snapshot, records, include_chart_files=True)
        self.assertEqual(len(legacy_refs), 10)
        self.assertIn("charts/1.json", legacy_refs)
        self.assertNotEqual(json.loads(legacy_doc)["replay"]["sha256"], built_doc["replay"]["sha256"])


@unittest.skipUnless(os.environ.get("MOENOTES_REPLAY_ROOT"), "Set MOENOTES_REPLAY_ROOT to the TW inputs and WASM packages")
class ReplaySnapshotTests(unittest.TestCase):
    def test_offline_upgrade_interrupt_resume_and_verify(self):
        root = Path(os.environ["MOENOTES_REPLAY_ROOT"])
        packages = root / "replay-engines"
        deck = musicdata.Deck(aptitude=False)
        replay = Replay(deck, *(packages / f"ournotes-{kind}-wasm-v0.0.12.tar.gz" for kind in ("replay", "recommend")),
                        include_chart_files=True)
        encoder = MusicEncoder(deck, bgm=True, replay=replay)
        base = LocalStore(root / "bgm-trial")
        store = LocalStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        read, write = store.read, store.write
        write(ScorePublication.current, base.read(ScorePublication.current)[0])
        store.read = lambda key: read(key) or base.read(key)
        prior = ScorePublication(store).revision

        def run(verify=False):
            return ScoreUpdater(store, MasterData(root / "deck-mirror", deck=True), encoder, verify=verify).replay()

        def interrupt(key, data, expected=None):
            if key == ScorePublication.current:
                raise OSError("interrupted")
            write(key, data, expected)

        with patch.object(store, "write", side_effect=interrupt), patch.object(deckdata, "chart_record", wraps=deckdata.chart_record) as parse:
            with self.assertRaisesRegex(OSError, "interrupted"):
                run()
            self.assertEqual(parse.call_count, 404)
        self.assertEqual(ScorePublication(store).revision, prior)
        with patch.object(deck, "stats", side_effect=AssertionError("recomputed deck")), patch.object(replay, "build", side_effect=AssertionError("rebuilt bundle")):
            resumed = run(verify=True)
            self.assertEqual((resumed["document_hits"], resumed["documents"], resumed["failures"]), (2, 0, []))
            repeat = run()
            self.assertEqual((repeat["gets"], repeat["puts"], repeat["revision"]), (2, 0, resumed["revision"]))
        pub = ScorePublication(store)
        doc = pub.languages["zh-tw"]["document"]
        self.assertEqual(doc["file"]["sha256"], "a3ece2a7cdb502f455b52d40ac3a1286b7a4eaa7471396e6c546f7baccaf0864")
        self.assertEqual(len(doc["replay_files"]), 413)
        tw = json.loads(pub.load(doc["file"]))
        self.assertEqual(tw["replay"]["charts"], 404)
        self.assertEqual(tw["replay"]["sha256"], "4a003ce38cc5ad52b2bd43d7db409c9e5f264de3390a29d22f41ac48e7f56439")
