import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from updater.assets import (AssetPublication, AssetUpdater, CatalogAssetUpdater, check_inventory, check_output,
                            is_story_text_table, is_story_text_table_key, selection)
from updater.pipeline import SOURCES
from updater.publication import IntegrityError, digest, encode, object_key
from updater.source import SourceError
from updater.storage import LocalStore


ROWS = [("audio", "Cri/", "Cri/Sound/a"), ("text", "Text/", "Text/b"), ("text", "Text/", "Text/c")]


class Media:
    def __init__(self):
        self.content = {key: key.encode() for _, _, key in ROWS}
        self.work = []
        self.wrong = False

    def plan_assets(self, region, locale, converter, prefix, keys, known):
        items = []
        for key in keys:
            sha = digest(self.content[key])
            items.append(dict(key=key, profile=converter, identity=digest(encode([key, converter, sha])), dependencies=[sha]))
        probe = digest(encode([items, prefix, locale]))
        if known == probe:
            return dict(unchanged=True, metadata_region="hk-tw-mo")
        catalog = digest(b"different" if self.wrong and converter == "text" else b"catalog")
        return dict(items=items, source=dict(region=region, locale=locale, probe=probe, catalog_sha256=catalog,
                                           metadata_region="hk-tw-mo", snapshot=catalog))

    def extract(self, key):
        self.work.append(key)
        data = self.content[key]
        sha = digest(data)
        name, media = ("a.m4a", "audio/mp4") if key.startswith("Cri/") else ("b.txt", "text/plain; charset=utf-8")
        return dict(inputs=[dict(id=sha, plain_sha256=sha, download_sha256=sha)],
                    files=[dict(data=data, name=name, media_type=media, bytes=len(data), sha256=sha)])

    def finish(self):
        return dict(stable=["hk-tw-mo"])


class CatalogMedia:
    key = "Text/catalog"
    score = "Live/MusicScore/sample"

    story = "Adv/Episode/demo/demo-Text"
    story_mono = "Adv/Episode/demo/demo"

    def __init__(self):
        self.content = {self.key: b'{"catalog":true}'}
        self.probe = digest(b"catalog-probe")
        self.mismatch = False
        self.work = []
        self.errors = {}
        self.batches = []
        self.non_exempt_story = {self.story_mono: "UnityEngine.MonoBehaviour"}

    def plan_catalog(self, region, locale, known, *, skip_stories=False):
        metadata_region = "hk-tw-mo" if region == "tw" else region
        probe = digest(encode([self.probe, skip_stories]))
        if known == probe:
            return dict(unchanged=True, metadata_region=metadata_region)
        items = []
        for key, data in self.content.items():
            sha = digest(data)
            items.append(dict(key=key, converter="text", profile="text-profile",
                              identity=digest(encode([key, sha])), dependencies=[sha]))
        deferred = {"story_deferred": sorted(self.non_exempt_story)} if skip_stories else {}
        skipped = {reason: len(keys) for reason, keys in deferred.items()}
        total = len(items) + 1 + sum(skipped.values())
        types = dict.fromkeys([*self.content, self.score, *(key for keys in deferred.values() for key in keys)],
                              "UnityEngine.TextAsset")
        for key, resource_type in self.non_exempt_story.items():
            if key in types:
                types[key] = resource_type
        inventory = dict(catalog_keys=total + self.mismatch, assets=len(items), converters={"text": len(items)},
                         delegated={"jackets": 0, "scores": 1}, skipped=skipped,
                         delegated_keys={"jackets": [], "scores": [self.score]}, skipped_keys=deferred, types=types)
        return dict(source=dict(region=region, locale=locale, metadata_region=metadata_region,
                                catalog_sha256=digest(b"catalog"), snapshot="catalog", probe=probe),
                    catalog_keys=total, inventory=inventory, groups=[dict(converter="text", items=items)])

    def extract_many(self, keys):
        self.batches.append(keys)
        for key in keys:
            if key in self.errors:
                yield key, self.errors[key]
            else:
                yield key, self.extract(key)

    def extract(self, key):
        self.work.append(key)
        data = self.content[key]
        sha = digest(data)
        return dict(inputs=[dict(id=sha, plain_sha256=sha, download_sha256=sha)],
                    files=[dict(data=data, name="catalog.json", media_type="application/json",
                                bytes=len(data), sha256=sha)])

    def finish(self):
        return dict(stable=["hk-tw-mo"])


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.store = LocalStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.source = Media()

    def run_media(self, rows=ROWS, verify=False):
        return AssetUpdater(self.store, selection(rows), verify=verify).run(self.source, ["zh-tw", "zh-cn"])

    def test_pipeline_logs_language_and_asset_progress(self):
        diagnostics = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(diagnostics):
            self.run_media()
        output = diagnostics.getvalue()
        self.assertIn("pipeline.start pipeline=assets", output)
        self.assertIn("language.start pipeline=assets language=zh-tw region=tw locale=zh-Hant", output)
        self.assertIn("progress pipeline=assets region=tw locale=zh-Hant stage=extract converter=audio current=1 total=1", output)
        self.assertIn("pipeline.prepared pipeline=assets", output)
        self.assertIn("publication.activate.done pipeline=assets", output)

    def test_partial_change_and_removed_key(self):
        first = self.run_media()
        self.assertEqual((first["assets"], first["asset_hits"]), (3, 3))
        repeat = self.run_media(reversed(ROWS))
        self.assertEqual((repeat["gets"], repeat["puts"], repeat["revision"]), (2, 0, first["revision"]))
        self.source.content["Text/b"] = b"changed"
        self.source.work.clear()
        self.run_media(verify=True)
        self.assertEqual(self.source.work, ["Text/b"])
        self.assertEqual(self.run_media(ROWS[:2])["assets"], 0)
        self.assertNotIn("Text/c", AssetPublication(self.store).languages["zh-tw"]["entries"])
        self.assertEqual(self.run_media()["assets"], 0)

    def test_mixed_catalog_missing_output_wrong_type_and_damaged_blob(self):
        self.run_media()
        before = self.store.read(AssetPublication.current)
        self.source.content["Text/b"] = b"new"
        self.source.wrong = True
        with self.assertRaisesRegex(IntegrityError, "different catalogs"):
            self.run_media()
        self.source.wrong = False
        self.source.content["Text/b"] = b"updated"
        original = self.source.extract("Text/b")
        for files in ([], original["files"] * 2, [dict(original["files"][0], name="../b.txt")],
                      [dict(original["files"][0], media_type="audio/mp4")], [dict(original["files"][0], data=b"bad")]):
            with patch.object(self.source, "extract", return_value=dict(original, files=files)), self.assertRaises(IntegrityError):
                self.run_media()
        with patch.object(self.source, "extract", side_effect=SourceError("network")), self.assertRaises(IntegrityError):
            self.run_media()
        entry = AssetPublication(self.store).languages["zh-cn"]["entries"]["Cri/Sound/a"]
        key = object_key(entry["files"]["a.m4a"])
        self.store.write(key, b"bad", self.store.read(key)[1])
        with self.assertRaisesRegex(IntegrityError, "damaged"):
            self.run_media(verify=True)
        self.assertEqual(self.store.read(AssetPublication.current), before)

    def test_resume_after_interrupted_pointer_write(self):
        write = self.store.write

        def interrupt(key, data, expected=None):
            if key == AssetPublication.current:
                raise OSError("interrupted")
            write(key, data, expected)

        with patch.object(self.store, "write", side_effect=interrupt), self.assertRaises(OSError):
            self.run_media()
        self.assertIsNone(self.store.read(AssetPublication.current))
        with patch.object(self.source, "extract", side_effect=AssertionError("extracted twice")):
            self.assertEqual(self.run_media(verify=True)["asset_hits"], 6)

    def test_full_catalog_publishes_every_generic_key_and_reuses_unchanged_inventory(self):
        source = CatalogMedia()
        first = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertEqual(first["assets"], 1)
        self.assertEqual(source.work, [CatalogMedia.key])
        scope = AssetPublication(self.store).languages["zh-cn"]
        self.assertEqual(scope["inventory"]["catalog_keys"], 2)
        self.assertEqual(scope["inventory"]["delegated"]["scores"], 1)
        self.assertIn(CatalogMedia.key, scope["entries"])

        source.work.clear()
        repeat = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertEqual(source.work, [])
        self.assertEqual(repeat["assets"], 0)
        self.assertEqual(repeat["revision"], first["revision"])

    def test_full_catalog_inventory_must_account_for_every_key(self):
        source = CatalogMedia()
        source.mismatch = True
        with self.assertRaisesRegex(IntegrityError, "does not account for every catalog key"):
            CatalogAssetUpdater(self.store).run(source, ["zh-cn"])
        self.assertIsNone(self.store.read(AssetPublication.current))

    def test_single_language_deferred_story_and_batch_retry(self):
        from updater.source import CATALOG_BATCH_SIZE

        source = CatalogMedia()
        count = CATALOG_BATCH_SIZE + 1
        source.content.update({f"Text/catalog{i:02d}": str(i).encode() for i in range(count)})
        broken, unsupported = "Text/catalog00", "Text/catalog01"
        checkpointed = f"Text/catalog{CATALOG_BATCH_SIZE - 2:02d}"
        tail = [f"Text/catalog{CATALOG_BATCH_SIZE - 1:02d}", f"Text/catalog{CATALOG_BATCH_SIZE:02d}"]
        source.errors.update({broken: SourceError("InvalidDataException"),
                              unsupported: SourceError("UnsupportedInputException")})

        def run():
            return CatalogAssetUpdater(self.store, verify=True, skip_stories=True).run(source, ["zh-cn"])

        with self.assertRaisesRegex(IntegrityError, "Full catalog extraction failed"):
            run()
        self.assertIsNone(self.store.read(AssetPublication.current))
        self.assertEqual([len(batch) for batch in source.batches], [CATALOG_BATCH_SIZE])
        self.assertIn(checkpointed, source.work)  # successful work after a failed key was checkpointed
        source.batches.clear()
        del source.errors[broken]
        report = run()
        # The previously unsupported key is skipped locally from its unsupported-input checkpoint.
        self.assertEqual(source.batches, [[broken, *tail]])
        self.assertEqual(report["catalog_skip_story_deferred"], 1)
        self.assertEqual(report["catalog_skip_unsupported_input"], 1)
        publication = AssetPublication(self.store)
        self.assertEqual(set(publication.languages), {"zh-cn"})
        scope = publication.languages["zh-cn"]
        self.assertEqual(set(scope["entries"]), source.content.keys() - {unsupported})
        self.assertEqual(scope["inventory"]["skipped_keys"]["story_deferred"], [source.story_mono])
        self.assertEqual(run()["catalog_batches"], 0)

    def test_unsupported_input_checkpoint_skips_replan_until_identity_changes(self):
        source = CatalogMedia()
        key = "Text/unsupported"
        source.content[key] = b"unsupported"
        source.errors[key] = SourceError("UnsupportedInputException")
        identity = digest(encode([key, digest(source.content[key])]))

        first = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertEqual(first["catalog_skip_unsupported_input"], 1)
        self.assertEqual(first["assets"], 1)
        saved = self.store.read(f"state/unsupported/{identity}.json")
        self.assertIsNotNone(saved)
        record = dict(key=key, identity=identity, converter="text", profile="text-profile",
                      dependencies=sorted([digest(source.content[key])]), reason="unsupported_input")
        self.assertEqual(json.loads(saved[0]), {"record": record, "sha256": digest(encode(record))})

        # A replanned catalog with the same identity reuses the local skip without a batch request.
        source.probe = digest(b"catalog-probe-replanned")
        source.work.clear()
        source.batches.clear()
        second = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertEqual(source.batches, [])
        self.assertEqual(source.work, [])
        self.assertEqual((second["assets"], second["asset_hits"], second["catalog_batches"]), (0, 1, 0))
        self.assertEqual(second["catalog_skip_unsupported_input"], 1)
        scope = AssetPublication(self.store).languages["zh-cn"]
        self.assertNotIn(key, scope["entries"])
        self.assertEqual(scope["inventory"]["skipped_keys"]["unsupported_input"], [key])

        # New source content changes the identity, so the key is extracted and published normally.
        source.content[key] = b"now-supported"
        source.errors.clear()
        source.probe = digest(b"catalog-probe-supported")
        source.work.clear()
        source.batches.clear()
        third = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertEqual(source.batches, [[key]])
        self.assertEqual(source.work, [key])
        self.assertEqual(third["assets"], 1)
        self.assertEqual(third.get("catalog_skip_unsupported_input", 0), 0)
        scope = AssetPublication(self.store).languages["zh-cn"]
        self.assertIn(key, scope["entries"])
        self.assertNotIn("unsupported_input", scope["inventory"]["skipped_keys"])

    def test_unsupported_input_checkpoint_must_match_the_request(self):
        source = CatalogMedia()
        key = "Text/unsupported"
        source.content[key] = b"unsupported"
        source.errors[key] = SourceError("UnsupportedInputException")
        CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        identity = digest(encode([key, digest(source.content[key])]))
        checkpoint = f"state/unsupported/{identity}.json"
        forged = dict(key="Text/other", identity=identity, converter="text", profile="text-profile",
                      dependencies=[digest(source.content[key])], reason="unsupported_input")
        self.store.write(checkpoint, encode({"record": forged, "sha256": digest(encode(forged))}),
                         self.store.read(checkpoint)[1])
        source.probe = digest(b"catalog-probe-forged")
        with self.assertRaisesRegex(IntegrityError, "does not match the request"):
            CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.store.write(checkpoint, b"not-json", self.store.read(checkpoint)[1])
        with self.assertRaisesRegex(IntegrityError, "Invalid checkpoint"):
            CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])

    def test_batch_start_reports_pending_misses_alongside_current_and_total(self):
        source = CatalogMedia()
        CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        source.content.update({"Text/catalog01": b"one", "Text/catalog02": b"two"})
        source.probe = digest(b"catalog-probe-batch")
        source.batches.clear()
        diagnostics = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(diagnostics):
            report = CatalogAssetUpdater(self.store, verify=True).run(source, ["zh-cn"])
        self.assertIn("batch.start pipeline=assets language=zh-cn region=tw locale=zh-Hans "
                      "stage=extract converter=text count=2 current=1 pending=2 total=3", diagnostics.getvalue())
        self.assertEqual(source.batches, [["Text/catalog01", "Text/catalog02"]])
        self.assertEqual(report["assets"], 2)

    def test_rejects_ordinary_audio_marked_as_deferred_story(self):
        source = CatalogMedia()
        plan = source.plan_catalog("tw", "zh-Hans", None, skip_stories=True)
        inventory = plan["inventory"]
        inventory["skipped_keys"]["story_deferred"] = ["Cri/Sound/Bgm"]
        inventory["types"].pop(source.story_mono)
        inventory["types"]["Cri/Sound/Bgm"] = "CriWare.Assets.CriAtomAcbAsset"
        with self.assertRaisesRegex(IntegrityError, "Unexpected key in deferred story inventory"):
            CatalogAssetUpdater.check_plan(plan, skip_stories=True)

    def test_story_text_table_key_rules(self):
        base = "Adv/Episode/adv_script_demo_01/adv_script_demo_01"
        for suffix in ("Episode", "Text", "Sound", "SoundCueSheet", "Video"):
            key = f"{base}-{suffix}"
            self.assertTrue(is_story_text_table_key(key))
            self.assertTrue(is_story_text_table(key, "UnityEngine.TextAsset"))
            self.assertTrue(is_story_text_table(key))
            self.assertFalse(is_story_text_table(key, "UnityEngine.MonoBehaviour"))
        for bad in (base, f"{base}-TextExtra", "Adv/Stage/stage/stage-Text", "Adv/Episode/a/b/c-Text",
                    "Adv/Episode/a-b/a-b-Text", base + "-text", base + "-Text\n", 123, None):
            self.assertFalse(is_story_text_table_key(bad), bad)

    def test_story_text_tables_skip_deferral_and_convert_as_text(self):
        source = CatalogMedia()
        asset = "adv_script_demo_01"
        tables = [f"Adv/Episode/{asset}/{asset}-{suffix}"
                  for suffix in ("Episode", "Text", "Sound", "SoundCueSheet", "Video")]
        for key in tables:
            source.content[key] = b'{"_allData":[]}'
        source.non_exempt_story.update({
            f"Adv/Episode/{asset}_mono/{asset}_mono-Text": "UnityEngine.MonoBehaviour",
            "Adv/Stage/stage_01/stage_01-Text": "UnityEngine.TextAsset",
            "Adv/Episode/other/other": "UnityEngine.MonoBehaviour",
        })
        report = CatalogAssetUpdater(self.store, verify=True, skip_stories=True).run(source, ["zh-cn"])
        scope = AssetPublication(self.store).languages["zh-cn"]
        for key in tables:
            self.assertEqual(scope["entries"][key]["converter"], "text")
            self.assertNotIn(key, scope["inventory"]["skipped_keys"]["story_deferred"])
            self.assertIn(key, source.work)
        deferred = scope["inventory"]["skipped_keys"]["story_deferred"]
        self.assertEqual(deferred, sorted(source.non_exempt_story))
        self.assertEqual(report["catalog_skip_story_deferred"], len(source.non_exempt_story))

        # A forged plan that defers a TextAsset story table or extracts a MonoBehaviour story key fails audit.
        plan = source.plan_catalog("tw", "zh-Hans", None, skip_stories=True)
        inventory = plan["inventory"]
        mono_deferred = inventory["skipped_keys"]["story_deferred"]
        n = len(mono_deferred)
        forged_inventory = dict(inventory, assets=inventory["assets"] - 1, converters={"text": inventory["assets"] - 1},
                                skipped={"story_deferred": n + 1},
                                skipped_keys={"story_deferred": mono_deferred + [tables[0]]})
        with self.assertRaisesRegex(IntegrityError, "Unexpected key in deferred story inventory"):
            check_inventory(forged_inventory, inventory["assets"] - 1, expected=None, require_audit=True)
        with self.assertRaisesRegex(IntegrityError, "Story key in non-story catalog plan"):
            CatalogAssetUpdater.check_story_policy(inventory, {source.story_mono: "text"}, True)
        CatalogAssetUpdater.check_story_policy(inventory, {tables[0]: "text"}, True)

    def test_partial_language_run_allows_only_unchanged_legacy_deferral_inventory(self):
        source = CatalogMedia()
        source.content[source.story] = b"{}"
        CatalogAssetUpdater(self.store, verify=True, skip_stories=True).run(source, ["zh-cn"])
        pub = AssetPublication(self.store)
        legacy = copy.deepcopy(pub.languages["zh-cn"])

        # Simulate a pre-M3 published scope that deferred a TextAsset story table.
        legacy["entries"].pop(source.story)
        group = next(g for g in legacy["groups"] if g["converter"] == "text")
        group["keys"].remove(source.story)
        inventory = legacy["inventory"]
        inventory["assets"] -= 1
        inventory["converters"]["text"] -= 1
        inventory["skipped"]["story_deferred"] += 1
        inventory["skipped_keys"]["story_deferred"] = sorted(inventory["skipped_keys"]["story_deferred"] + [source.story])

        expected = {row["key"]: row["converter"] for row in legacy["entries"].values()}
        with self.assertRaisesRegex(IntegrityError, "Unexpected key in deferred story inventory"):
            check_inventory(inventory, len(expected), expected=expected, require_audit=True)

        pub.languages = {"zh-cn": legacy}
        pub.validate({"zh-cn": legacy}, verify=False, changed=True, require_audit=True)

        replanned = copy.deepcopy(legacy)
        replanned["source"]["snapshot"] = "catalog-next"
        with self.assertRaisesRegex(IntegrityError, "Unexpected key in deferred story inventory"):
            pub.validate({"zh-cn": replanned}, verify=False, changed=True, require_audit=True)

    def test_strict_selection(self):
        for rows in ([], ROWS * 2, [("other", "X/", "X/a")], [("text", "X/", "X/../b")], [("text", "X/", "Y/b")]):
            with self.assertRaises(ValueError):
                selection(rows)
        self.assertEqual(selection([("cri", "Cri/", "Cri/Video/sample")])[0]["converter"], "cri")
        check_output("cri", "sample.mp4", dict(media_type="video/mp4", bytes=1, sha256=digest(b"x")))
        check_output("cri", "sample.webm", dict(media_type="video/webm", bytes=1, sha256=digest(b"x")))
        with self.assertRaises(IntegrityError):
            check_output("cri", "sample.webm", dict(media_type="video/mp4", bytes=1, sha256=digest(b"x")))
        from updater.publication import object_key
        self.assertTrue(object_key(dict(media_type="video/webm", sha256="ab" * 32)).endswith(".webm"))


@unittest.skipUnless(os.environ.get("MOENOTES_MEDIA_SNAPSHOT"), "Set MOENOTES_MEDIA_SNAPSHOT to the four-key TW store")
class MediaSnapshotTests(unittest.TestCase):
    def test_real_outputs(self):
        pub = AssetPublication(LocalStore(Path(os.environ["MOENOTES_MEDIA_SNAPSHOT"])))
        pub.validate(pub.languages, verify=True, changed=False)
        entries = pub.languages["zh-cn"]["entries"]
        actual = {key: ref["sha256"] for asset in entries.values() for key, ref in asset["files"].items()}
        self.assertEqual(actual, {
            "jkt_001_100001.png": "0785d93310d9e7527019e33be60891b88e637debc807901d8fa4e366688a364a",
            "jkt_001_100001.webp": "ed6e7eb2efb0505d7eefa2f075e7bee81bd91c619f8f185701acfac2e458ad5a",
            "0001_00.json": "213cbb7d1b3fa6a0f9c8829fc9dcaab4eb5035e92e607edb0084ad449eb8ae34",
            "M_Mayoiuta.m4a": "ff8f69ea50d352492340eda662d38bb402289e04b4b2a844590c9ff79dace8c1",
            "music_vj_mygo_slow.mp4": "89817ec48d9fec8c24e323c1ea14160e84555aabd74d321e19a44d7557785507",
        })
