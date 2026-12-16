import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import boto3
from moto import mock_aws
from PIL import Image

from updater.jackets import JacketEncoder
from updater.pipeline import ConflictDuringBuild, SOURCES, Updater
from updater.publication import CURRENT, IntegrityError, Publication, digest, encode, music_input_id, object_key, version_key
from updater.source import SourceError
from updater.storage import Conflict, LocalStore, S3Store


KEY = "Image/Jacket/jkt_001_100001"
SMALL = "Image/Jacket/small/jkt_001_100001"
# Public release history: delayed KR update, then a shared release; JP republished a number.
SHARED = "1.3.0.102.2f6b8331"
KR_ONLY = "1.3.0.101.ceab2290"
JP_HASHES = ("a3aa613dd7974f2678b49b40d933e7b5", "34d268f190473ff6e4faf541bd8f755e")


def png(seed, size=(512, 416)):
    out = io.BytesIO()
    Image.new("RGBA", size, (seed, 131, 77, 255)).save(out, format="PNG")
    return out.getvalue()


class Replay:
    def __init__(self):
        self.size = (512, 416)
        self.versions = {"tw": SHARED, "kr": KR_ONLY, "en": SHARED, "jp": "1.1.0.400"}
        self.jp_hash = JP_HASHES[0]
        self.seeds = {KEY: 12, SMALL: 25}
        self.reject = set()
        self.offline = set()
        self.requests = []
        self.work = []
        self.stable = ["hk-tw-mo", "jp", "en", "kr"]

    def plan(self, region, locale, known=None):
        self.requests.append((region, locale))
        if region in self.offline:
            raise SourceError("offline")
        self.region = region
        name = "hk-tw-mo" if region == "tw" else region
        revision = self.jp_hash if region == "jp" else None
        probe = digest(encode([region, locale, self.versions[region], revision, self.seeds]))
        if probe == known:
            return {"unchanged": True, "metadata_region": name}
        origin = dict(region=region, locale=locale, resource_version=self.versions[region],
                      resource_hash=revision, metadata_region=name, probe=probe, snapshot=probe)
        self.items = {}
        for key, seed in self.seeds.items():
            bundle = digest(encode([region, revision, key, seed]))
            self.items[key] = dict(key=key, identity=digest(encode([bundle, "png/1"])),
                                   dependencies=[bundle], profile="png/1")
        return dict(source=origin, items=list(self.items.values()))

    def extract(self, key):
        self.work.append((self.region, key))
        if (self.region, key) in self.reject:
            raise SourceError("network")
        image = png(self.seeds[key], self.size)
        with Image.open(io.BytesIO(image)) as source:
            out = io.BytesIO()
            source.save(out, format="WEBP", lossless=True)
        files = [dict(data=data, bytes=len(data), sha256=digest(data), name=f"jacket.{ext}", media_type=f"image/{ext}")
                 for ext, data in [("png", image), ("webp", out.getvalue())]]
        dependency = self.items[key]["dependencies"][0]
        return dict(texture=digest(image), files=files,
                    inputs=[dict(id=dependency, plain_sha256=dependency, download_sha256=dependency)])

    def finish(self):
        return dict(stable=self.stable)


class AstcReplay(Replay):
    block = bytes.fromhex("2ff3818108053243c13628181091dd18")

    def __init__(self):
        super().__init__()
        self.size = (8, 8)

    def extract(self, key):
        result = super().extract(key)
        if key == KEY:
            result["astc"] = dict(data=self.block, bytes=len(self.block), sha256=digest(self.block),
                                  metadata=dict(width=8, height=8, format=57))
        return result


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.store = LocalStore(self.root)
        self.encoder = JacketEncoder()
        self.source = Replay()

    def build(self, *languages, **options):
        self.source.work.clear()
        return Updater(self.store, self.encoder, **options).run(self.source, languages or ["zh-cn"])

    def entries(self, language="zh-cn"):
        return Publication(self.store).languages[language]["entries"]

    def test_five_language_replay_kr_skew_jp_revision_and_small_art(self):
        first = self.build(*SOURCES)
        self.assertEqual(self.source.requests, [("tw", "zh-Hans"), ("tw", "zh-Hant"), ("en", "en"), ("kr", "ko"), ("jp", "ja")])
        self.assertEqual(len(self.source.work), 8)
        self.assertEqual(first["conversions"], 1)
        self.assertNotIn("music", self.entries()[SMALL])
        self.assertEqual(self.entries("ko-kr")[KEY]["source"]["resource_version"], KR_ONLY)
        self.assertEqual(self.entries("en-us")[KEY]["source"]["resource_version"], SHARED)
        self.source.jp_hash = JP_HASHES[1]
        self.source.versions["kr"] = SHARED
        second = self.build(*SOURCES)
        self.assertNotEqual(first["revision"], second["revision"])
        self.assertEqual(self.source.work, [("jp", KEY), ("jp", SMALL)])
        self.assertEqual(self.entries("ja-jp")[KEY]["source"]["resource_hash"], JP_HASHES[1])
        self.assertEqual(self.entries("ko-kr")[KEY]["source"]["resource_version"], SHARED)
        self.assertEqual(second["conversions"], 0)
        third = self.build(*SOURCES)
        self.assertEqual((third["gets"], third["puts"], third["conversions"], self.source.work), (2, 0, 0, []))
        entry = self.entries()[KEY]
        with Image.open(io.BytesIO(self.store.read(object_key(entry["music"]["file"]))[0])) as image:
            self.assertEqual(image.size, (320, 260))

    def test_debug_fail_fast_stops_after_configured_source_failure_sample(self):
        self.source.reject.update({("tw", KEY), ("tw", SMALL)})
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1", "MOENOTES_UPDATER_DEBUG_FAIL_FAST": "2"}):
            with self.assertRaisesRegex(IntegrityError, "Diagnostic fail-fast after 2 jacket source failures"):
                self.build()
        self.assertEqual(self.source.work, [("tw", KEY), ("tw", SMALL)])
        self.assertIsNone(self.store.read(CURRENT))

    def test_failed_derived_stage_only_retries_music(self):
        with patch.object(self.encoder, "convert", side_effect=ValueError("fixture")):
            first = self.build()
        self.assertEqual(first["failures"][0]["stage"], "music")
        self.assertIn("asset", self.entries()[KEY])
        self.assertNotIn("music", self.entries()[KEY])
        repaired = self.build()
        self.assertEqual((repaired["failures"], self.source.work, repaired["conversions"]), ([], [], 1))
        self.encoder.recipe = dict(self.encoder.recipe, stage="test/2")
        changed = self.build()
        self.assertEqual((self.source.work, changed["conversions"]), ([], 1))
        self.assertNotEqual(repaired["revision"], changed["revision"])

    def test_astc_decode_failure_publishes_main_image_and_retries_only_affected_key(self):
        self.source = AstcReplay()
        with patch.object(self.encoder, "music_input", side_effect=ValueError("decode")):
            first = self.build("zh-cn", "zh-tw")
        self.assertTrue(first["published"])
        self.assertEqual([f["stage"] for f in first["failures"]], ["music_decode"] * 2)
        self.assertEqual(first["conversions"], 0)
        self.assertEqual(self.source.work, [("tw", KEY), ("tw", SMALL)])
        entry = self.entries()[KEY]
        self.assertNotIn("music", entry)
        self.assertEqual(len(entry["asset"]["files"]), 2)
        repaired = self.build("zh-cn", "zh-tw")
        self.assertEqual(repaired["failures"], [])
        self.assertEqual(self.source.work, [("tw", KEY)])
        self.assertEqual(entry["asset"]["files"], self.entries()[KEY]["asset"]["files"])
        self.assertNotIn("music_decode_error", self.entries()[KEY]["asset"])
        self.assertEqual(repaired["conversions"], 1)

    def test_astc_encode_retry_uses_compatible_png_without_bundle_or_raw_texture(self):
        self.source = AstcReplay()
        with patch.object(self.encoder, "convert", side_effect=OSError("codec")):
            result = self.build()
        self.assertEqual(result["failures"][0]["stage"], "music")
        asset = self.entries()[KEY]["asset"]
        self.assertNotEqual(asset["music_texture"]["sha256"], asset["texture"])
        with patch.object(self.source, "extract", side_effect=AssertionError("unexpected download")):
            self.assertEqual(self.build()["failures"], [])
        music = self.entries()[KEY]["music"]
        self.assertEqual(music["input"], music_input_id(asset))
        self.assertEqual(music["file"]["sha256"], "b3fad91bda0ef8f5a8bb16cfd8c31a654e2ec5a3d396b1d88403967b5cd56b59")
        self.assertFalse(any(p.name.startswith(digest(AstcReplay.block)) for p in self.root.rglob("*")))
        self.assertEqual(self.build()["puts"], 0)

    def test_prior_png_checkpoint_can_be_reused_and_reencoded(self):
        self.source = AstcReplay()
        with patch("updater.publication.pack_delta", return_value=None):
            first = self.build()
        old = self.entries()[KEY]
        self.assertEqual(old["asset"]["music_texture"]["media_type"], "image/png")
        self.assertEqual(self.build(verify=True)["revision"], first["revision"])
        self.encoder.recipe = dict(self.encoder.recipe, stage="test/reencode")
        result = self.build()
        self.assertEqual((self.source.work, result["conversions"], result["failures"]), ([], 1, []))
        self.assertEqual(self.entries()[KEY]["music"]["file"], old["music"]["file"])

    def test_corrupt_delta_does_not_advance_pointer(self):
        self.source = AstcReplay()
        first = self.build()
        ref = self.entries()[KEY]["asset"]["music_texture"]
        self.assertIn("rgba_sha256", ref)
        (self.root / object_key(ref)).write_bytes(b"x" * ref["bytes"])
        self.encoder.recipe = dict(self.encoder.recipe, stage="test/reencode")
        with self.assertRaises(IntegrityError):
            self.build()
        with self.assertRaises(IntegrityError):
            self.build(verify=True)
        self.assertEqual(Publication(self.store).revision, first["revision"])

    def test_changed_dependency_deletion_and_unselected_language(self):
        self.build("zh-cn", "en-us")
        old = self.entries("en-us")
        self.source.seeds[KEY] = 244
        del self.source.seeds[SMALL]
        updated = self.build()
        self.assertEqual(self.source.work, [("tw", KEY)])
        self.assertEqual(updated["conversions"], 1)
        self.assertNotIn(SMALL, self.entries())
        self.assertEqual(old, self.entries("en-us"))

    def test_native_failure_keeps_previous_and_retries_at_same_version(self):
        self.build("ja-jp")
        old = self.entries("ja-jp")[KEY]
        self.source.seeds[KEY] = 127
        self.source.reject.add(("jp", KEY))
        result = self.build("ja-jp", allow_tw_ja=True)
        self.assertEqual(old, self.entries("ja-jp")[KEY])
        self.assertNotIn(("tw", "ja"), self.source.requests)
        self.assertEqual(result["failures"][0]["stage"], "extract")
        self.source.reject.clear()
        self.assertEqual(self.build("ja-jp")["failures"], [])
        self.assertEqual(self.source.work, [("jp", KEY)])
        self.assertNotEqual(self.entries("ja-jp")[KEY], old)

    def test_opt_in_fallback_is_marked_and_never_completes_jp(self):
        self.source.reject.add(("jp", KEY))
        self.build("ja-jp")
        self.assertNotIn(KEY, self.entries("ja-jp"))
        result = self.build("ja-jp", allow_tw_ja=True)
        row = self.entries("ja-jp")[KEY]
        self.assertTrue(row["fallback"])
        self.assertEqual(row["source"]["region"], "tw")
        self.assertEqual(len(result["failures"]), 1)
        self.source.reject.clear()
        repaired = self.build("ja-jp", allow_tw_ja=True)
        self.assertEqual(repaired["failures"], [])
        row = self.entries("ja-jp")[KEY]
        self.assertFalse(row["fallback"])
        self.assertEqual(row["source"]["region"], "jp")

    def test_old_fallback_thumbnail_never_masquerades_as_a_native_result(self):
        self.source.reject.add(("jp", KEY))
        self.build("ja-jp", allow_tw_ja=True)
        fallback = self.entries("ja-jp")[KEY]
        self.source.reject.clear()
        self.source.seeds[KEY] = 134
        with patch.object(self.encoder, "convert", side_effect=ValueError("codec")):
            for _ in range(2):
                result = self.build("ja-jp", allow_tw_ja=True)
                self.assertEqual(result["failures"][0]["stage"], "music")
                native = self.entries("ja-jp")[KEY]
                self.assertFalse(native["fallback"])
                self.assertNotIn("music", native)
                held = native["previous_music"]
                self.assertTrue(held["fallback"])
                self.assertEqual(held["source"], fallback["source"])
                self.assertEqual(held["music"], fallback["music"])
            self.build("ja-jp")
            self.assertNotIn("previous_music", self.entries("ja-jp")[KEY])
        self.assertEqual(self.build("ja-jp")["failures"], [])
        restored = self.entries("ja-jp")[KEY]
        self.assertNotIn("previous_music", restored)
        self.assertEqual(restored["music"]["input"], restored["asset"]["texture"])

    def test_damaged_retained_result_cannot_advance_pointer(self):
        first = self.build("ja-jp")
        ref = self.entries("ja-jp")[KEY]["music"]["file"]
        (self.root / object_key(ref)).unlink()
        self.source.seeds[KEY] = 76
        self.source.reject.add(("jp", KEY))
        with self.assertRaises(IntegrityError):
            self.build("ja-jp")
        self.assertEqual(Publication(self.store).revision, first["revision"])

    def test_verify_checks_unselected_scope_before_writing_a_new_pointer(self):
        first = self.build("ja-jp")
        ref = self.entries("ja-jp")[KEY]["music"]["file"]
        (self.root / object_key(ref)).write_bytes(b"bad")
        self.source.seeds[KEY] = 76
        with self.assertRaises(IntegrityError):
            self.build("ko-kr", verify=True)
        self.assertEqual(Publication(self.store).revision, first["revision"])

    def test_catalog_failure_is_not_removal(self):
        first = self.build("ko-kr")
        self.source.offline.add("kr")
        result = self.build("ko-kr")
        self.assertEqual(result["revision"], first["revision"])
        self.assertEqual(result["failures"][0]["stage"], "catalog")
        self.assertIn(KEY, self.entries("ko-kr"))

    def test_all_failed_first_build_does_not_publish_empty_index(self):
        self.source.reject = {("tw", k) for k in self.source.seeds}
        self.assertFalse(self.build()["published"])
        self.assertIsNone(self.store.read(CURRENT))

    def test_source_changes_before_publication_leave_reusable_checkpoints(self):
        self.source.stable.remove("hk-tw-mo")
        with self.assertRaises(ConflictDuringBuild):
            self.build()
        self.assertIsNone(self.store.read(CURRENT))
        self.source.stable.append("hk-tw-mo")
        result = self.build()
        self.assertEqual((self.source.work, result["conversions"]), ([], 0))
        self.assertTrue(result["published"])

    def test_corrupt_object_and_bad_manifest_stop_verification(self):
        first = self.build()
        ref = self.entries()[KEY]["music"]["file"]
        (self.root / object_key(ref)).write_bytes(b"x" * ref["bytes"])
        with self.assertRaises(IntegrityError):
            self.build(verify=True)
        self.assertEqual(Publication(self.store).revision, first["revision"])
        (self.root / version_key(first["revision"])).write_bytes(b"{}")
        with self.assertRaises(IntegrityError):
            self.build()

    def test_conflicting_immutable_object_is_not_overwritten(self):
        data = png(self.source.seeds[KEY])
        key = object_key(dict(sha256=digest(data), media_type="image/png"))
        self.store.write(key, b"wrong")
        with self.assertRaises(IntegrityError):
            self.build()
        self.assertEqual(self.store.read(key)[0], b"wrong")
        self.assertIsNone(self.store.read(CURRENT))

    @mock_aws
    def test_s3_pointer_interruption_empty_runner_and_competing_writer(self):
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="isolated-test")
        self.store = S3Store(client, "isolated-test", "pilot/jackets")
        first = self.build()
        self.source.seeds[KEY] = 93
        write = self.store.write

        def interrupt(key, data, expected=None):
            if key == CURRENT:
                raise OSError("interrupted")
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=interrupt), self.assertRaises(OSError):
            self.build()
        self.assertEqual(Publication(self.store).revision, first["revision"])
        stale = Updater(self.store, self.encoder)
        self.store = S3Store(client, "isolated-test", "pilot/jackets")
        second = self.build()
        self.assertEqual((self.source.work, second["conversions"]), ([], 0))
        self.assertNotEqual(first["revision"], second["revision"])
        with self.assertRaises(Conflict):
            stale.run(Replay(), ["en-us"])
        self.assertEqual(Publication(self.store).revision, second["revision"])
        no_op = self.build()
        self.assertEqual((no_op["gets"], no_op["puts"], no_op["conversions"]), (2, 0, 0))
        objects = client.list_objects_v2(Bucket="isolated-test")["Contents"]
        self.assertTrue(all(obj["Key"].startswith("pilot/jackets/") for obj in objects))
        self.assertNotIn(self.temp, json.dumps(self.entries()))
