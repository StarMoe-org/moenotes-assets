"""Synthetic incremental player closure tests; no network or external media."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_player_reuse import make_player_template, make_apk_data
from updater import chart_pack, player_delta, player_site
from updater.publication import IntegrityError, digest, encode
from updater.storage import LocalStore


class DeltaTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.template = make_player_template(self.base)
        self.apk = make_apk_data(self.base)
        self.store = LocalStore(self.base / "store")
        self.components = {key: digest(key.encode()) for key in
                           ("assembly_sha256", "chart_pack_recipe", "apk", "skip_stories", "format")}
        self.inputs = {"charts/1_easy.json": "a" * 64, "models/m.json": "b" * 64}

    def stage(self, name, *, prior=None, reuse=(), remove=(), change=None):
        root = self.base / name
        shutil.copytree(self.template, root)
        shutil.copytree(self.apk, root / "apk-data")
        output = {"item_inputs": dict(self.inputs), "reused_items": list(reuse)}
        if change:
            output["item_inputs"][change] = "c" * 64
            doc = json.loads((root / change).read_bytes())
            doc["newMetadata"] = True
            (root / change).write_bytes(encode(doc))
        for path in remove:
            output["item_inputs"].pop(path)
        for kind in ("charts", "models"):
            index = root / (kind + ".json")
            doc = json.loads(index.read_bytes())
            output[kind] = sum(k.startswith(kind + "/") for k in output["item_inputs"])
            doc[kind] = [row for row in doc[kind] if row["manifest"] not in set(reuse) | set(remove)]
            index.write_bytes(encode(doc))
        for path in (*reuse, *remove):
            (root / path).unlink()
        if set(reuse) == set(self.inputs):
            shutil.rmtree(root / "assets")
        chart_pack.build_chart_packs(root)
        local, counts = player_site.verify(root)
        return player_delta.stage(self.store, root, output, prior, self.components, local, counts)

    def test_empty_local_indexes_preserve_revision_without_reading_old_blobs(self):
        first = self.stage("first")
        prior = player_delta.load(self.store, first[0], self.components)
        self.assertIsNotNone(prior)
        shutil.rmtree(self.base / "store/store/player")
        with patch.object(player_site, "load", side_effect=AssertionError("read old body")):
            second = self.stage("second", prior=prior, reuse=tuple(self.inputs))
        self.assertEqual(first, second)
        self.assertFalse((self.base / "store/store/player").exists())
        self.assertIsNone(player_delta.load(self.store, first[0], dict(self.components, apk="f" * 64)))

    def test_one_changed_item_and_empty_collection_guard(self):
        first = self.stage("first")
        prior = player_delta.load(self.store, first[0], self.components)
        for i, changed in enumerate(self.inputs):
            keep = next(k for k in self.inputs if k != changed)
            result = self.stage(f"change{i}", prior=prior, reuse=[keep], change=changed)
            self.assertEqual(result[1][keep], first[1][keep])
            self.assertNotEqual(result[1][changed], first[1][changed])
            self.assertEqual(player_site.restore(self.store, result[0]), result[1:])
            with self.assertRaises(IntegrityError):
                self.stage(f"remove{i}", prior=prior, reuse=[keep], remove=[changed])
            with self.assertRaises(IntegrityError):
                self.stage(f"mismatch{i}", prior=prior, reuse=[changed], change=changed)

    def test_no_reuse_after_cold_restore_stages_all_fresh_blobs(self):
        first = self.stage("first")
        prior = player_delta.load(self.store, first[0], self.components)
        shutil.rmtree(self.base / "store/store/player")
        self.inputs = {key: digest(key.encode()) for key in self.inputs}
        result = self.stage("second", prior=prior)
        self.assertEqual(player_site.restore(self.store, result[0]), result[1:])

    def test_shared_packs_survive_removal_and_reject_overlapping_item(self):
        from tests.test_chart_pack import build_rich_player_site
        self.template = self.base / "rich"
        build_rich_player_site(self.template)
        self.inputs = {row["manifest"]: digest(row["manifest"].encode()) for kind in ("charts", "models")
                       for row in json.loads((self.template / (kind + ".json")).read_bytes())[kind]}
        first = self.stage("first")
        prior = player_delta.load(self.store, first[0], self.components)
        drop = {next(key for key in self.inputs if key.startswith(kind + "/")) for kind in ("charts", "models")}
        result = self.stage("partial", prior=prior, reuse=tuple(self.inputs.keys() - drop), remove=tuple(drop))
        self.assertEqual(player_site.restore(self.store, result[0]), result[1:])
        self.assertFalse(drop.intersection(result[1]))
        record, files = player_delta.load(self.store, result[0], self.components)
        packs = record["packs"]
        self.assertTrue(packs["modelShared"])
        key = next(iter(packs["models"]))
        packs["models"][key].append(dict(packs["modelShared"][0], kind="model"))
        files["packs.json"] = digest(encode(packs))
        with self.assertRaises(IntegrityError):
            player_delta._validate(record, files, result[2])

    def test_csharp_wire_contract(self):
        # CI consumes the actual synthetic plan produced by the filtered .NET test.
        from updater.source import AssetSource
        fixture = os.environ.get("MOENOTES_SYNTHETIC_PLAN")
        if fixture:
            plan = json.loads(Path(fixture).read_bytes())
        else:
            plan = {"item_inputs": self.inputs, "reused_items": list(self.inputs)}
        self.assertEqual(set(plan["reused_items"]), set(plan["item_inputs"]))
        self.assertTrue(all(len(v) == 64 for v in plan["item_inputs"].values()))
        with patch.object(AssetSource, "request", return_value={"path": "synthetic", **plan}) as request:
            worker = object.__new__(AssetSource)
            result = worker.build_player(skip_stories=True, prior_items=plan["item_inputs"])
            request.assert_called_once_with("player", skip_stories=True, prior_items=plan["item_inputs"])
            self.assertEqual(result["reused_items"], plan["reused_items"])

    def test_damaged_receipt_is_not_used(self):
        first = self.stage("first")
        (self.base / "store" / player_delta._key(first[0])).write_bytes(b"{}")
        self.assertIsNone(player_delta.load(self.store, first[0], self.components))
