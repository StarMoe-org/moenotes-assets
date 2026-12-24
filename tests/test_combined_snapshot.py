"""Replay a TW cold build with MOENOTES_ALL_SNAPSHOT pointing to first.json, repeat.json and store/."""
import io
import json
import os
import unittest
from collections import Counter
from pathlib import Path

from PIL import Image

from updater.publication import Publication, digest, encode, music_input_id, object_key
from updater.scores import ScorePublication, original
from updater.storage import LocalStore
from updater.texture import DELTA


ALL = os.environ.get("MOENOTES_ALL_SNAPSHOT")
JACKETS = os.environ.get("MOENOTES_JACKET_SNAPSHOT")
SCORES = os.environ.get("MOENOTES_SCORE_SNAPSHOT")


@unittest.skipUnless(ALL and JACKETS and SCORES, "Set the combined, jacket and score snapshot paths")
class CombinedSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(ALL)
        for path in (self.root / "store", Path(JACKETS), Path(SCORES) / "trial"):
            self.assertTrue((path / "published").is_dir())
        store = LocalStore(self.root / "store")
        self.images = Publication(store)
        self.scores = ScorePublication(store)

    def test_cold_and_warm_reports_match_the_two_publications(self):
        first = json.loads((self.root / "first.json").read_bytes())
        again = json.loads((self.root / "repeat.json").read_bytes())
        inputs = Counter()
        for pub, count, conversions in ((self.images, 204, 102), (self.scores, 424, 404)):
            self.assertEqual(set(pub.languages), {"zh-cn", "zh-tw"})
            for scope in pub.languages.values():
                self.assertFalse(scope["failures"])
                self.assertEqual(len(scope["entries"]), count)
                for entry in scope["entries"].values():
                    source, = entry["asset"]["inputs"]
                    inputs[source["id"]] += 1
            self.assertTrue(pub.languages["zh-cn"]["entries"].keys() == pub.languages["zh-tw"]["entries"].keys())
            for report, cold in ((first, True), (again, False)):
                item = report["collections"][pub.collection]
                self.assertEqual(report["failures"], [])
                self.assertEqual(item["revision"], pub.revision)
                self.assertEqual(item["published"], cold)
                self.assertEqual(item["conversions"], conversions if cold else 0)
                if not cold:
                    self.assertEqual((item["gets"], item["puts"], item["written_bytes"]), (2, 0, 0))
        self.assertEqual(Counter(inputs.values()), {2: 628})
        self.assertEqual((first["catalog_refreshes"], first["downloads"], first["extractions"]), (2, len(inputs), len(inputs)))
        self.assertEqual((again["catalog_refreshes"], again["downloads"], again["extractions"], again["download_bytes"]),
                         (0, 0, 0, 0))
        self.assertEqual(first["collections"]["scores"]["documents"], 2)
        self.assertEqual(again["collections"]["scores"]["documents"], 0)

    def test_public_outputs_match_standalone_builds_across_texture_storage_formats(self):
        old = Publication(LocalStore(Path(JACKETS)))
        reference = ScorePublication(LocalStore(Path(SCORES) / "trial"))
        self.assertEqual(self.scores.revision, reference.revision)
        self.scores.validate(self.scores.languages, verify=True, changed=False)
        seen = set()
        for language in ("zh-cn", "zh-tw"):
            new = self.images.languages[language]
            previous = old.languages[language]
            scores = self.scores.languages[language]
            self.assertEqual(new["source"], previous["source"])
            self.assertEqual(new["source"]["catalog_sha256"], scores["source"]["catalog_sha256"])
            self.assertEqual(new["entries"].keys(), previous["entries"].keys())
            for key, entry in new["entries"].items():
                prior = previous["entries"][key]
                self.assertFalse(entry["fallback"])
                asset = entry["asset"]
                for field in ("identity", "profile", "inputs", "texture", "files"):
                    self.assertEqual(asset[field], prior["asset"][field], key)
                for ref in asset["files"].values():
                    self.images.verify({"file": ref})
                if "music" not in prior:
                    self.assertNotIn("music", entry)
                    continue
                self.assertEqual(entry["music"]["file"], prior["music"]["file"], key)
                self.assertEqual(entry["music"]["input"], music_input_id(asset))
                self.assertEqual(asset["music_texture"]["media_type"], DELTA)
                self.assertEqual(asset, self.images.languages["zh-tw"]["entries"][key]["asset"])
                if key not in seen:
                    seen.add(key)
                    self.assertEqual(self.images.load(entry["music"]["file"]), old.load(prior["music"]["file"]))
                    with Image.open(io.BytesIO(old.load_texture(prior["asset"]))) as before, \
                            Image.open(io.BytesIO(self.images.load_texture(asset))) as after:
                        self.assertEqual(before.size, after.size)
                        self.assertTrue(before.convert("RGBA").tobytes() == after.convert("RGBA").tobytes(), key)
            songs = json.loads(self.scores.load(scores["document"]["file"]))["songs"]
            self.assertEqual(len(songs), 101)
            for song in songs:
                self.assertIn("music", new["entries"]["Image/Jacket/" + song["jacket"]])
                self.assertEqual(len(song["charts"]), 4)
                for chart in song["charts"]:
                    asset = scores["entries"][chart["asset"]["key"]]["asset"]
                    self.assertEqual(chart["asset"]["sha256"], original(asset)["sha256"])
        self.assertEqual(len(seen), 102)
        self.assertTrue(all(pub.metrics["puts"] == 0 for pub in (self.images, self.scores, old, reference)))

    def test_all_checkpoints_and_objects_are_reachable(self):
        root = self.root / "store"
        expected = {}

        def include(stage, record):
            identity = (stage, record["identity"])
            self.assertEqual(expected.setdefault(identity, record), record)
        for pub in (self.images, self.scores):
            for scope in pub.languages.values():
                for entry in scope["entries"].values():
                    stage = "base" if pub is self.images else "score"
                    include(stage, entry["asset"])
                    if "music" in entry:
                        include("music", entry["music"])
                for record in scope.get("facts", {}).values():
                    include("facts", record)
                if "document" in scope:
                    include("document", scope["document"])
        actual = {(f.parent.name, f.stem) for f in (root / "state").glob("*/*.json")}
        self.assertEqual(actual, set(expected))
        self.assertEqual(len(actual), 1136)
        objects = set()
        for (stage, identity), record in expected.items():
            saved = json.loads((root / "state" / stage / (identity + ".json")).read_bytes())
            self.assertEqual(saved["record"], record)
            self.assertEqual(digest(encode(record)), saved["sha256"])
            objects.update(object_key(ref) for ref in record.get("files", {}).values())
            objects.update(object_key(record[k]) for k in ("file", "raw", "music_texture") if k in record)
        paths = list((root / "store").glob("*/*"))
        self.assertEqual({p.relative_to(root).as_posix() for p in paths}, objects)
        for path in paths:
            self.assertEqual(path.name.split(".")[0], digest(path.read_bytes()))
