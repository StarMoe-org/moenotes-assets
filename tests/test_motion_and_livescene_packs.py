"""M9 tests: S3 motion packs round-trip & $meshRef/$fontRef livescene packs."""
from __future__ import annotations

from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from updater.livescene_pack import (
    LIVESCENE_PACK_FORMAT,
    expand_livescene_document,
    pack_livescene_document,
)
from updater.story_motion_packs import (
    MOTION_PACK_FORMAT,
    extract_needed_motions,
    merge_motion_packs_into_prefab,
    split_model_prefab_to_motion_packs,
)


def _clip(name: str, instance_id: int, seed: int) -> dict:
    return {
        "clip": name,
        "sampleRate": 30,
        "wrapMode": 2 if seed % 2 else 1,
        "startTime": 0,
        "stopTime": 1.5 + seed * 0.25,
        "loopTime": bool(seed % 3 == 0),
        "cycleOffset": 0,
        "events": [
            {
                "time": 0,
                "functionName": "InstanceId",
                "data": "",
                "floatParameter": 0,
                "intParameter": instance_id,
                "messageOptions": 1,
            }
        ],
        "bindings": [
            {"path": "Parameters/ParamAngleX", "class": "CubismParameter", "attribute": "Value"}
        ],
        "streamed": {
            "curveCount": 1,
            "frames": [[0, [0, 1, 2, 3]], [0.5, [4, 5, 6, 7]]],
        },
        "dense": {"curveCount": 0},
        "constant": [],
    }


def _fade(name: str, seed: int) -> dict:
    return {
        "asset": "CubismFadeMotionData",
        "name": f"{name}.fade",
        "m_Name": f"{name}.fade",
        "m_Enabled": 1,
        "MotionName": f"Assets/motions/{name}.motion3.json",
        "ModelFadeInTime": 0.5,
        "ModelFadeOutTime": 0.5,
        "FadeInTime": 0.4 + seed * 0.01,
        "FadeOutTime": 0.3,
        "ParameterIds": ["ParamAngleX", "ParamEyeLOpen"],
        "ParameterCurves": [
            {"m_Curve": [{"time": 0, "value": 1}, {"time": 1.5, "value": 0}]},
            {"m_Curve": [{"time": 0, "value": 1}]},
        ],
        "ParameterFadeInTimes": [0.4, 0.2],
        "ParameterFadeOutTimes": [0.3, 0.1],
        "MotionLength": 1.5 + seed * 0.25,
    }


def make_prefab(motion_count: int = 12, *, misc_fades: int = 2) -> dict:
    names = ["mtn_idle01_C"] + [f"mtn_act{idx:02d}_R" for idx in range(1, motion_count)]
    clips = []
    ids = []
    fades = []
    for idx, name in enumerate(names):
        iid = -300000 + idx * 17
        clips.append(_clip(name, iid, idx))
        ids.append(iid)
        fades.append(_fade(name, idx))
    # Parameter-loop-only fades that have no AnimationClip in _motionList (misc_* loops).
    for m in range(misc_fades):
        name = f"misc_loop{m:02d}"
        ids.append(-400000 - m)
        fades.append(_fade(name, m))

    return {
        "key": "Character/Live2D/002_adv/test_model/model/test_model",
        "canvas": {"width": 6000, "height": 9000, "pixelsPerUnit": 6000, "originX": 3000, "originY": 4500},
        "nodes": [
            {
                "path": "test_model",
                "name": "test_model",
                "active": True,
                "layer": 0,
                "localPosition": {"x": 0, "y": 0, "z": 0},
                "localRotation": {"x": 0, "y": 0, "z": 0, "w": 1},
                "localScale": {"x": 1, "y": 1, "z": 1},
                "components": [
                    {"class": "CubismModel", "moc": "test_model.moc3"},
                    {
                        "class": "Live2DCharacter",
                        "type": "MonoBehaviour",
                        "DefaultMotionName": "mtn_idle01_C",
                        "DefaultExpressionName": "exp_smile",
                        "_motionList": clips,
                        "_expressionList": ["exp_smile"],
                    },
                    {
                        "class": "CubismFadeController",
                        "type": "MonoBehaviour",
                        "CubismFadeMotionList": {
                            "asset": "CubismFadeMotionList",
                            "name": "common.fadeMotionList",
                            "MotionInstanceIds": ids,
                            "CubismFadeMotionObjects": fades,
                        },
                    },
                    {
                        "class": "CubismPhysicsController",
                        "_rig": {"subRigs": [{"name": "hair", "physics": 123}]},
                    },
                    {
                        "class": "CubismExpressionController",
                        "UseLegacyBlendCalculation": False,
                        "ExpressionsList": {
                            "CubismExpressionObjects": [
                                {"name": "exp_smile.exp3", "FadeInTime": 0.3, "FadeOutTime": 0.3, "Parameters": []}
                            ]
                        },
                    },
                ],
            },
            {
                "path": "test_model/Drawables/Drawable1",
                "name": "Drawable1",
                "active": True,
                "components": [
                    {"class": "CubismDrawable", "_drawableId": 0},
                    {"class": "CubismRenderer", "_mainTexture": {"texture": "textures/texture_00.png"}},
                    {"class": "MeshRenderer", "m_Materials": [{"shader": {"shader": "Live2D Cubism/Lit-URP-ADV-optimize"}}]},
                ],
            },
        ],
    }


def _clips_map(prefab: dict) -> dict[str, dict]:
    root = prefab["nodes"][0]
    ch = next(c for c in root["components"] if c["class"] == "Live2DCharacter")
    return {c["clip"]: c for c in ch["_motionList"]}


def _fade_map(prefab: dict) -> dict[int, dict]:
    root = prefab["nodes"][0]
    fl = next(c for c in root["components"] if c["class"] == "CubismFadeController")["CubismFadeMotionList"]
    assert len(fl["MotionInstanceIds"]) == len(fl["CubismFadeMotionObjects"])
    return {iid: obj for iid, obj in zip(fl["MotionInstanceIds"], fl["CubismFadeMotionObjects"], strict=True)}


def _strip_motions(prefab: dict) -> dict:
    clone = deepcopy(prefab)
    root = clone["nodes"][0]
    ch = next(c for c in root["components"] if c["class"] == "Live2DCharacter")
    fc = next(c for c in root["components"] if c["class"] == "CubismFadeController")
    ch["_motionList"] = []
    fc["CubismFadeMotionList"]["MotionInstanceIds"] = []
    fc["CubismFadeMotionList"]["CubismFadeMotionObjects"] = []
    clone.pop("motionIndex", None)
    clone.pop("motionNames", None)
    return clone


def _assert_prefab_closure(test: unittest.TestCase, prefab: dict) -> None:
    root = prefab["nodes"][0]
    comps = [c for c in root["components"] if c["class"] == "Live2DCharacter"]
    test.assertEqual(len(comps), 1)
    ch = comps[0]
    fl = next(c for c in root["components"] if c["class"] == "CubismFadeController")["CubismFadeMotionList"]
    clips = ch["_motionList"]
    test.assertTrue(clips)
    test.assertIn(ch["DefaultMotionName"], {c["clip"] for c in clips})
    ids = fl["MotionInstanceIds"]
    objs = fl["CubismFadeMotionObjects"]
    test.assertEqual(len(ids), len(objs))
    fade_ids = set(ids)
    for clip in clips:
        cid = _fade_id_of(clip)
        test.assertIn(cid, fade_ids, f"clip {clip['clip']} missing fade instance id {cid}")
    test.assertIn(ch["DefaultMotionName"] + ".fade", {o["m_Name"] for o in objs})


def _fade_id_of(clip: dict) -> int:
    ev = [e for e in clip["events"] if e["functionName"] == "InstanceId"][-1]
    return ev["intParameter"]


class StoryMotionPackTests(unittest.TestCase):
    def test_split_and_merge_lossless_round_trip(self):
        original = make_prefab(20)
        before = deepcopy(original)
        split = split_model_prefab_to_motion_packs(original)
        self.assertEqual(original, before, "split must not mutate input prefab")

        core = split["core_prefab"]
        self.assertEqual(split["motion_names"], [c["clip"] for c in _clips_map(original).values()])
        core_names = set(_clips_map(core))
        self.assertIn("mtn_idle01_C", core_names)
        self.assertEqual(len(core_names), 1)
        # Non-clip misc fades and all non-motion prefab content are retained in core.
        self.assertTrue(any(o["m_Name"] == "misc_loop00.fade" for o in _fade_map(core).values()))
        non_motion_original = _strip_motions(original)
        non_motion_core = _strip_motions(core)
        self.assertEqual(non_motion_core, non_motion_original)

        # Full merge restores every original clip and fade exactly (mapped by clip name / instanceId).
        merged = merge_motion_packs_into_prefab(core, split["packs"])
        _assert_prefab_closure(self, merged)
        self.assertEqual(_clips_map(merged), _clips_map(original))
        self.assertEqual(_fade_map(merged), _fade_map(original))
        self.assertEqual(_strip_motions(merged), non_motion_original)
        self.assertEqual(len(merged["nodes"][0]["components"][1]["_motionList"]), 20)

        # Pure merge: inputs untouched, repeated merge deterministic.
        core_snapshot = deepcopy(core)
        packs_snapshot = deepcopy(split["packs"])
        self.assertEqual(merged, merge_motion_packs_into_prefab(core, list(reversed(split["packs"]))))
        self.assertEqual(core, core_snapshot)
        self.assertEqual(split["packs"], packs_snapshot)

        # Partial merge with only a subset of needed motions keeps defaults + requested motions.
        partial_names = ["mtn_act03_R", "mtn_act11_R"]
        partial_packs = [p for p in split["packs"] if p["name"] in partial_names]
        partial = merge_motion_packs_into_prefab(core, partial_packs)
        _assert_prefab_closure(self, partial)
        self.assertEqual(set(_clips_map(partial)), {"mtn_idle01_C", *partial_names})

    def test_s1_gzip_blobs_and_motion_index_deterministic(self):
        prefab = make_prefab(10)
        with tempfile.TemporaryDirectory() as tmp:
            assets_dir = Path(tmp) / "assets"
            first = split_model_prefab_to_motion_packs(prefab, pool_assets_dir=assets_dir)
            self.assertEqual(set(first["motion_index"]), set(first["motion_names"]) - {"mtn_idle01_C"})
            self.assertEqual(first["core_prefab"]["motionIndex"], first["motion_index"])

            for name, desc in first["motion_index"].items():
                self.assertRegex(desc["asset"], r"^assets/[0-9a-f]{64}\.json\.gz$")
                path = Path(tmp) / desc["asset"]
                self.assertTrue(path.is_file())
                wire = path.read_bytes()
                self.assertEqual(len(wire), desc["stored"])
                # gzip header mtime field (bytes 4..8) is zero for deterministic S1 blobs.
                self.assertEqual(wire[4:8], b"\x00\x00\x00\x00")
                raw = gzip.decompress(wire)
                self.assertEqual(len(raw), desc["size"])
                digest = hashlib.sha256(raw).hexdigest()
                self.assertEqual(path.name, f"{digest}.json.gz")
                pack = json.loads(raw)
                self.assertEqual(pack["format"], MOTION_PACK_FORMAT)
                self.assertEqual(pack["name"], name)

            # Re-splitting writes byte-identical content-addressed blobs.
            before_bytes = {p.name: p.read_bytes() for p in assets_dir.glob("*.json.gz")}
            second = split_model_prefab_to_motion_packs(prefab, pool_assets_dir=assets_dir)
            self.assertEqual(second["motion_index"], first["motion_index"])
            after_bytes = {p.name: p.read_bytes() for p in assets_dir.glob("*.json.gz")}
            self.assertEqual(after_bytes, before_bytes)

            # Merge using packs read back from the S1 gz blobs.
            packs_from_disk = []
            for desc in first["motion_index"].values():
                packs_from_disk.append(json.loads(gzip.decompress((Path(tmp) / desc["asset"]).read_bytes())))
            merged = merge_motion_packs_into_prefab(first["core_prefab"], packs_from_disk)
            _assert_prefab_closure(self, merged)
            self.assertEqual(_clips_map(merged), _clips_map(prefab))

    def test_extract_needed_motions_filters_and_defaults(self):
        commands = [
            {"cmd": "Motion", "MotionName": "mtn_b"},
            {"cmd": "Motion", "MotionName": "mtn_a"},
            {"cmd": "Motion", "MotionName": "mtn_b"},
            {"cmd": "MotionLoop", "MotionName": "misc_loop01", "Parameter1": "loop"},
            {"cmd": "MotionLoop", "MotionName": "mtn_stop_named", "Parameter1": "stop"},
            {"cmd": "Motion", "MotionName": "mtn_ignored", "IgnoreData": True},
            {"cmd": "MotionLoop", "MotionName": "mtn_ignored2", "IgnoreData": 1},
            {"cmd": "Motion", "MotionName": "", "IgnoreData": False},
            {"cmd": "Motion", "MotionName": None},
            {"cmd": "Motion", "IgnoreData": 0},
            {"cmd": "Talk", "MotionName": "mtn_not_a_motion_cmd"},
            {"cmd": "Motion", "MotionName": "mtn_falsy_ignore", "IgnoreData": 0},
        ]
        got = extract_needed_motions(commands, default_motions=["mtn_idle01_C", "mtn_b", ""])
        self.assertEqual(
            got,
            sorted({"mtn_a", "mtn_b", "misc_loop01", "mtn_stop_named", "mtn_falsy_ignore", "mtn_idle01_C"}),
        )


class LivescenePackTests(unittest.TestCase):
    def _scene(self) -> dict:
        font_a = {"name": "VibeMOPro-Bold SDF", "glyphs": list(range(500)), "atlas": "A" * 2000}
        font_b = {"name": "VibeMOPro-Medium SDF", "glyphs": list(range(300)), "atlas": "B" * 1500}
        cone_mesh = {
            "name": "LightCone",
            "vertices": [[i * 0.1, i * 0.2, 0.0] for i in range(300)],
            "submeshes": [list(range(300))],
        }
        quad_mesh = {
            "name": "LightConeQuad",
            "vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]],
            "submeshes": [[0, 1, 2, 3]],
        }
        nodes = []
        for i in range(24):
            nodes.append(
                {
                    "path": f"container_root/light_{i}",
                    "name": f"light_{i}",
                    "components": [
                        {"class": "TextMeshProUGUI", "m_text": f"灯り {i}", "m_fontAsset": font_a if i % 3 else font_b},
                        {"class": "MeshFilter", "m_Mesh": cone_mesh if i % 2 else quad_mesh},
                    ],
                }
            )
        return {"key": "EmbScene/Live", "scene": {"nodes": nodes}, "slice": {"musicId": 100001}}

    def test_pack_expand_lossless_and_dedup_ratio(self):
        scene = self._scene()
        before = deepcopy(scene)
        packed = pack_livescene_document(scene)
        self.assertEqual(scene, before)
        self.assertEqual(packed["$compact"], LIVESCENE_PACK_FORMAT)
        self.assertEqual(len(packed["fontAssets"]), 2)
        self.assertEqual(len(packed["meshes"]), 2)
        self.assertEqual(packed["scene"]["nodes"][0]["components"][0]["m_fontAsset"].keys(), {"$fontRef"})
        self.assertEqual(packed["scene"]["nodes"][0]["components"][1]["m_Mesh"].keys(), {"$meshRef"})

        inline_bytes = len(json.dumps(scene, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        packed_bytes = len(json.dumps(packed, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLess(packed_bytes, inline_bytes * 0.2, (inline_bytes, packed_bytes))

        expanded = expand_livescene_document(packed)
        self.assertEqual(expanded, scene)
        self.assertEqual(json.dumps(expanded, ensure_ascii=False), json.dumps(scene, ensure_ascii=False))

        # Non-aliasing: mutating one expanded occurrence never touches another.
        m0 = expanded["scene"]["nodes"][0]["components"][0]["m_fontAsset"]
        m1 = expanded["scene"]["nodes"][3]["components"][0]["m_fontAsset"]
        self.assertEqual(m0, m1)
        self.assertIsNot(m0, m1)
        m0["atlas"] = "MUTATED"
        self.assertNotEqual(m1["atlas"], "MUTATED")
        self.assertEqual(expand_livescene_document(packed)["scene"]["nodes"][0]["components"][0]["m_fontAsset"]["atlas"], "B" * 1500)
        self.assertEqual(expand_livescene_document(packed)["scene"]["nodes"][1]["components"][0]["m_fontAsset"]["atlas"], "A" * 2000)

    def test_expand_fail_closed(self):
        scene = self._scene()
        packed = pack_livescene_document(scene)
        good_font_key = next(iter(packed["fontAssets"]))
        good_mesh_key = next(iter(packed["meshes"]))

        bad_font = deepcopy(packed)
        bad_font["scene"]["nodes"][0]["components"][0]["m_fontAsset"] = {"$fontRef": "missing-font"}
        with self.assertRaises(ValueError):
            expand_livescene_document(bad_font)

        bad_mesh = deepcopy(packed)
        bad_mesh["scene"]["nodes"][0]["components"][1]["m_Mesh"] = {"$meshRef": "missing-mesh"}
        with self.assertRaises(ValueError):
            expand_livescene_document(bad_mesh)

        bad_shape = deepcopy(packed)
        bad_shape["scene"]["nodes"][0]["components"][0]["m_fontAsset"] = {"$fontRef": good_font_key, "extra": 1}
        with self.assertRaises(ValueError):
            expand_livescene_document(bad_shape)

        bad_type = deepcopy(packed)
        bad_type["scene"]["nodes"][0]["components"][1]["m_Mesh"] = {"$meshRef": 123}
        with self.assertRaises(ValueError):
            expand_livescene_document(bad_type)

        # Sanity: valid refs for both kinds exist and expand.
        self.assertIn(good_font_key, packed["fontAssets"])
        self.assertIn(good_mesh_key, packed["meshes"])


if __name__ == "__main__":
    unittest.main()
