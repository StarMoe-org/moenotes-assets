"""M8 tests: adv-field-map bijection, story media-map extraction and C# Default/EnrichCommands parity."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from updater.story_assembly import (
    ADV_FIELD_MAP_FORMAT,
    STORY_MEDIA_MAP_FORMAT,
    assemble_story_documents,
    assemble_story_manifest,
    build_adv_field_map,
    build_story_media_map,
    enrich_commands_reference,
    extract_story_media_map_from_pool,
)
from updater.story_pool import StoryPoolError

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
ADV_STORY_CS = WORKTREE_ROOT / "CSharp" / "AdvStory.cs"


def _desc(char: str, ext: str = "json", size: int = 123) -> dict:
    return {"asset": f"assets/{char * 64}.{ext}", "size": size}


def _manifest(playback_mode: int = 0) -> dict:
    simple_ui = _desc("5")
    simple_fonts = _desc("6")
    files = {
        "episode.json": _desc("1"),
        "story.json": _desc("2"),
        "scene.json": _desc("3"),
        "ui/ui.json": _desc("4"),
        "ui/languages.json": _desc("7"),
        "audio/voice/v_001.m4a": _desc("8", "m4a", 5000),
        "adv_bg_001.png": _desc("9", "png", 8000),
        "movies/op.webm": _desc("a", "webm", 90000),
        "shaders/shaders.json": _desc("b"),
        "host/host.json": _desc("c"),
        "host/ui/ui.json": _desc("d"),
        "host/spot/home.glb": _desc("e", "glb", 12000),
        "story/10001.json": _desc("f"),
        "resources/stage/abc.json": _desc("0"),
    }
    if playback_mode == 1:
        files["ui/simple/ui.json"] = simple_ui
        files["ui/simple/fonts.json"] = simple_fonts

    languages = {}
    for lang in ("ja", "en", "zh-Hant", "zh-Hans", "ko"):
        languages[lang] = {
            "files": {
                "ui/fonts.json": _desc("7" if lang == "ja" else "8"),
                "ui/languages.json": _desc("9"),
            }
        }

    manifest = {
        "format": "ournotes.story-manifest/2",
        "root": "../",
        "advId": 10001,
        "asset": "sample_script",
        "playbackMode": playback_mode,
        "models": {"adv_model_a": "models/adv_model_a.json"},
        "files": files,
        "languages": languages,
        "story": {
            "advId": 10001,
            "asset": "sample_script",
            "playbackMode": playback_mode,
            "titles": {"ja": "タイトル", "zh-Hant": "標題"},
        },
        "language": "ja",
        "audio": True,
        "audioFormat": "aac",
        "requires": {"commands": ["In", "Talk", "Voice"], "cubismCore": True, "motionSync": True},
    }
    if playback_mode == 1:
        manifest["host"] = {"kind": "afterlive", "doc": "host/host.json", "ui": "ui/simple/ui.json"}
    return manifest


def _episode_doc(playback_mode: int) -> dict:
    return {
        "advId": 10001,
        "asset": "sample_script",
        "master": {
            "_id": 10001,
            "_advEpisodeAsset": "sample_script",
            "_titleTextID": 8888,
            "_playbackMode": playback_mode,
            "_sheetName": "main",
        },
        "resources": [{"kind": "stage", "address": "Adv/Stage/stg_a", "present": True}],
    }


def _story_doc(playback_mode: int) -> dict:
    return {
        "advId": 10001,
        "episode": "episode.json",
        "scene": "scene.json",
        "ui": "ui/ui.json",
        "models": {"Character/Live2D/group/name/model/name": "adv_model_a"},
        "audio": {"voice_sheet": "audio/voice", "bgm_sheet": "audio/bgm"},
        "frames": "frames.json" if playback_mode == 0 else None,
        "effects": None,
        "postEffects": None,
        "stills": None,
        "talkWindows": "talkWindows.json",
        "chat": None,
        "videos": None,
        "crilips": None,
    }


def _scene_doc() -> dict:
    return {
        "settings": {
            "playerSettings": {
                "_initializeEpisodes": [{"Index": 0, "Command": 15}],
                "_finalizeEpisodes": [{"Index": 1, "Command": 0}],
            }
        },
        "stages": {"stg_a": {"nodes": []}},
    }


def _ui_doc() -> dict:
    return {"chatStatusTexts": {"incoming": "Incoming"}, "nodes": []}


class AdvFieldMapTests(unittest.TestCase):
    def test_parses_68_csharp_commands_and_acronym_bijection(self):
        field_map = build_adv_field_map(ADV_STORY_CS)
        self.assertEqual(field_map["format"], ADV_FIELD_MAP_FORMAT)
        self.assertEqual(len(field_map["commands"]), 68)
        self.assertEqual(field_map["commands"]["0"], "In")
        self.assertEqual(field_map["commands"]["2"], "Talk")
        self.assertNotIn("8", field_map["commands"])
        self.assertNotIn("22", field_map["commands"])
        self.assertEqual(field_map["commands"]["68"], "MotionLoop")
        self.assertEqual(field_map["commands"]["69"], "EyeBlink")

        t2p = field_map["textAssetToPlayer"]
        self.assertEqual(t2p["_advTextID"], "AdvTextID")
        self.assertEqual(t2p["_voiceIDs"], "VoiceIDs")
        self.assertEqual(t2p["_bgmID"], "BgmID")
        self.assertEqual(t2p["_seID"], "SeID")
        self.assertEqual(t2p["_advID"], "AdvID")
        self.assertEqual(t2p["_isNoWait"], "IsNoWait")
        self.assertEqual(t2p["_targetTextIDs"], "TargetTextIDs")
        self.assertEqual(len(set(t2p.values())), len(t2p))

        # Deterministic serialization (byte-identical on repeated builds).
        self.assertEqual(
            json.dumps(field_map, sort_keys=True),
            json.dumps(build_adv_field_map(ADV_STORY_CS), sort_keys=True),
        )

    def test_rejects_lowercase_key_collisions_and_bad_csharp(self):
        with self.assertRaises(StoryPoolError):
            build_adv_field_map(
                ADV_STORY_CS,
                pascal_keys=["BgmID"],
                text_asset_keys=["_bgmID", "_bgmId"],
            )
        with self.assertRaises(StoryPoolError):
            build_adv_field_map(
                ADV_STORY_CS,
                pascal_keys=["BgmID", "BgmiD"],
                text_asset_keys=["_bgmID"],
            )
        with self.assertRaises(StoryPoolError):
            build_adv_field_map(
                ADV_STORY_CS,
                pascal_keys=["VoiceIDs"],
                text_asset_keys=["_voiceIDs", "_VoiceIDs"],
            )

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "AdvStory.cs"
            bad.write_text(
                "static readonly Dictionary<long, string> Commands = new()\n    {\n        [0] = \"In\",\n    };\n",
                encoding="utf-8",
            )
            with self.assertRaises(StoryPoolError):
                build_adv_field_map(bad)


class StoryMediaMapTests(unittest.TestCase):
    def test_adv_media_map_strips_dynamic_files_and_preserves_audio(self):
        field_map = build_adv_field_map(ADV_STORY_CS)
        with tempfile.TemporaryDirectory() as tmp:
            result = build_story_media_map(
                _manifest(0),
                _episode_doc(0),
                _story_doc(0),
                _scene_doc(),
                _ui_doc(),
                pool_dir=tmp,
                region="tw",
                adv_field_map=field_map,
            )
            self.assertEqual(result["format"], STORY_MEDIA_MAP_FORMAT)
            self.assertEqual(result["playbackMode"], 0)
            self.assertNotIn("overlay", result)
            self.assertEqual(result["audioIndex"], {"voice_sheet": "audio/voice", "bgm_sheet": "audio/bgm"})
            self.assertEqual(result["models"], {"adv_model_a": "models/adv_model_a.json"})
            self.assertEqual(result["storyModels"], {"Character/Live2D/group/name/model/name": "adv_model_a"})
            self.assertEqual(result["master"]["_titleTextId"], "8888")
            self.assertEqual(result["master"]["_playbackMode"], 0)
            self.assertTrue(result["audio"])
            self.assertEqual(result["audioFormat"], "aac")

            self.assertEqual(result["episodeFile"], _desc("1"))
            for dynamic in ("episode.json", "story.json", "scene.json", "ui/ui.json", "ui/languages.json"):
                self.assertNotIn(dynamic, result["commonMediaFiles"])
            self.assertIn("audio/voice/v_001.m4a", result["commonMediaFiles"])
            self.assertIn("shaders/shaders.json", result["commonMediaFiles"])
            self.assertIn("stg_a", result["stages"])
            self.assertIn("uiBase", result["baseTemplates"])
            self.assertIn("sceneBase", result["baseTemplates"])
            self.assertIn("ja", result["baseTemplates"]["fontsByLang"])
            self.assertIn("Bgm", result["requires"]["baseCommands"])
            self.assertIn("In", result["requires"]["baseCommands"])
            self.assertEqual(result["titlesByLang"]["zh-Hant"], "標題")
            self.assertEqual(result["chatStatusTextsByLang"]["ja"], {"incoming": "Incoming"})

            expected_map_path = (
                Path(tmp) / "story-pool" / "internal" / "media-maps" / "tw" / "10001.json"
            )
            self.assertTrue(expected_map_path.is_file())
            on_disk = json.loads(expected_map_path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk, result)
            self.assertTrue(
                (Path(tmp) / "story-pool" / "internal" / "adv-field-map.json").is_file()
            )
            # Never written to a public enumerable path.
            self.assertFalse((Path(tmp) / "story-pool" / "media-maps").exists())
            self.assertFalse((Path(tmp) / "story-pool" / "stories").exists())
            # Browser-readable public mirrors under story-pool/meta/.
            self.assertTrue((Path(tmp) / "story-pool" / "meta" / "media-maps" / "tw" / "10001.json").is_file())
            self.assertEqual(
                json.loads((Path(tmp) / "story-pool" / "meta" / "adv-field-map.json").read_text(encoding="utf-8")),
                field_map,
            )

    def test_overlay_media_map_includes_overlay_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            simple_ui = {"nodes": [{"path": "Talk"}]}
            simple_fonts = {"texts": {"t": {}}}
            result = build_story_media_map(
                _manifest(1),
                _episode_doc(1),
                _story_doc(1),
                _scene_doc(),
                _ui_doc(),
                pool_dir=tmp,
                region="jp",
                host={"kind": "afterlive", "ui": "host/ui/ui.json"},
                simple=simple_ui,
                simple_fonts=simple_fonts,
            )
            self.assertEqual(result["playbackMode"], 1)
            self.assertEqual(result["master"]["_playbackMode"], 1)
            overlay = result["overlay"]
            self.assertIsNotNone(overlay)
            assert overlay is not None
            self.assertEqual(overlay["hostKind"], "afterlive")
            self.assertIn("ja", overlay["simpleUiByLang"])
            self.assertIn("ko", overlay["simpleFontsByLang"])
            self.assertIn("host/ui/ui.json", result["commonMediaFiles"])
            self.assertIn("host/spot/home.glb", result["commonMediaFiles"])
            self.assertTrue(
                (
                    Path(tmp)
                    / "story-pool"
                    / "internal"
                    / "media-maps"
                    / "jp"
                    / "10001.json"
                ).is_file()
            )


class LanguageFilesByLangTests(unittest.TestCase):
    def _manifest_with_lang_extras(self, playback_mode: int = 0) -> dict:
        import hashlib

        def hdesc(tag: str, ext: str, size: int) -> dict:
            return {"asset": f"assets/{hashlib.sha256(tag.encode()).hexdigest()}.{ext}", "size": size}

        manifest = _manifest(playback_mode)
        shared_simple_png = hdesc("shared_simple_png", "png", 2048)
        manifest["files"]["ui/simple/shared_atlas.png"] = shared_simple_png
        for idx, lang in enumerate(("ja", "en", "zh-Hant", "zh-Hans", "ko")):
            files = manifest["languages"][lang]["files"]
            files[f"ui/fonts/font_Noto_Sans_CJK_{lang}_SDF__0.png"] = hdesc(f"cjk-{lang}", "png", 4096 + idx)
            files["ui/fonts/VibeMOPro-Medium_SDF__0.png"] = hdesc("vibe-font", "png", 8192)
            files[f"ui/simple/fonts/font_{lang}_0.png"] = hdesc(f"simple-font-{lang}", "png", 1024 + idx)
            files["text.json"] = hdesc(f"text-{lang}", "json", 512 + idx)
            files["ui/simple/shared_atlas.png"] = dict(shared_simple_png)
        return manifest

    def test_build_story_media_map_preserves_per_language_fonts_and_text(self):
        manifest = self._manifest_with_lang_extras(0)
        result = build_story_media_map(
            manifest, _episode_doc(0), _story_doc(0), _scene_doc(), _ui_doc(),
            write=False, region="tw",
        )
        by_lang = result["languageFilesByLang"]
        self.assertEqual(set(by_lang), {"ja", "en", "zh-Hant", "zh-Hans", "ko"})
        for idx, lang in enumerate(("ja", "en", "zh-Hant", "zh-Hans", "ko")):
            files = by_lang[lang]
            self.assertIn(f"ui/fonts/font_Noto_Sans_CJK_{lang}_SDF__0.png", files)
            self.assertIn("ui/fonts/VibeMOPro-Medium_SDF__0.png", files)
            self.assertIn(f"ui/simple/fonts/font_{lang}_0.png", files)
            self.assertEqual(files["text.json"]["size"], 512 + idx)
            # Templated / dynamic keys are never duplicated here.
            for templated in ("ui/fonts.json", "ui/simple/ui.json", "ui/simple/fonts.json", "ui/ui.json", "ui/languages.json"):
                self.assertNotIn(templated, files)
            # Identical descriptor already in commonMediaFiles is deduplicated.
            self.assertNotIn("ui/simple/shared_atlas.png", files)
        self.assertIn("ui/simple/shared_atlas.png", result["commonMediaFiles"])

        # No languageFilesByLang key emitted when nothing extra remains.
        bare = build_story_media_map(
            _manifest(0), _episode_doc(0), _story_doc(0), _scene_doc(), _ui_doc(),
            write=False, region="tw",
        )
        self.assertNotIn("languageFilesByLang", bare)

    def test_python_assembler_restores_language_files_for_adv_and_overlay(self):
        for mode in (0, 1):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                manifest = self._manifest_with_lang_extras(mode)
                mm = build_story_media_map(
                    manifest, _episode_doc(mode), _story_doc(mode), _scene_doc(), _ui_doc(),
                    pool_dir=tmp, region="tw",
                )
                rebuilt = assemble_story_manifest(mm, languages=["ja", "ko"])
                self.assertEqual(set(rebuilt["languages"]), {"ja", "ko"})
                for lang in ("ja", "ko"):
                    lf = rebuilt["languages"][lang]["files"]
                    self.assertEqual(lf["text.json"], manifest["languages"][lang]["files"]["text.json"])
                    self.assertIn(f"ui/fonts/font_Noto_Sans_CJK_{lang}_SDF__0.png", lf)
                    self.assertIn(f"ui/simple/fonts/font_{lang}_0.png", lf)
                    # Templated entries win after the languageFilesByLang merge.
                    self.assertEqual(lf["ui/fonts.json"], mm["baseTemplates"]["fontsByLang"][lang])
                    self.assertEqual(lf["ui/ui.json"], mm["baseTemplates"]["uiBase"])
                    if mode == 1:
                        self.assertEqual(lf["ui/simple/ui.json"], mm["overlay"]["simpleUiByLang"][lang])
                        self.assertEqual(lf["ui/simple/fonts.json"], mm["overlay"]["simpleFontsByLang"][lang])
                docs_ja = assemble_story_documents(mm, "ja")
                self.assertEqual(docs_ja, rebuilt["languages"]["ja"]["files"])


class PoolMediaMapExtractionTests(unittest.TestCase):
    def test_extract_from_verified_pool_blobs_writes_internal_and_public_meta(self):
        import hashlib
        field_map = build_adv_field_map(ADV_STORY_CS)
        with tempfile.TemporaryDirectory() as tmp:
            pool_root = Path(tmp) / "story-pool"
            (pool_root / "internal" / "manifests" / "tw").mkdir(parents=True)
            manifest = _manifest(0)
            docs = {
                "1": _episode_doc(0),
                "2": _story_doc(0),
                "3": _scene_doc(),
                "4": _ui_doc(),
            }
            (pool_root / "assets").mkdir(parents=True, exist_ok=True)
            real_files = {}
            for key, desc in manifest["files"].items():
                doc = docs.get(desc["asset"].split("/")[-1][:1])
                if doc is None:
                    continue  # leave non-JSON media descriptors pointing at pool blobs only
                raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                sha = hashlib.sha256(raw).hexdigest()
                rel = f"assets/{sha}.json"
                target = pool_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                real_files[key] = {"asset": rel, "size": len(raw)}
            for lang in manifest["languages"]:
                # Give every language the same JSON ui/fonts blob so no missing pool blob is dereferenced.
                raw_fonts = b'{"fonts":[]}'
                sha_f = hashlib.sha256(raw_fonts).hexdigest()
                (pool_root / f"assets/{sha_f}.json").write_bytes(raw_fonts)
                manifest["languages"][lang]["files"]["ui/fonts.json"] = {"asset": f"assets/{sha_f}.json"}
            manifest["files"].update(real_files)
            manifest["files"]["ui/ui.json"] = real_files["ui/ui.json"]
            thin_path = pool_root / "internal" / "manifests" / "tw" / "10001.json"
            thin_path.write_text(json.dumps(manifest), encoding="utf-8")

            media_map = extract_story_media_map_from_pool(
                Path(tmp), "tw", 10001, adv_field_map=field_map,
            )
            self.assertEqual(media_map["format"], STORY_MEDIA_MAP_FORMAT)
            self.assertEqual(media_map["master"]["_titleTextId"], "8888")
            self.assertEqual(media_map["audioIndex"], {"voice_sheet": "audio/voice", "bgm_sheet": "audio/bgm"})
            self.assertTrue((pool_root / "internal" / "media-maps" / "tw" / "10001.json").is_file())
            self.assertEqual(
                json.loads((pool_root / "meta" / "media-maps" / "tw" / "10001.json").read_text(encoding="utf-8")),
                media_map,
            )


class EnrichCommandsReferenceTests(unittest.TestCase):
    def test_default_drops_empty_values_but_keeps_empty_dict_and_voice_cues(self):
        field_map = build_adv_field_map(ADV_STORY_CS)
        rows = [
            {
                "_index": 7,
                "_command": 2,
                "_advTextID": "t_1",
                "_voiceIDs": [101, 102, 999],
                "_bgmID": 0,
                "_seID": 0.0,
                "_duration": 0,
                "_delaySeconds": 0.0,
                "_isNoWait": False,
                "_ignoreData": False,
                "_motionName": "",
                "_targetAssetName": None,
                "_targetTextIDs": [],
                "_parameter1": "hello",
                "_targetStatus": 1,
            },
            {
                "_index": 8,
                "_command": 999,
                "_voiceIDs": [],
                "_isNoWait": True,
            },
        ]
        sounds = [
            {"_id": 101, "_cueName": "voice_a"},
            {"_id": 102, "_cueName": "voice_b"},
        ]
        enriched = enrich_commands_reference(rows, sounds, field_map)
        self.assertEqual(len(enriched), 2)
        first = enriched[0]
        self.assertEqual(first["i"], 7)
        self.assertEqual(first["cmd"], "Talk")
        self.assertEqual(first["raw"], 2)
        self.assertEqual(first["AdvTextID"], "t_1")
        self.assertEqual(first["VoiceIDs"], [101, 102, 999])
        self.assertEqual(first["voiceCues"], ["voice_a", "voice_b"])
        self.assertEqual(first["Parameter1"], "hello")
        self.assertEqual(first["TargetStatus"], 1)
        self.assertNotIn("lines", first)
        for dropped in (
            "BgmID",
            "SeID",
            "Duration",
            "DelaySeconds",
            "IsNoWait",
            "IgnoreData",
            "MotionName",
            "TargetAssetName",
            "TargetTextIDs",
        ):
            self.assertNotIn(dropped, first)

        second = enriched[1]
        self.assertEqual(second["cmd"], "Cmd999")
        self.assertNotIn("voiceCues", second)
        self.assertEqual(second["IsNoWait"], True)

        # Explicit {} value on a mapped custom key must survive Default().
        custom_map = {
            "commands": field_map["commands"],
            "textAssetToPlayer": dict(field_map["textAssetToPlayer"], _extraPayload="ExtraPayload"),
        }
        kept = enrich_commands_reference(
            [{"_index": 1, "_command": 2, "_extraPayload": {}}], [], custom_map
        )
        self.assertIn("ExtraPayload", kept[0])
        self.assertEqual(kept[0]["ExtraPayload"], {})


if __name__ == "__main__":
    unittest.main()
