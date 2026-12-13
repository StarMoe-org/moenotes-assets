import json
import os
import tempfile
import unittest
from pathlib import Path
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


@unittest.skipUnless(os.environ.get("MOENOTES_REPLAY_ROOT"), "Set MOENOTES_REPLAY_ROOT to the TW inputs and WASM packages")
class ReplaySnapshotTests(unittest.TestCase):
    def test_offline_upgrade_interrupt_resume_and_verify(self):
        root = Path(os.environ["MOENOTES_REPLAY_ROOT"])
        packages = root / "replay-engines"
        deck = musicdata.Deck(aptitude=False)
        replay = Replay(deck, *(packages / f"ournotes-{kind}-wasm-v0.0.12.tar.gz" for kind in ("replay", "recommend")))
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
