"""Set MOENOTES_JACKET_SNAPSHOT to a local TW jacket store to replay the verified release offline."""
import io
import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from updater.jackets import JacketEncoder
from updater.publication import CURRENT, Publication, digest, encode, music_input_id
from updater.storage import LocalStore
from updater.texture import DELTA


SNAPSHOT = os.environ.get("MOENOTES_JACKET_SNAPSHOT")
CATALOGS = {
    "zh-cn": ("zh-Hans", "163ee9eb7a12025d9b4e085d3829ad8484e77d955e2ffd76fdefe1d1028edc55"),
    "zh-tw": ("zh-Hant", "0d90dc60bf4c762e84b845422acd09657979624a7f6572a432bea3953521ead6"),
}
# Absent from the 1.1.0.104.a8170ed6 music-data build, including its placeholder.
ADDITIONS = {
    "jacket_temporary", "jkt_001_100099", "jkt_001_100120", "jkt_001_100201", "jkt_002_100116",
    "jkt_003_100117", "jkt_004_100077", "jkt_004_100119", "jkt_005_100086",
}


@unittest.skipUnless(SNAPSHOT, "Set MOENOTES_JACKET_SNAPSHOT to replay the saved TW store")
class JacketSnapshotTests(unittest.TestCase):
    def test_tw_jacket_release(self):
        root = Path(SNAPSHOT)
        self.assertTrue((root / CURRENT).is_file(), "Expected a published jacket store")
        original = Publication(LocalStore(root))
        for language, (locale, catalog) in CATALOGS.items():
            scope = original.languages[language]
            source = scope["source"]
            self.assertEqual((source["region"], source["locale"]), ("tw", locale))
            self.assertEqual(source["resource_version"], "1.3.0.102.2f6b8331")
            self.assertEqual(source["catalog_sha256"], catalog)
            self.assertEqual(scope["failures"], {})
            self.assertEqual(len(scope["entries"]), 204)
            self.assertTrue(all(not e["fallback"] and e["source"] == source for e in scope["entries"].values()))

        rows = original.languages["zh-tw"]["entries"]
        simplified = original.languages["zh-cn"]["entries"]
        self.assertEqual(rows.keys(), simplified.keys())
        directory = self.enterContext(tempfile.TemporaryDirectory())
        cache = Publication(LocalStore(Path(directory)))
        encoder = JacketEncoder()
        hashes = {}
        for key, row in rows.items():
            with self.subTest(key=key):
                asset = row["asset"]
                self.assertEqual(asset, simplified[key]["asset"])
                self.assertEqual(row.get("music"), simplified[key].get("music"))
                original.verify(asset)
                if key.startswith("Image/Jacket/small/"):
                    self.assertNotIn("music", row)
                    continue
                music = row["music"]
                self.assertEqual(music["input"], music_input_id(asset))
                base = original.load_texture({k: v for k, v in asset.items() if k != "music_texture"})
                reference = original.load_texture(asset)
                stored = cache.store_texture(base, reference)
                self.assertEqual(stored["media_type"], DELTA)
                self.assertLess(stored["bytes"], len(reference))
                base_ref = cache.blob(base, "image/png")
                recovered = cache.load_texture(dict(texture=asset["texture"], files={"base.png": base_ref}, music_texture=stored))
                with Image.open(io.BytesIO(reference)) as expected, Image.open(io.BytesIO(recovered)) as actual:
                    self.assertEqual(actual.size, expected.size)
                    self.assertTrue(actual.convert("RGBA").tobytes() == expected.convert("RGBA").tobytes())
                webp = encoder.convert(recovered)
                self.assertEqual(digest(webp), digest(original.load(music["file"])))
                hashes[key.removeprefix("Image/Jacket/")] = digest(webp)

        self.assertEqual(len(hashes), 102)
        self.assertEqual(digest(encode(hashes)), "955c0e4c840a668fe5220a0274e399d6a5761f9a7e7a8a34b61bcb211890f8f5")
        legacy = {name: sha for name, sha in hashes.items() if name not in ADDITIONS}
        self.assertEqual(len(legacy), 93)
        self.assertEqual(digest(encode(legacy)), "6932d77bd57526cf6a0f72cb8d24e817314600610a813728a3b1c4c23a8b89fa")
        self.assertEqual(original.metrics["puts"], 0)
