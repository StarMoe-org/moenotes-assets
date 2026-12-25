"""Synthetic contract/security tests: no network or real game data is used."""
import copy
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from deploy.prepare_sites import locked_source, main, prepare
from updater import companions
from updater.companions import CompanionError
from updater.publication import ROOT, IntegrityError, digest, encode, version_key
from updater.storage import Conflict, LocalStore


def write(root, name, data):
    if isinstance(root, dict):
        root[name] = data
        return
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def ui_tree(root, region="tw", mutate=None):
    """An explicitly synthetic source consumer shape, never a production artifact."""
    camera = {"document": {"nodes": [
        {"path": "camera", "components": [{"class": "Camera"}]},
        {"path": "canvas", "components": [{"class": "Canvas"},
         {"class": "CanvasScaler", "m_ReferenceResolution": {"x": 1920, "y": 1080}}]},
    ]}, "resources": {"textures": {}}}
    resources = {
        "index.json": encode({}), "bindings.json": encode({"catalogs": {}}),
        "geometries.json": encode({"schema": "nnnotes.observed-sprite-geometries/1", "region": region,
                                   "client": {"versionName": "test", "versionCode": 1}, "sprites": {}}),
        "pack.json": encode(camera),
    }
    files = {name: dict(sha256=digest(data), size=len(data), mime="application/json")
             for name, data in resources.items()}

    def ref(name):
        return dict(file=name, **files[name])

    doc = dict(schema="moenotes.game-ui-library/1", region=region,
               client={"versionName": "test", "versionCode": 1},
               index=ref("index.json"), bindingSources=ref("bindings.json"), spriteGeometries=ref("geometries.json"),
               entries={name: {"id": name, "file": "pack.json"} for name in
                        ("formationSlot", "memberSquare", "supportSquare", "formationGroup")}, files=files,
               layout={"schema": "moenotes.game-ui-formation-layout/1", "sourcePack": ref("pack.json"),
                       "rootPath": "root", "rootRect": {"x": 0, "y": 0, "width": 100, "height": 100},
                       "leaderSlot": 2,
                       "slots": [{"slotIndex": i, "slotPath": f"root/{i}", "memberPath": f"root/{i}/m",
                                  "supportPath": f"root/{i}/s", "targetMemberRect": {"x": 0, "y": 0, "width": 10, "height": 10},
                                  "targetSupportRect": {"x": 0, "y": 0, "width": 10, "height": 10}} for i in range(5)],
                       "sourceCamera": dict(ref("pack.json"), cameraPath="camera", canvasPath="canvas", referenceViewport=[1920, 1080])})
    if mutate:
        mutate(doc, resources)
    data = encode(doc)
    base = f"game-ui/{region}/{digest(data)}"
    for name, value in resources.items():
        write(root, f"{base}/{name}", value)
    write(root, f"{base}/manifest.json", data)
    return f"{base}/manifest.json", doc


@contextmanager
def synthetic_pins(pins):
    runtime = {"glue": pins["runtime/ort.wasm.min.js"], "module": pins["runtime/ort-wasm-simd-threaded.mjs"],
               "wasm": pins["runtime/ort-wasm-simd-threaded.wasm"]}
    with patch.dict(companions.RECOGNITION_PINS, pins, clear=True), patch.dict(companions.MIT_RUNTIME, runtime, clear=True):
        yield


def recognition_tree(root, mutate=None, mutate_models=None):
    """A strict-schema synthetic bundle with test-only hash pin overrides."""
    files, runtime_pins = {}, {}

    def add(name, data, ext, mime):
        sha = digest(data)
        path = f"assets/{sha}.{ext}"
        write(root, path, data)
        files[name] = dict(path=path, sha256=sha, bytes=len(data), contentType=mime)
        return dict(file=f"{sha}.{ext}", sha256=sha, bytes=len(data))

    runtime = {}
    for role, logical, ext in (("glue", "runtime/ort.wasm.min.js", "js"),
                               ("module", "runtime/ort-wasm-simd-threaded.mjs", "mjs"),
                               ("wasm", "runtime/ort-wasm-simd-threaded.wasm", "wasm")):
        data = f"SYNTHETIC TEST ONLY: {role}".encode()
        runtime[role] = add(logical, data, ext, "application/wasm" if ext == "wasm" else "text/javascript; charset=utf-8")
        runtime_pins[logical] = digest(data), len(data), ext

    def add_model(logical):
        data = ("SYNTHETIC TEST MODEL: " + logical).encode()
        runtime_pins[logical] = digest(data), len(data), "onnx"
        return add(logical, data, "onnx", "application/octet-stream")

    locator = add_model("models/locator.onnx")
    encoders = {kind: add_model(f"models/{kind}-encoder.onnx") for kind in ("member", "snap")}
    fields = {kind: add_model(f"models/{kind}-fields.onnx") for kind in ("member", "snap")}
    ranks = {kind: add_model(f"models/{kind}-rank.onnx") for kind in ("member", "snap")}
    models = dict(format="moenotes.recognition-models/1", source="synthetic-test", runtime=runtime,
                  tiles={"member": [224, 294], "snap": [326, 184]},
                  locator={"model": locator, "longEdge": 640, "multiple": 32, "pad": 128,
                           "classes": ["member", "snap"], "stride": 8, "threshold": 0.4,
                           "minVisible": 0.5, "overlap": 0.5, "maxPeaks": 300, "maxDetections": 200},
                  encoders={kind: {"model": encoders[kind], "input": [160, 128], "inset": 6,
                                   "similarity": 0.88, "margin": 0.15} for kind in ("member", "snap")},
                  fields={kind: {"model": fields[kind], "input": [56, 144], "classes": 106, "left": -6,
                                 "bottom": 56, "width": 144, "height": 56, "edge": 2,
                                 "confidence": 0.9994, "margin": 0.5} for kind in ("member", "snap")},
                  ranks={kind: {"model": ranks[kind], "input": [48, 48], "classes": 6, "center": [194.5, 267.2],
                                "size": 96, "icon": [64, 59.6078431372549], "edge": 2,
                                "confidence": 0.9998, "margin": 0.5} for kind in ("member", "snap")})
    if mutate_models:
        mutate_models(models, {"locator": locator, "encoders": encoders, "fields": fields, "ranks": ranks})
    gallery = dict(format="moenotes.embedding-gallery/1", source="synthetic-test", builder="encoder-embed/1",
                   catalog=[{"region": "tw", "masterVersion": "test", "tables": {"MasterCharacter": digest(b"table")}}],
                   scope="synthetic test scope",
                   cards=[{"kind": "member", "id": "1", "identity": {"assetId": "1"}, "regions": ["tw"],
                           "levelLimit": 50, "art": {"assetPath": "test/card", "bytes": 1, "sha256": digest(b"art"),
                           "width": 1, "height": 1, "reference": [{"box": [0, 0, 1, 1], "size": [1, 1], "filter": "test"}]}},
                          {"kind": "snap", "id": "2", "identity": {"assetId": "2"}, "regions": ["tw"],
                           "levelLimit": 40, "art": {"assetPath": "test/card2", "bytes": 1, "sha256": digest(b"art2"),
                           "width": 1, "height": 1, "reference": [{"box": [0, 0, 1, 1], "size": [1, 1], "filter": "test"}]}}],
                   embeddings={})
    for kind, i in (("member", 0), ("snap", 1)):
        data = struct.pack("<f", 1.0)
        buffer = add(f"gallery/{kind}.f32.bin", data, "bin", "application/octet-stream")
        buffer["shape"] = [1, 1]
        gallery["embeddings"][kind] = dict(cards=[i], dimension=1, buffer=buffer,
                                            encoder=encoders[kind])
    gallery["galleryId"] = digest(encode({k: v for k, v in gallery.items() if k != "galleryId"}))
    add("models/manifest.json", encode(models), "json", "application/json")
    add("gallery/manifest.json", encode(gallery), "json", "application/json")
    bundle = dict(format="moenotes.recognition-bundle/2", inputsSha256=digest(b"inputs"), previous=None,
                  entries={"models": "models/manifest.json", "gallery": "gallery/manifest.json"},
                  counts={"member": 1, "snap": 1}, files=files)
    if mutate:
        mutate(bundle)
    data = encode(bundle)
    write(root, f"assets/{digest(data)}.json", data)
    write(root, "recognition/current.json", encode(dict(format="moenotes.recognition-pointer/1",
                                                         bundle={"sha256": digest(data), "bytes": len(data)})))
    return runtime_pins, bundle


def site_asset(root, data, ext="json", compression=None, prefix=""):
    import gzip
    sha = digest(data)
    encoded = gzip.compress(data) if compression == "gz" else data
    suffix = f".{compression}" if compression else ""
    path = f"assets/{sha}.{ext}{suffix}"
    write(root, prefix + path, encoded)
    entry = dict(asset=path, size=len(data))
    if compression:
        entry["stored"] = len(encoded)
    return entry


def write_story_index(root, prefix, manifest, model_bytes):
    groups = manifest["languages"]
    story_id = str(manifest["advId"])
    path = f"stories/{story_id}.json"
    size = {"common": sum(entry["size"] for entry in manifest["files"].values()), "models": model_bytes,
            "languages": {code: sum(entry["size"] for entry in group["files"].values()) for code, group in groups.items()}}
    row = {"id": story_id, "manifest": path, **manifest["story"], "size": size,
           **{key: manifest[key] for key in ("regions", "audio", "audioFormat", "fonts")}}
    write(root, prefix + path, encode(manifest))
    write(root, prefix + "stories.json", encode(dict(format="ournotes.stories/1", stories=[row])))


def story_site_tree(root, prefix="", *, shared_ui=False, mutate=None, mutate_model=None, story_id=1, model_id="m",
                    model_group="001_adv", asset="fixture"):
    model_key = f"Character/Live2D/{model_group}/{model_id}/model/{model_id}"
    model_document = dict(format=2, name=model_id, key=model_key, moc3=model_id + ".moc3",
                          prefab=model_id + ".prefab.json", textures=["textures/body.png"],
                          shaders="shaders/shaders.json", motionSync=False)
    if mutate_model:
        mutate_model(model_document)
    model_data = encode(model_document)
    model_files = {"model.json": site_asset(root, model_data, prefix=prefix)}
    for name, data, ext in ((model_id + ".moc3", ("synthetic moc3 " + model_id).encode(), "moc3"), (model_id + ".prefab.json", b"{}", "json"),
                            ("textures/body.png", b"\x89PNG\r\nsynthetic", "png"),
                            ("shaders/shaders.json", b"[]", "json")):
        model_files[name] = site_asset(root, data, ext, prefix=prefix)
    region, primary = ("jp", "ja") if prefix else ("tw", "zh-Hant")
    summary = dict(group=model_group, canvas={}, textures=1, nodes=1, character=1, names={"ja": "Fixture"}, label="Fixture",
                   sourceRegion=region, sourceLocale=primary, regions=[region], apkSha256="a" * 64)
    model_manifest = dict(format=2, id=model_id, key=model_key, model=summary, files=model_files,
                          builder="fixture", inputs="a" * 64)
    write(root, prefix + f"models/{model_id}.json", encode(model_manifest))
    model_bytes = sum(record["size"] for record in model_files.values())
    write(root, prefix + "models.json", encode(dict(format=2, models=[dict(id=model_id, manifest=f"models/{model_id}.json",
                                                                             key=model_key, files=len(model_files),
                                                                             bytes=model_bytes, **summary)])))
    story_json = {
        "advId": story_id, "episode": "episode.json", "scene": "scene.json", "ui": "ui/ui.json",
        "models": {model_key: model_id}, "audio": {"Sheet": "audio/Sheet", "UnusedSheet": "audio/UnusedSheet"},
        "frames": "frames.json", "effects": "effects.json",
        "postEffects": "posteffects.json", "stills": "stills.json", "talkWindows": "talkwindows.json",
        "chat": "chat.json", "videos": "videos/videos.json", "crilips": None,
    }
    episode_json = {
        "advId": story_id, "asset": asset, "commandCount": 0, "commands": [], "text": {},
        "sounds": {}, "cuesheets": {}, "videos": {}, "resources": [],
        "master": {"_id": story_id, "_advEpisodeAsset": asset, "_titleTextId": "", "_playbackMode": 0},
        "title": None,
    }
    shader_index = [{"name": "UI/Default", "source": "fixture.assets", "parsed": "UI_Default.json",
                     "variants": [{"file": "UI_Default/gles3/s0p0_vertex_0.glsl", "platform": "gles3",
                                   "subShader": 0, "pass": 0, "stage": "vertex", "type": "GLES3", "keywords": []}]}]
    shader_records = [
        ("shaders/shaders.json", encode(shader_index), "json"),
        ("shaders/UI_Default.json", encode({"name": "UI/Default", "properties": [],
                                             "keywords": [], "subShaders": [], "fallback": ""}), "json"),
        ("shaders/UI_Default/gles3/s0p0_vertex_0.glsl", b"void main() {}", "glsl"),
    ]
    shader_files = {}
    for logical, data, extension in shader_records:
        shader_files[logical] = site_asset(root, data, extension, prefix=prefix)
        shader_files["ui/" + logical] = site_asset(root, data, extension, prefix=prefix)
    scene_json = {
        "cameraManager": {"nodes": [{"path": "CameraManager/MainCamera", "components": [{"type": "Camera"}]}]},
        "characterField": {}, "backgroundField": {}, "globalVolume": {},
        "settings": {"playerSettings": {}, "masterIdSettings": {}}, "stages": {},
        "resources": {}, "postTextures": {"renderer-0": {"filmGrainTex": []}},
        "shaders": {"index": "shaders/shaders.json", "cameraRenderers": ["renderer-0"]},
    }
    talk_root = "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow"
    talk_text = talk_root + "/TalkArea/Content/TalkText"
    chat_window, chat_text = "FixtureChat", "FixtureChat/Content"
    ui_material = {"material": "FixtureMat", "shader": {"shader": "UI/Default"},
                   "keywords": [], "textures": {}, "floats": {}, "ints": {}, "colors": {}}
    ui_json = {"format": "ournotes.story-ui/1", "nodes": [
        {"path": "UIAdvWidget/FrontCanvas", "canvas": {"m_RenderMode": 1, "m_PixelPerfect": False},
         "canvasScaler": {"m_Enabled": True, "m_UiScaleMode": 1, "m_ScreenMatchMode": 1}},
        {"path": "UIAdvWidget/FrontCanvas/UISafeArea"},
        {"path": "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer"},
        {"path": "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView"},
        {"path": talk_root, "talkWindow": {"_typingDelay": 0.05}},
        {"path": talk_text, "textMeshPro": {}, "textStyle": {"fontRole": "primary"}},
        {"path": "UIAdvWidget/AdvLetterBoxCanvas", "canvas": {"m_RenderMode": 0, "m_PixelPerfect": False}},
    ],
    "chatWidget": {"nodes": [
        {"path": "UIAdvChatWidget/ChatCanvas", "canvas": {"m_Enabled": True, "m_RenderMode": 1,
         "m_PixelPerfect": False, "m_OverrideSorting": False, "m_SortingOrder": 10000, "m_PlaneDistance": 100},
         "canvasScaler": {"m_Enabled": True, "m_UiScaleMode": 1, "m_ScreenMatchMode": 1,
                          "m_ReferenceResolution": {"x": 1920, "y": 1080}, "m_ReferencePixelsPerUnit": 100}},
        {"path": "UIAdvChatWidget/ChatCanvas/AdvChatView", "chatView": {"_windowParentRect": "UIAdvChatWidget/ChatCanvas/AdvChatView/Target"}},
        {"path": "UIAdvChatWidget/ChatCanvas/AdvChatView/Target", "rect": {"m_AnchorMin": {"x": 0, "y": 0},
         "m_AnchorMax": {"x": 0, "y": 0}, "m_AnchoredPosition": {"x": 0, "y": 0},
         "m_SizeDelta": {"x": 0, "y": 0}, "m_Pivot": {"x": 0.5, "y": 0.5}}}],
    },
    "chatTexts": {chat_window: {chat_text: {"textMeshPro": {}, "textStyle": {"fontRole": "primary"}}}},
    "chatStatusTexts": {"status": "Fixture status"},
    "sprites": {}, "textures": {}, "materials": {"FixtureMat": ui_material},
    "materialKeywords": {"FixtureMat": []}, "clips": {}, "controllers": {}, "transitions": {},
    "shaders": {"index": "shaders/shaders.json"}, "letterBoxSprite": None,
    "dotween": {"defaultEaseType": 0}, "widget": {}, "videoAndStillCamera": None,
    "uiCamera": None, "videoAndStillScreenImage": None, "dialogs": {},
    "frontCanvasOrder": []}
    def prefab(key, name, component, *extra):
        return dict(key=key, nodes=[dict(path=name, name=name, rect={}, components=[{"class": component}, *extra])])

    def command(raw, cmd, **fields):
        commands = episode_json["commands"]
        commands.append(dict(i=len(commands), raw=raw, cmd=cmd, **fields))

    command(23, "Character", TargetAssetName=f"{model_group}/{model_id}/model/{model_id}")
    command(36, "ChatWindow", TargetChatID=1)
    command(36, "ChatWindow")
    command(44, "Frame", TargetAssetName="intro/frame")
    command(44, "Frame")
    command(30, "Still", TargetAssetName="still")
    command(30, "Still", TargetAssetName="ignored", IgnoreData=1)
    command(35, "TalkWindow")
    command(43, "PostEffect", TargetAssetName="post")
    command(54, "Effect", TargetName="fx", TargetAssetName="first")
    command(54, "Effect", TargetName="fx", TargetAssetName="second")
    command(54, "Effect", TargetAssetName="unbound")
    command(27, "Clip", Parameter3="SkipClipTarget")
    command(26, "Movie", VideoID=2)
    command(2, "Talk", TargetName="person", VoiceIDs=[4], AdvTextID="0")
    video = {"_id": 2, "_assetName": "intro/movie", "_hasAudio": False}
    episode_json.update(commandCount=len(episode_json["commands"]), videos={"2": video},
                        sounds={"4": {"_id": 4, "_soundCueSheetID": 5, "_cueName": "hello"},
                                # A -Sound row (e.g. stale/unreferenced or removed from the ACB) whose cue is
                                # absent from cues.json plays silence in ournotes-player and is valid.
                                "7": {"_id": 7, "_soundCueSheetID": 5, "_cueName": "missing_voice_036"}},
                        cuesheets={"5": {"_id": 5, "_cueSheetName": "Sheet"},
                                   "6": {"_id": 6, "_cueSheetName": "UnusedSheet"}})
    frame = prefab("Adv/Frame/intro/frame", "frame", "AdvFrame", {"type": "TMPro.TextMeshProUGUI"})
    window = prefab("Adv/Chat/Prefabs/FixtureChat", chat_window, "AdvChatWindow")
    window["nodes"][0]["components"][0]["fields"] = {"_incomingCallStatusTextKey": "status", "_lockScreenStatusTextKey": ""}
    window["nodes"].append(dict(path=chat_text, name="Content", rect={}, components=[{"class": "TextMeshProUGUI"}]))
    scene_json["settings"]["playerSettings"] = {"_initializeEpisodes": [{"Command": 0}], "_finalizeEpisodes": [{"Command": 1}]}
    documents = {
        "story.json": story_json, "episode.json": episode_json, "scene.json": scene_json,
        f"story/{story_id}.json": episode_json, f"sources/{region}-{primary}.json": episode_json,
        "frames.json": {"frames": {"intro/frame": frame}},
        "effects.json": {"instances": {"fx": "first"}, "effects": {
            name: prefab("Adv/Effect/" + name, name, "AdvParticleEffect") for name in ("first", "second", "unbound")}},
        "stills.json": {"stills": {"still": prefab("Adv/Still/still", "still", "AdvStill")}},
        "posteffects.json": {"postEffects": {"post": {"asset": "VolumeProfile", "name": "post", "components": []}}},
        "talkwindows.json": {"talkWindows": {"UIDefaultTalkWindow": prefab("UI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow",
                                                                           "UIDefaultTalkWindow", "UIAdvTalkWindow")}},
        "chat.json": {"chats": {"1": {"_id": 1, "_chatWindowAssetName": chat_window}}, "windows": {chat_window: window},
                      "icons": {}, "stamps": {}, "text": [], "sounds": [], "cueSheets": []},
        "videos/videos.json": {"videos": {"2": {"master": copy.deepcopy(video), "file": "videos/intro/movie.webm",
                                               "frames": 100, "frameRate": [30, 1], "displayWidth": 320, "displayHeight": 180}}},
        "audio/Sheet/cues.json": {
            "hello": {"file": "hello.m4a", "sampleRate": 44100, "channels": 2, "samples": 100},
            # An ACB cue not listed in episode.sounds is still part of the exported sheet (nnnotes cri.decode).
            "extra_acb": {"file": "extra_acb.m4a", "sampleRate": 44100, "channels": 2, "samples": 100},
        },
        "audio/UnusedSheet/cues.json": {
            "unused_se": {"file": "unused_se.m4a", "sampleRate": 48000, "channels": 1, "samples": 960},
        },
    }
    sheet_m4a = b"\0\0\0\x10ftyp" + b"SheetAAC"
    unused_m4a = b"\0\0\0\x10ftyp" + b"UnusedAC"
    binary = {"videos/intro/movie.webm": b"\x1a\x45\xdf\xa3\x42\x82\x84webm",
              "audio/Sheet/hello.m4a": sheet_m4a, "audio/Sheet/extra_acb.m4a": sheet_m4a,
              "audio/UnusedSheet/unused_se.m4a": unused_m4a}
    png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 1, 1)
    texture = f"assets/{digest(png)}.png"
    binary["ui/" + texture] = png
    ui_json["textures"]["portrait"] = dict(texture=texture, name="portrait", width=1, height=1)
    resource = dict(kind="frame", address=frame["key"], present=True)
    audio_resources = [dict(kind="audio", address="Cri/Sound/Sheet", present=True),
                       dict(kind="audio", address="Cri/Sound/UnusedSheet", present=True)]
    episode_json["resources"] = [resource, dict(kind="live2d", address=model_key, present=True), *audio_resources]
    descriptor = "resources/frame/" + digest(b"frame\0Adv/Frame/intro/frame") + ".json"
    artifact = encode(frame)
    blob = site_asset(root, artifact, prefix=prefix)
    documents[descriptor] = {**resource, "artifacts": [dict(name="prefab.json", label="frame", mime="application/json",
                                                          bytes=len(artifact), sha256=digest(artifact), asset=blob["asset"], metadata=None)]}
    for audio_res, m4a, label, cue_entries, rate, channels, samples in (
        (audio_resources[0], sheet_m4a, "hello",
         [{"id": 1, "name": "hello"}, {"id": 2, "name": "extra_acb"}], "44100", 2, "100"),
        (audio_resources[1], unused_m4a, "unused_se",
         [{"id": 1, "name": "unused_se"}], "48000", 1, "960"),
    ):
        probe = {"streams": [{"codec_type": "audio", "codec_name": "aac", "sample_rate": rate,
                              "channels": channels, "time_base": f"1/{rate}", "duration_ts": samples}]}
        audio_blob = site_asset(root, m4a, "m4a", prefix=prefix)
        audio_descriptor = ("resources/audio/" + digest((audio_res["kind"] + "\0" + audio_res["address"]).encode()) + ".json")
        documents[audio_descriptor] = {**audio_res, "artifacts": [
            dict(name="00000.m4a", label=label, mime="audio/mp4", bytes=len(m4a), sha256=digest(m4a),
                 asset=audio_blob["asset"], metadata={"cues": cue_entries, "probe": probe})]}
    if shared_ui:
        documents["ui/ui.json"] = ui_json
    localized = {}
    languages = {}
    fields = {"ja": "japanese", "en": "english", "zh-Hant": "traditionalChinese", "zh-Hans": "simplifiedChinese", "ko": "korean"}
    for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko"):
        binding = {"class": "TextMeshProUGUI", "enabled": True, "fontAsset": "FixtureFont", "material": "FixtureMat",
                   "localized": {"fontAsset": "FixtureFont", "material": "FixtureMat", "lineSpacing": 0,
                                 "textId": "0", "text": f"Fixture {locale}"},
                   "m_fontSize": 32, "m_text": f"Fixture {locale}"}
        face_info = {key: number for key, number in {
            "m_PointSize": 32, "m_Scale": 1, "m_UnitsPerEM": 1000, "m_LineHeight": 40,
            "m_AscentLine": 30, "m_CapLine": 24, "m_MeanLine": 18, "m_Baseline": 0,
            "m_DescentLine": -8, "m_SuperscriptOffset": 10, "m_SuperscriptSize": 0.5,
            "m_SubscriptOffset": -5, "m_SubscriptSize": 0.5, "m_UnderlineOffset": -2,
            "m_UnderlineThickness": 1, "m_StrikethroughOffset": 10, "m_StrikethroughThickness": 1,
            "m_TabWidth": 16,
        }.items()}
        font_record = {
            "faceInfo": face_info, "atlasWidth": 1024, "atlasHeight": 1024, "atlasPadding": 4,
            "atlasRenderMode": 4169, "atlasPopulationMode": 0, "atlases": [], "normalStyle": 0,
            "normalSpacingOffset": 0, "boldStyle": 0, "boldSpacing": 0, "italicStyle": 0, "tabSize": 4,
            "material": "FixtureMat", "fallbacks": [], "glyphPairAdjustmentRecords": 0,
            "characters": {}, "glyphs": {}, "runtimeCharacters": [], "runtimeGlyphs": None, "subset": "fixture",
            "browser": {"family": "Fixture Sans", "weight": "400", "style": "normal"},
        }
        fonts = {"format": "ournotes.story-fonts/1", "language": locale, "source": "open",
                 "fonts": {"FixtureFont": font_record}, "textures": {},
                 "materials": {"FixtureMat": {"material": "FixtureMat", "shader": {"shader": "UI/Default"},
                                               "keywords": [], "textures": {}, "floats": {}, "ints": {}, "colors": {}}},
                 "materialKeywords": {"FixtureMat": []}, "texts": {talk_text: binding},
                 "chatTexts": {chat_window: {chat_text: copy.deepcopy(binding)}},
                 "coverage": {"characters": 9, "missing": []}}
        language = {"format": "ournotes.story-language/1", "language": locale,
                    "mode": ("ja", "en", "zh-Hant", "zh-Hans", "ko").index(locale),
                    "field": fields[locale], "lineSpacing": 0, "fonts": "open", "roles": {}}
        fonts["frameTexts"] = {"intro/frame": {"frame": copy.deepcopy(binding)}}
        localized[locale] = {"ui/fonts.json": fonts, "ui/languages.json": language,
                             "text.json": dict(advId=story_id, language=locale, sourceLocale=primary, title=None, text={})}
        if not shared_ui:
            localized_ui = copy.deepcopy(ui_json)
            localized_ui["chatStatusTexts"] = {"status": f"Fixture status {locale}"}
            localized[locale]["ui/ui.json"] = localized_ui
    if mutate:
        mutate(documents, localized, binary)
    for locale, group in localized.items():
        languages[locale] = {"files": {path: site_asset(root, encode(value), "json", "gz" if path == "ui/fonts.json" else None, prefix)
                                       for path, value in group.items()}}
    story_files = {**shader_files, **{name: site_asset(root, data, name.rsplit(".", 1)[1], prefix=prefix) for name, data in binary.items()}}
    for name, value in documents.items():
        if name == "scene.json":
            parts = [[key, site_asset(root, encode(item), prefix=prefix)["asset"], len(encode(item))] for key, item in value.items()]
            story_files[name] = dict(parts=parts, size=len(encode(value)))
        else:
            story_files[name] = site_asset(root, encode(value), prefix=prefix)
    commands = sorted({"In", "Out"} | {c["cmd"] for c in episode_json["commands"] if not c.get("IgnoreData")})
    facts = dict(advId=story_id, asset=asset, sheetName="", titles={}, groups=[], commands=commands, playbackMode=0,
                 commandCount=episode_json["commandCount"], language=primary, languages=list(fields))
    story_manifest = dict(format="ournotes.story-manifest/2", root="../", advId=story_id, language=primary, regions=[region],
                          story=facts, models={model_id: f"models/{model_id}.json"}, audio=True, audioFormat="aac", fonts="open",
                          requires=dict(commands=commands, motionSync=True, cubismCore=True), files=story_files, languages=languages)
    write_story_index(root, prefix, story_manifest, model_bytes)
    write(root, prefix + "charts.json", encode(dict(format=2, charts=[])))
    for name, text in (("story/index.html", "<html>story</html>"), ("story/player.js", "const story = true;"),
                       ("live2d/index.html", "<html>live2d</html>"), ("live2d/player.js", "const live2d = true;"),
                       ("ournotes-player.element.min.js", "const player = 1;"),
                       ("ournotes-player.story.element.min.js", "const storyPlayer = 1;"),
                       ("ournotes-player.live2d.element.min.js", "const live2dPlayer = 1;")):
        write(root, prefix + name, text.encode())
    expected = {blob["asset"]}
    for files in (model_files, story_files, *(group["files"] for group in languages.values())):
        for entry in files.values():
            if "asset" in entry:
                expected.add(entry["asset"])
            else:
                expected.update(part[1] for part in entry["parts"])
    return {prefix + path for path in expected}


def songs_tree(root, *, player_commit="a" * 40):
    for name in sorted(companions._SONG_FILES):
        write(root, name, f"// synthetic local player file: {name}\n".encode())
    write(root, "build.json", encode(dict(player_commit=player_commit)))


def puzzle_tree(root):
    records = {}
    for name, data, mime in (("main.js", b"console.log('puzzle');", "text/javascript"),
                             ("assets/piece.png", b"\x89PNG\r\nsynthetic", "image/png")):
        write(root, f"slidepuzzle/dist/{name}", data)
        records[name] = dict(sha256=digest(data), bytes=len(data), mime=mime)
    write(root, "slidepuzzle/manifest.json", encode(dict(format="moenotes.slidepuzzle/1", files=records)))


class CompanionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        self.store = LocalStore(self.base / "store")

    def tearDown(self):
        self.temp.cleanup()

    def test_stage_restore_is_reproducible_and_does_not_activate_root(self):
        path, _ = ui_tree(self.source)
        expected, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.stage(self.store, self.source, revision), revision)
        self.assertEqual(companions.restore(self.store, revision), (expected, metadata))
        self.assertEqual(metadata["roots"], [path])
        self.assertEqual(metadata["game_ui"], {"tw": path})
        self.assertEqual(metadata["counts"], {"game_ui": 1})
        self.assertEqual(metadata["files"], 5)
        for name, sha in expected.items():
            self.assertEqual(companions.load(self.store, sha), (self.source / name).read_bytes())
        self.assertIsNone(self.store.read(ROOT))
        self.assertIsNone(self.store.read("published/companions/current.json"))

    def test_story_site_closure_stage_restore_and_content_addressed_parts(self):
        story_site_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))
        self.assertEqual(metadata["families"], ["story_site"])
        self.assertEqual(metadata["counts"]["stories"], 1)
        self.assertEqual(metadata["counts"]["models"], 1)
        self.assertEqual(metadata["roots"], ["stories.json"])
        self.assertTrue(any(name.endswith(".json.gz") for name in hashes))

    def test_story_site_four_tuple_gzip_parts_and_stored_integrity(self):
        import gzip
        root = {}
        story_site_tree(root)
        manifest = json.loads(root["stories/1.json"])
        scene = manifest["files"]["scene.json"]
        converted = []
        four_tuple_assets = []
        for part in scene["parts"]:
            key, asset_path, raw_size = part[:3]
            raw = root[asset_path]
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            gz = gzip.compress(raw, mtime=0)
            if len(gz) < len(raw):
                gz_path = f"assets/{digest(raw)}.json.gz"
                root[gz_path] = gz
                converted.append([key, gz_path, raw_size, len(gz)])
                four_tuple_assets.append(gz_path)
            else:
                converted.append([key, asset_path, raw_size])
        scene["parts"] = converted
        self.assertTrue(four_tuple_assets)
        referenced = set()

        def collect(value):
            if isinstance(value, str) and value.startswith("assets/"):
                referenced.add(value)
            elif isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)

        write_story_index(root, "", manifest, json.loads(root["models.json"])["models"][0]["bytes"])
        for name, blob in root.items():
            if name.endswith(".json"):
                try:
                    collect(json.loads(blob))
                except (ValueError, UnicodeDecodeError):
                    pass
        for name in list(root):
            if name.startswith("assets/") and name not in referenced:
                del root[name]
        companions._verify(root.__getitem__, root)

        # Dropping stored from a 4-tuple (leaving a bare 3-tuple on a .gz asset) is rejected.
        for mutate in ("missing_stored", "wrong_stored", "corrupt_gzip"):
            bad = dict(root)
            bad_manifest = copy.deepcopy(manifest)
            row = next(p for p in bad_manifest["files"]["scene.json"]["parts"] if len(p) == 4)
            if mutate == "missing_stored":
                target_idx = bad_manifest["files"]["scene.json"]["parts"].index(row)
                bad_manifest["files"]["scene.json"]["parts"][target_idx] = [row[0], row[1], row[2]]
            elif mutate == "wrong_stored":
                row[3] += 1
            else:
                bad[row[1]] = b"not-a-valid-gzip-payload"
            write_story_index(bad, "", bad_manifest, json.loads(bad["models.json"])["models"][0]["bytes"])
            with self.subTest(mutate=mutate), self.assertRaises(CompanionError):
                companions._verify(bad.__getitem__, bad)

    def test_story_site_rejects_invalid_model_json_identity_and_motion_sync(self):
        for label, message, mutate in (
            ("format 1", "Invalid model.json identity", lambda doc: doc.update(format=1)),
            ("missing motionSync", "Invalid model.json motionSync", lambda doc: doc.pop("motionSync")),
            ("non-bool motionSync", "Invalid model.json motionSync", lambda doc: doc.update(motionSync="yes")),
        ):
            with self.subTest(label=label):
                source = {}
                story_site_tree(source, mutate_model=mutate)
                with self.assertRaisesRegex(CompanionError, message):
                    companions._verify(source.__getitem__, source)

    def test_story_site_rejects_each_missing_required_runtime_logical_file(self):
        required = [(None, logical) for logical in ("story.json", "episode.json", "scene.json")]
        required.extend((locale, logical)
                        for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko")
                        for logical in ("ui/ui.json", "ui/fonts.json", "ui/languages.json"))
        source = {}
        story_site_tree(source)
        for locale, logical in required:
            label = f"{locale}/{logical}" if locale else logical
            with self.subTest(missing=label):
                root = source.copy()
                manifest = json.loads(root["stories/1.json"])
                file_map = manifest["files"] if locale is None else manifest["languages"][locale]["files"]
                del file_map[logical]  # A missing logical entry may share its blob with other entries.
                write_story_index(root, "", manifest, json.loads(root["models.json"])["models"][0]["bytes"])
                with self.assertRaisesRegex(CompanionError, "missing required (UI|runtime) logical files"):
                    companions._verify(root.__getitem__, root)

    def test_story_site_requires_each_committed_language_group(self):
        source = {}
        story_site_tree(source)
        for locale in ("ja", "en", "zh-Hant", "zh-Hans", "ko"):
            with self.subTest(missing=locale):
                root = source.copy()
                manifest = json.loads(root["stories/1.json"])
                del manifest["languages"][locale]
                write_story_index(root, "", manifest, json.loads(root["models.json"])["models"][0]["bytes"])
                with self.assertRaisesRegex(CompanionError, "missing a required language group"):
                    companions._verify(root.__getitem__, root)

    def test_story_runtime_rejects_invalid_media_and_localized_bindings(self):
        def missing_chat_tmp(docs, locales, binary):
            del docs["chat.json"]["windows"]["FixtureChat"]["nodes"][1]["components"][:]

        def fake_frame(docs, locales, binary):
            node = docs["frames.json"]["frames"]["intro/frame"]["nodes"][0]
            node["components"].pop()
            node["textMeshPro"] = {}

        def bad_png(docs, locales, binary):
            path = next(path for path in binary if path.endswith(".png"))
            binary[path] += b"changed"

        def wrong_texture_root(docs, locales, binary):
            path = next(path for path in binary if path.startswith("ui/assets/"))
            binary[path[3:]] = binary.pop(path)

        cases = [
            ("Missing story texture", wrong_texture_root),
            ("Duplicate common", lambda d, l, b: d.update({"ui/ui.json": l["ja"]["ui/ui.json"]})),
            ("Duplicate common", lambda d, l, b: l["ko"].update({"scene.json": d["scene.json"]})),
            ("mode, field", lambda d, l, b: l["en"]["ui/languages.json"].update(mode=0)),
            ("mode, field", lambda d, l, b: l["ja"]["ui/languages.json"].update(field="english")),
            ("identity is invalid", lambda d, l, b: l["ko"]["ui/fonts.json"].update(language="ja")),
            ("outside its localized", lambda d, l, b: l["en"]["ui/ui.json"]["nodes"][0]["canvas"].update(m_RenderMode=0)),
            ("outside its localized", lambda d, l, b: l["ko"]["ui/ui.json"]["chatStatusTexts"].clear()),
            ("invalid locale text", lambda d, l, b: l["ja"]["ui/ui.json"]["chatStatusTexts"].update(status=8)),
            ("chatTexts.*TMP", lambda d, l, b: l["ko"]["ui/fonts.json"]["chatTexts"]["FixtureChat"].clear()),
            ("frameTexts.*TMP", lambda d, l, b: l["zh-Hans"]["ui/fonts.json"]["frameTexts"].clear()),
            ("UI chat text paths", missing_chat_tmp), ("frameTexts.*TMP", fake_frame),
            ("Invalid story PNG", bad_png),
            ("no matching shader variant", lambda d, l, b: l["en"]["ui/fonts.json"]["materials"]["FixtureMat"]["shader"].update(shader="Missing")),
            ("missing|Missing", lambda d, l, b: d.pop("frames.json")),
            ("orphan stills", lambda d, l, b: d["stills.json"]["stills"].update(extra={})),
            ("orphan postEffects", lambda d, l, b: d["posteffects.json"]["postEffects"].clear()),
            ("orphan talkWindows", lambda d, l, b: d["talkwindows.json"]["talkWindows"].clear()),
            ("first TargetName", lambda d, l, b: d["effects.json"]["instances"].update(fx="second")),
            ("orphan chat windows", lambda d, l, b: d["chat.json"]["windows"].clear()),
            ("cue file", lambda d, l, b: d["audio/Sheet/cues.json"]["hello"].update(file="audio/Sheet/hello.m4a")),
            ("cue samples", lambda d, l, b: d["audio/Sheet/cues.json"]["hello"].update(samples=False)),
            ("cue file", lambda d, l, b: b.pop("audio/Sheet/hello.m4a")),
            ("orphan cues", lambda d, l, b: d["audio/Sheet/cues.json"].update(extra={})),
            ("video frame rate", lambda d, l, b: d["videos/videos.json"]["videos"]["2"].update(frameRate=[24, 0])),
            ("WebM", lambda d, l, b: b.update({"videos/intro/movie.webm": b"wrong"})),
            ("WebM", lambda d, l, b: d["videos/videos.json"]["videos"]["2"].update(file="intro/movie.webm")),
            ("Orphan common", lambda d, l, b: b.update({"videos/extra.webm": b["videos/intro/movie.webm"]})),
            ("model addresses", lambda d, l, b: d["story.json"]["models"].clear()),
        ]
        for message, mutate in cases:
            with self.subTest(message=message, mutation=mutate.__code__.co_firstlineno):
                source = {}
                story_site_tree(source, mutate=mutate)
                with self.assertRaisesRegex(CompanionError, message):
                    companions._verify(source.__getitem__, source)

    def test_story_audio_matches_player_missing_cue_silence_and_acb_closure(self):
        # Baseline fixture already carries:
        # - sound 7 (`missing_voice_036`) in episode.sounds but not in cues.json (Case A unreferenced row);
        # - `extra_acb` in cues.json but not in episode.sounds (extra ACB waveform cue);
        # - `UnusedSheet` in episode.cuesheets with no episode.sounds rows, still in story.audio with cues.json.
        source = {}
        story_site_tree(source)
        companions._verify(source.__getitem__, source)

        # Case B: an active command's VoiceIDs references sound 7 whose cue is absent from the ACB/cues.json.
        def active_missing_voice(docs, locales, binary):
            talk = next(row for row in docs["episode.json"]["commands"] if row["cmd"] == "Talk")
            talk["VoiceIDs"] = [4, 7]
        active_source = {}
        story_site_tree(active_source, mutate=active_missing_voice)
        companions._verify(active_source.__getitem__, active_source)

        def dup_artifact(docs, locales, binary):
            path = next(p for p in docs if p.startswith("resources/audio/") and docs[p]["address"] == "Cri/Sound/Sheet")
            artifact = copy.deepcopy(docs[path]["artifacts"][0])
            artifact["name"] = "00001.m4a"
            docs[path]["artifacts"].append(artifact)

        def bad_probe(docs, locales, binary):
            path = next(p for p in docs if p.startswith("resources/audio/") and docs[p]["address"] == "Cri/Sound/Sheet")
            stream = docs[path]["artifacts"][0]["metadata"]["probe"]["streams"][0]
            stream.update(time_base="1/13", duration_ts="3")

        def drop_audio_resource(docs, locales, binary):
            docs["episode.json"]["resources"] = [r for r in docs["episode.json"]["resources"]
                                                 if r["address"] != "Cri/Sound/Sheet"]

        cases = [
            ("Missing or orphan cues", lambda d, l, b: d["audio/Sheet/cues.json"].clear()),
            ("Missing or orphan cues", lambda d, l, b: d["audio/Sheet/cues.json"].pop("extra_acb")),
            ("Missing or orphan cues", lambda d, l, b: d["audio/Sheet/cues.json"].update(
                orphan=dict(d["audio/Sheet/cues.json"]["hello"], file="orphan.m4a"))),
            ("companion path|Missing cue sheet", lambda d, l, b: d["episode.json"]["sounds"]["7"].update(_soundCueSheetID=999)),
            ("companion path|Missing cue sheet", lambda d, l, b: d["episode.json"]["sounds"]["7"].update(_cueName="../escape")),
            ("Story audio directories differ from cue sheets", lambda d, l, b: d["story.json"]["audio"].pop("UnusedSheet")),
            ("Story audio directories differ from cue sheets", lambda d, l, b: d["story.json"]["audio"].update(Bogus="audio/Bogus")),
            ("Missing or invalid audio cue file", lambda d, l, b: d["audio/Sheet/cues.json"]["hello"].update(sampleRate=48000)),
            ("Missing or invalid audio cue file", lambda d, l, b: b.update({"audio/Sheet/hello.m4a": b"\0\0\0\x10ftyp" + b"EVILAAC!"})),
            ("no exact sample count", bad_probe),
            ("empty cue list", lambda d, l, b: d[next(p for p in d if p.startswith("resources/audio/") and
                d[p]["address"] == "Cri/Sound/Sheet")]["artifacts"][0]["metadata"].update(cues=[])),
            ("Duplicate exported audio cue", dup_artifact),
            ("story resource descriptors", lambda d, l, b: d.pop(next(p for p in d if p.startswith("resources/audio/") and
                d[p]["address"] == "Cri/Sound/Sheet"))),
            ("story resource descriptors", drop_audio_resource),
            ("Orphan common story files", lambda d, l, b: b.update(
                {"audio/Sheet/orphan.m4a": b["audio/Sheet/hello.m4a"]})),
        ]
        for message, mutate in cases:
            with self.subTest(message=message, mutation=mutate):
                root = {}
                story_site_tree(root, mutate=mutate)
                with self.assertRaisesRegex(CompanionError, message):
                    companions._verify(root.__getitem__, root)

    def test_story_resource_descriptor_owns_implicit_blob(self):
        def modify(change):
            def mutate(documents, locales, binary):
                path = next(p for p in documents if p.startswith("resources/frame/"))
                change(documents, path, documents[path]["artifacts"][0])
            return mutate

        cases = [
            ("orphan story resource", lambda d, p, a: d.pop(p)),
            ("orphan story resource", lambda d, p, a: d.update({p.replace("frame", "still"): d[p]})),
            ("descriptor identity", lambda d, p, a: d[p].update(address="Adv/Frame/other")),
            ("resource artifact", lambda d, p, a: a.update(mime="image/png")),
            ("resource artifact", lambda d, p, a: a.update(sha256="0" * 64)),
            ("byte count mismatch", lambda d, p, a: a.update(bytes=a["bytes"] + 1)),
            ("resource artifact", lambda d, p, a: d[p]["artifacts"].append(a)),
            ("resource artifact", lambda d, p, a: a.update(name="elsewhere/prefab.json")),
        ]
        for message, change in cases:
            with self.subTest(message=message, change=change.__code__.co_firstlineno):
                source = {}
                story_site_tree(source, mutate=modify(change))
                with self.assertRaisesRegex(CompanionError, message):
                    companions._verify(source.__getitem__, source)
        source = {}
        story_site_tree(source)
        common = json.loads(source["stories/1.json"])["files"]
        entry = next(entry for path, entry in common.items() if path.startswith("resources/frame/"))
        asset = json.loads(source[entry["asset"]])["artifacts"][0]["asset"]
        self.assertNotIn(asset, {entry.get("asset") for entry in common.values()})
        source[asset] = bytes(len(source[asset]))
        with self.assertRaisesRegex(CompanionError, "hash or byte count mismatch"):
            companions._verify(source.__getitem__, source)

    def test_story_index_matches_all_manifest_facts_and_uncompressed_sizes(self):
        source = {}
        story_site_tree(source)
        for key in ("sourceRegion", "sourceLocale", "regions", "apkSha256"):
            with self.subTest(origin=key):
                modified = source.copy()
                index = json.loads(source["models.json"])
                index["models"][0][key] = "wrong"
                modified["models.json"] = encode(index)
                with self.assertRaisesRegex(CompanionError, "Model summary differs"):
                    companions._verify(modified.__getitem__, modified)
        for key in ("models", "common", "languages", "titles", "regions", "audioFormat", "commands", "language"):
            with self.subTest(key=key):
                modified = source.copy()
                index = json.loads(source["stories.json"])
                row = index["stories"][0]
                if key in row["size"]:
                    row["size"][key] = 0
                else:
                    row[key] = "wrong"
                modified["stories.json"] = encode(index)
                with self.assertRaisesRegex(CompanionError, "index facts or sizes"):
                    companions._verify(modified.__getitem__, modified)

    def test_tw_and_jp_story_roots_are_independent_and_allow_same_model_ids(self):
        tw = story_site_tree(self.source)
        jp = story_site_tree(self.source, "jp/", shared_ui=True)
        hashes, metadata = companions.verify(self.source)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))
        self.assertEqual(metadata["roots"], ["jp/stories.json", "stories.json"])
        self.assertEqual(metadata["counts"]["stories"], 2)
        self.assertEqual(metadata["counts"]["models"], 2)
        self.assertEqual({name for name in hashes if name.startswith("assets/")}, tw)
        self.assertEqual({name for name in hashes if name.startswith("jp/assets/")}, jp)

    def test_story_roots_reject_cross_root_asset_refs_and_jp_orphans(self):
        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            story_site_tree(root, "jp/")
            jp_asset = next((root / "jp/assets").glob("*.json.gz"))
            jp_asset.unlink()
            with self.assertRaises(CompanionError):
                companions.verify(root)

        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            story_site_tree(root, "jp/")
            orphan = b"orphan jp asset"
            write(root, f"jp/assets/{digest(orphan)}.json", orphan)
            with self.assertRaises(CompanionError):
                companions.verify(root)

    def test_story_site_rejects_bad_references_assets_orphans_urls_and_unknown_files(self):
        mutations = [
            ("story path", lambda root: write(root, "stories.json", encode(dict(format="ournotes.stories/1", stories=[
                dict(id="1", advId=1, manifest="https://invalid.example/1.json")])))),
            ("story model", lambda root: write(root, "stories/1.json", encode(dict(
                format="ournotes.story-manifest/2", root="../", advId=1, story={}, files={}, languages={"en": {"files": {}}},
                models={"m": "models/missing.json"})))),
            ("external page URL", lambda root: write(root, "story/index.html", b'<a href="https://invalid.example">x</a>')),
            ("orphan manifest", lambda root: write(root, "stories/2.json", b"{}")),
            ("orphan asset", lambda root: write(root, f"assets/{digest(b'orphan')}.json", b"orphan")),
            ("unknown file", lambda root: write(root, "live2d/unknown.exe", b"not a producer file")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                story_site_tree(root)
                mutate(root)
                with self.assertRaises(CompanionError):
                    companions.verify(root)

        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            story_site_tree(root)
            asset = next(root.glob("assets/*.json.gz"))
            asset.write_bytes(asset.read_bytes() + b"bad")
            with self.assertRaises(CompanionError):
                companions.verify(root)

    def test_song_page_exact_closure_metadata_and_attack_cases(self):
        songs_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        self.assertEqual(len([name for name in hashes if name.startswith("songs/")]), 10)
        self.assertEqual(metadata["songs"]["player_commit"], "a" * 40)
        self.assertEqual(len(metadata["songs"]["content_sha256"]), 64)
        self.assertEqual(metadata["counts"]["songs"], 1)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))

        cases = [
            ("extra song file", lambda root: write(root, "songs/extra.js", b"extra")),
            ("missing song file", lambda root: (root / "songs/replay-worker.js").unlink()),
            ("external URL", lambda root: write(root, "songs/catalog.js", b"fetch('https://invalid.example')")),
            ("lookalike domain", lambda root: write(root, "songs/catalog.js", b"fetch('https://bdon.moe.evil.example/')")),
            ("invalid player commit", lambda root: write(root, "build.json", encode(dict(player_commit="short")))),
            ("content sha mismatch", lambda root: write(root, "build.json", encode(dict(
                player_commit="a" * 40, content_sha256="0" * 64)))),
        ]
        for label, mutate in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                songs_tree(root)
                mutate(root)
                with self.assertRaises(CompanionError):
                    companions.verify(root)

        with tempfile.TemporaryDirectory(dir=self.base) as tmp:
            root = Path(tmp)
            songs_tree(root)
            write(root, "songs/catalog.js", b'export const M = "https://bdon.moe/"; const A = "https://assets.bdon.moe";')
            write(root, "songs/songs.js", b'const SVG = "http://www.w3.org/2000/svg"; const R = "https://github.com/empty-sekai/ournotes-player";')
            companions.verify(root)

    def test_slidepuzzle_manifest_closure_stage_restore_and_attacks(self):
        puzzle_tree(self.source)
        hashes, metadata = companions.verify(self.source)
        self.assertEqual(metadata["slidepuzzle"], {"files": 2})
        self.assertEqual(metadata["counts"]["slidepuzzle"], 1)
        revision = companions.stage(self.store, self.source)
        self.assertEqual(companions.restore(self.store, revision), (hashes, metadata))

        cases = [
            ("unknown format", lambda root, doc: doc.update(format="unknown/1")),
            ("wrong sha", lambda root, doc: doc["files"]["main.js"].update(sha256="0" * 64)),
            ("unsafe mime", lambda root, doc: doc["files"]["main.js"].update(mime="application/vnd.android.package-archive")),
            ("orphan dist file", lambda root, doc: write(root, "slidepuzzle/dist/orphan.js", b"orphan")),
            ("external URL", lambda root, doc: write(root, "slidepuzzle/dist/main.js", b"fetch('https://invalid.example')")),
        ]
        for label, mutate in cases:
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                puzzle_tree(root)
                manifest_path = root / "slidepuzzle/manifest.json"
                doc = json.loads(manifest_path.read_bytes())
                mutate(root, doc)
                manifest_path.write_bytes(encode(doc))
                with self.subTest(label=label), self.assertRaises(CompanionError):
                    companions.verify(root)

    def test_both_game_ui_regions(self):
        ui_tree(self.source)
        ui_tree(self.source, "jp")
        _, metadata = companions.restore(self.store, companions.stage(self.store, self.source))
        self.assertEqual(set(metadata["game_ui"]), {"tw", "jp"})
        self.assertEqual(metadata["counts"]["game_ui"], 2)

    def test_missing_previously_published_region_is_rejected(self):
        ui_tree(self.source)
        ui_tree(self.source, "jp")
        prior = companions.stage(self.store, self.source)
        other = self.base / "other"
        other.mkdir()
        ui_tree(other)
        with self.assertRaises(CompanionError):
            companions.stage(self.store, other, prior)

    def test_metadata_is_revalidated_not_trusted(self):
        ui_tree(self.source)
        rev = companions.stage(self.store, self.source)
        data = json.loads(self.store.read(version_key(rev, "companions"))[0])
        data["metadata"]["bytes"] += 1
        changed = encode(data)
        forged = digest(changed)
        self.store.write(version_key(forged, "companions"), changed)
        with self.assertRaises(CompanionError):
            companions.restore(self.store, forged)

    def test_sha_objects_and_indexes_are_checked(self):
        ui_tree(self.source)
        revision = companions.stage(self.store, self.source)
        hashes, _ = companions.restore(self.store, revision)
        sha = next(iter(hashes.values()))
        key = companions.blob_key(sha)
        self.store.write(key, b"tampered", self.store.read(key)[1])
        with self.assertRaises(CompanionError):
            companions.restore(self.store, revision)
        with self.assertRaises(CompanionError):
            companions.stage(self.store, self.source)
        with self.assertRaises(CompanionError):
            companions.restore(self.store, "0" * 64)

    def test_changed_file_during_stage_fails(self):
        ui_tree(self.source)
        validated = companions.verify(self.source)
        target = next(self.source.rglob("pack.json"))
        target.write_bytes(b"changed")
        with patch.object(companions, "verify", return_value=validated):
            with self.assertRaises(Conflict):
                companions.stage(self.store, self.source)

    def test_missing_file_and_key(self):
        manifest, _ = ui_tree(self.source)
        pack = self.source / manifest.rsplit("/", 1)[0] / "pack.json"
        pack.unlink()
        with self.assertRaises(CompanionError):
            companions.verify(self.source)
        other = self.base / "other"
        other.mkdir()
        ui_tree(other, mutate=lambda doc, files: doc.pop("entries"))
        with self.assertRaises(CompanionError):
            companions.verify(other)

    def test_unreferenced_whitelisted_file_is_rejected(self):
        manifest, _ = ui_tree(self.source)
        write(self.source, manifest.rsplit("/", 1)[0] + "/orphan.json", b"{}")
        with self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_unreferenced_manifest_record_is_rejected(self):
        def mutate(doc, resources):
            resources["orphan.json"] = b"{}"
            doc["files"]["orphan.json"] = dict(sha256=digest(b"{}"), size=2, mime="application/json")
        ui_tree(self.source, mutate=mutate)
        with self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_unknown_schemas_and_raw_apk_are_rejected(self):
        for name in ("base.apk", "models/model.bin", "slidepuzzle/dist/main.apk", "songs/bonus.js", "assets/Cubism.js"):
            with self.subTest(name=name), self.assertRaises(CompanionError):
                companions.allowed_name(name)
        for schema in ("unknown/1", "moenotes.game-ui-library/2"):
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                ui_tree(Path(tmp), mutate=lambda doc, files: doc.update(schema=schema))
                with self.assertRaises(CompanionError):
                    companions.verify(Path(tmp))

    def test_traversal_and_redirect_references_are_rejected(self):
        for value in ("../private.json", "/private.json", "https://invalid.example/x.json", "//example/x.json",
                      "assets/%2e%2e/x", "assets/x?download=1", "C:/secret", "x\\secret", "x/../y", "NUL"):
            with self.subTest(value=value), self.assertRaises((CompanionError, ValueError)):
                companions.path_name(value)
        for path in ("../outside.json", "https://invalid.example/redirect"):
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                ui_tree(Path(tmp), mutate=lambda doc, files: doc["entries"]["formationSlot"].update(file=path))
                with self.assertRaises(CompanionError):
                    companions.verify(Path(tmp))

    def test_symlink_is_rejected_even_if_not_referenced(self):
        ui_tree(self.source)
        target = self.base / "outside.json"
        target.write_bytes(b"{}")
        link = self.source / "linked.json"
        try:
            os.symlink(target, link)
        except OSError:
            self.skipTest("OS does not permit symlink creation")
        with self.assertRaises(ValueError):
            companions.verify(self.source)

    def test_duplicate_json_keys_nonfinite_and_unsafe_types(self):
        for data in (b'{"a":1,"a":2}', b'{"a":NaN}', b'\xff', b'{'):
            with self.subTest(data=data), self.assertRaises(CompanionError):
                companions.parse_json(data)
        with self.assertRaises(CompanionError):
            companions._integer(True, "test")
        for bad_sha in (None, "", "A" * 64, "../x", 3):
            with self.assertRaises(ValueError if False else Exception):
                companions.blob_key(bad_sha)

    def test_recognition_closed_bundle_and_counts(self):
        pins, _ = recognition_tree(self.source)
        with synthetic_pins(pins):
            hashes, metadata = companions.verify(self.source)
            rev = companions.stage(self.store, self.source)
            self.assertEqual(companions.restore(self.store, rev), (hashes, metadata))
        self.assertEqual(metadata["counts"], {"recognition": 1, "recognition_member": 1, "recognition_snap": 1})
        self.assertEqual(metadata["roots"], ["recognition/current.json"])

    def test_recognition_accepts_nnnotes_catalog_table_records_and_reference_steps(self):
        pins, _ = recognition_tree(self.source)

        def rebuild(mutate):
            pointer = json.loads((self.source / "recognition/current.json").read_bytes())
            bundle_path = self.source / f"assets/{pointer['bundle']['sha256']}.json"
            bundle = json.loads(bundle_path.read_bytes())
            gallery_record = bundle["files"]["gallery/manifest.json"]
            gallery_path = self.source / gallery_record["path"]
            gallery = json.loads(gallery_path.read_bytes())
            mutate(gallery)
            gallery["galleryId"] = digest(encode({k: v for k, v in gallery.items() if k != "galleryId"}))
            raw_gallery = encode(gallery)
            new_gallery_path = f"assets/{digest(raw_gallery)}.json"
            write(self.source, new_gallery_path, raw_gallery)
            if new_gallery_path != gallery_record["path"]:
                (self.source / gallery_record["path"]).unlink()
            bundle["files"]["gallery/manifest.json"] = {
                "path": new_gallery_path, "sha256": digest(raw_gallery), "bytes": len(raw_gallery),
                "contentType": "application/json"}
            raw_bundle = encode(bundle)
            new_bundle_path = self.source / f"assets/{digest(raw_bundle)}.json"
            if new_bundle_path != bundle_path:
                bundle_path.unlink()
            new_bundle_path.write_bytes(raw_bundle)
            pointer["bundle"] = {"sha256": digest(raw_bundle), "bytes": len(raw_bundle)}
            write(self.source, "recognition/current.json", encode(pointer))

        rebuild(lambda gallery: (
            gallery["catalog"][0].update(tables={"MasterCharacter": {"sha256": digest(b"table"), "bytes": 5}}),
            [card["art"].update(reference=[{"size": [2, 2], "filter": "lanczos"},
                                            {"size": [1, 1], "filter": "bilinear"}])
             for card in gallery["cards"]]))
        with synthetic_pins(pins):
            hashes, metadata = companions.verify(self.source)
        self.assertEqual(metadata["counts"]["recognition_member"], 1)
        self.assertTrue(hashes)

        for mutate in (
            lambda gallery: gallery["catalog"][0].update(tables={"MasterCharacter": {"sha256": digest(b"t"), "bytes": 0}}),
            lambda gallery: gallery["catalog"][0].update(tables={"MasterCharacter": {"sha256": digest(b"t")}}),
            lambda gallery: gallery["catalog"][0].update(tables={"MasterCharacter": {"sha256": "A" * 64, "bytes": 1}}),
            lambda gallery: gallery["cards"][0]["art"].update(reference=[{"size": [1, 1]}]),
            lambda gallery: gallery["cards"][0]["art"].update(reference=[{"size": [1, 1], "filter": "x", "extra": 1}]),
            lambda gallery: gallery["cards"][0]["art"].update(reference=[{"box": [0, 0, 1, 1], "size": [0, 1], "filter": "x"}]),
        ):
            with tempfile.TemporaryDirectory(dir=self.base) as temp:
                root = Path(temp)
                local_pins, _ = recognition_tree(root)
                pointer = json.loads((root / "recognition/current.json").read_bytes())
                bundle_path = root / f"assets/{pointer['bundle']['sha256']}.json"
                bundle = json.loads(bundle_path.read_bytes())
                gallery_record = bundle["files"]["gallery/manifest.json"]
                gallery_path = root / gallery_record["path"]
                gallery = json.loads(gallery_path.read_bytes())
                mutate(gallery)
                gallery["galleryId"] = digest(encode({k: v for k, v in gallery.items() if k != "galleryId"}))
                raw_gallery = encode(gallery)
                new_gallery_path = f"assets/{digest(raw_gallery)}.json"
                write(root, new_gallery_path, raw_gallery)
                if new_gallery_path != gallery_record["path"]:
                    (root / gallery_record["path"]).unlink()
                bundle["files"]["gallery/manifest.json"] = {
                    "path": new_gallery_path, "sha256": digest(raw_gallery), "bytes": len(raw_gallery),
                    "contentType": "application/json"}
                raw_bundle = encode(bundle)
                new_bundle_path = root / f"assets/{digest(raw_bundle)}.json"
                if new_bundle_path != bundle_path:
                    bundle_path.unlink()
                new_bundle_path.write_bytes(raw_bundle)
                pointer["bundle"] = {"sha256": digest(raw_bundle), "bytes": len(raw_bundle)}
                write(root, "recognition/current.json", encode(pointer))
                with synthetic_pins(local_pins), self.assertRaises((CompanionError, IntegrityError)):
                    companions.verify(root)

    def test_arbitrary_runtime_is_rejected_despite_self_consistent_hashes(self):
        recognition_tree(self.source)
        with self.assertRaisesRegex(CompanionError, "Runtime is outside"):
            companions.verify(self.source)

    def test_pinned_model_cannot_be_rebound_to_another_role(self):
        pins, _ = recognition_tree(self.source,
            mutate_models=lambda models, refs: models["locator"].update(model=refs["encoders"]["member"]))
        with synthetic_pins(pins), self.assertRaisesRegex(CompanionError, "exact MIT allowlist"):
            companions.verify(self.source)

    def test_missing_recognition_runtime_is_not_fetched(self):
        pins, _ = recognition_tree(self.source)
        (self.source / f"assets/{pins['runtime/ort-wasm-simd-threaded.wasm'][0]}.wasm").unlink()
        with synthetic_pins(pins):
            with self.assertRaisesRegex(CompanionError, "Missing referenced companion file"):
                companions.verify(self.source)

    def test_recognition_missing_keys_count_changes_redirect_and_extra_assets(self):
        mutations = [lambda b: b.pop("entries"), lambda b: b["counts"].update(member=2),
                     lambda b: b["files"]["models/locator.onnx"].update(path="https://invalid.example/redirect"),
                     lambda b: b.update(format="moenotes.recognition-bundle/1")]
        for mutate in mutations:
            with tempfile.TemporaryDirectory(dir=self.base) as tmp:
                root = Path(tmp)
                pins, _ = recognition_tree(root, mutate)
                with synthetic_pins(pins), self.assertRaises(CompanionError):
                    companions.verify(root)
        pins, _ = recognition_tree(self.source)
        write(self.source, f"assets/{digest(b'orphan')}.bin", b"orphan")
        with synthetic_pins(pins), self.assertRaises(CompanionError):
            companions.verify(self.source)

    def test_prepare_local_empty_output_and_external_pinned_lock(self):
        ui_tree(self.source)
        files, metadata = companions.verify(self.source)
        output = self.base / "out"
        output.mkdir()
        self.assertEqual(prepare(output, self.source), metadata)
        self.assertEqual(companions.verify(output), (files, metadata))
        lock_data = encode(dict(format=companions.LOCK_FORMAT, root="source", files=files))
        lock = self.base / "lock.json"
        lock.write_bytes(lock_data)
        locked_out = self.base / "locked-out"
        self.assertEqual(prepare(locked_out, locked_input=lock, locked_sha256=digest(lock_data)), metadata)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock, locked_sha256="0" * 64)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock)
        changed = copy.deepcopy(files)
        changed[next(iter(changed))] = "0" * 64
        lock_data = encode(dict(format=companions.LOCK_FORMAT, root="source", files=changed))
        lock.write_bytes(lock_data)
        with self.assertRaises(CompanionError):
            prepare(self.base / "bad", locked_input=lock, locked_sha256=digest(lock_data))
        self.assertFalse((self.base / "bad").exists())

    def test_prepare_cannot_replace_existing_files_or_overlap_source(self):
        ui_tree(self.source)
        output = self.base / "out"
        output.mkdir()
        (output / "keep").write_bytes(b"user")
        with self.assertRaises(CompanionError):
            prepare(output, self.source)
        self.assertEqual((output / "keep").read_bytes(), b"user")
        with self.assertRaises(CompanionError):
            prepare(self.source / "nested", self.source)
        with self.assertRaises(CompanionError):
            prepare(self.base / "out2")

    def test_lock_cannot_point_to_parent_or_url(self):
        lock = self.base / "lock.json"
        for root in ("../source", "/source", "https://invalid.example/data"):
            data = encode(dict(format=companions.LOCK_FORMAT, root=root, files={"x": "0" * 64}))
            lock.write_bytes(data)
            with self.assertRaises(CompanionError):
                locked_source(lock, digest(data))

    def test_prepare_merges_independently_verified_companion_closures(self):
        stories = self.base / "stories-input"
        songs = self.base / "songs-input"
        puzzle = self.base / "puzzle-input"
        for root in (stories, songs, puzzle):
            root.mkdir()
        story_site_tree(stories)
        songs_tree(songs)
        puzzle_tree(puzzle)
        output = self.base / "merged-output"
        metadata = prepare(output, sources=[stories, songs, puzzle])
        self.assertEqual(set(metadata["families"]), {"story_site", "songs", "slidepuzzle"})
        self.assertEqual(companions.verify(output)[1], metadata)

    def test_prepare_rejects_conflicting_paths_across_companion_closures(self):
        first, second = self.base / "ui-first", self.base / "ui-second"
        first.mkdir()
        second.mkdir()
        story_site_tree(first)
        story_site_tree(second)
        write(second, "story/index.html", b"<html>different verified player page</html>")
        companions.verify(first)
        companions.verify(second)
        output = self.base / "conflicting-merge"
        with self.assertRaisesRegex(CompanionError, "Conflicting companion files"):
            prepare(output, sources=[first, second])
        self.assertFalse(output.exists())

    def test_module_cli_is_offline_and_reports_counts(self):
        ui_tree(self.source)
        result = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(self.source),
                                 "--output", str(self.base / "cli-out")], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["counts"]["game_ui"], 1)
        self.assertEqual(main(["--output", str(self.base / "no"), "--source", "https://invalid.example/private"]), 2)

    def test_module_cli_stages_synthetic_story_songs_and_puzzle_source(self):
        story_site_tree(self.source)
        songs_tree(self.source)
        puzzle_tree(self.source)
        result = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(self.source),
                                 "--output", str(self.base / "cli-site-out")], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        metadata = json.loads(result.stdout)
        self.assertEqual(set(metadata["families"]), {"story_site", "songs", "slidepuzzle"})
        self.assertEqual(metadata["counts"]["stories"], 1)
        self.assertEqual(metadata["counts"]["songs"], 1)
        self.assertEqual(metadata["counts"]["slidepuzzle"], 1)
        self.assertEqual(companions.verify(self.base / "cli-site-out")[1], metadata)

        bad_source = self.base / "cli-bad-source"
        bad_source.mkdir()
        story_site_tree(bad_source)
        songs_tree(bad_source)
        puzzle_tree(bad_source)
        write(bad_source, "songs/replay-worker.js", b"import('https://invalid.example/worker.js')")
        rejected = subprocess.run([sys.executable, "-B", "-m", "deploy.prepare_sites", "--source", str(bad_source),
                                   "--output", str(self.base / "cli-bad-out")],
                                  capture_output=True, text=True, check=False)
        self.assertEqual(rejected.returncode, 2)
        self.assertFalse((self.base / "cli-bad-out").exists())


if __name__ == "__main__":
    unittest.main()
