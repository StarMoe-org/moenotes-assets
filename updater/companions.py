"""Offline, fail-closed import of *built* companion data into one asset release.

Supported producer contracts: nnnotes recognition bundle /2 (a complete OUT/site,
including --runtime-dir pins), moenotes game-ui-library/1, the local nnnotes story
site, the exact songs page closure, and a manifest-pinned local slidepuzzle dist.
No network clients, APK extraction, bucket migration, source-code execution or
credential access live here. Raw APKs and proprietary Cubism/MotionSync runtimes
are never accepted.

Integration: stage(store, local_root, previous_revision) returns the immutable
companions collection revision; restore returns (site-relative SHA map, metadata).
Copy each load(store, sha) to that relative site path inside the same root release.
A staged collection does NOT activate any current/root pointer.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re
import stat
import zipfile
from io import BytesIO
from collections import Counter
from pathlib import Path

from . import demand
from .publication import IntegrityError, checked_hash, digest, encode, read_version, version_key
from .storage import Conflict, _reject_links, _validate_key


FORMAT = "moenotes.companions/1"
LOCK_FORMAT = "moenotes.companions-input/1"
MAX_FILES = 2_000_000
MAX_FILE_BYTES = 256 << 20
MAX_TOTAL_BYTES = 128 << 30
MAX_JSON_BYTES = 16 << 20
_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
_ASSET = re.compile(r"assets/([0-9a-f]{64})\.(json|onnx|bin|js|mjs|wasm)\Z")
_SITE_ASSET = re.compile(r"assets/([0-9a-f]{64})\.([a-z0-9]+)(?:\.(gz|br))?\Z")
_UI = re.compile(r"game-ui/(tw|jp)/([0-9a-f]{64})/manifest\.json\Z")
_UI_FILE = re.compile(r"game-ui/(tw|jp)/[0-9a-f]{64}/[A-Za-z0-9_./-]+\.(json|png|webp|jpg|jpeg)\Z")
_STORY_MANIFEST = re.compile(r"stories/(?:[A-Za-z0-9][A-Za-z0-9_-]{0,31}/)?[0-9]+\.json\Z")
_STORY_COMMON_FILES = ("story.json", "episode.json", "scene.json")
_STORY_LOCALES = {"ja": (0, "japanese"), "en": (1, "english"), "zh-Hant": (2, "traditionalChinese"),
                  "zh-Hans": (3, "simplifiedChinese"), "ko": (4, "korean")}
_STORY_LANGUAGE_FILES = ("ui/fonts.json", "ui/languages.json")
_STORY_MEDIA = {"frames": "frames.json", "effects": "effects.json", "postEffects": "posteffects.json",
                "stills": "stills.json", "talkWindows": "talkwindows.json", "chat": "chat.json",
                "videos": "videos/videos.json"}
_STORY_COMMANDS = ("In Out Talk Delay Shake FadeOut FadeIn Focus Cmd8 Forward Back Flash Brightness MoveToRight "
                   "MoveToLeft Bgm SoundVolume Expression Pause Resume Location Motion Cmd22 Character Costume Stage "
                   "Movie Clip Subtitles Wait Still Se Angle Pan Tilt TalkWindow ChatWindow ChatTalk ChatStamp ChatRead "
                   "ChoiceSet ChoiceShow GoTo PostEffect Frame Timeline Look Pedestal Track DoF Role CameraShake Voice "
                   "Zoom Effect Alpha ForceAuto StageEnv RimLight CancelDelay MoveToUp MoveToDown MoveToForward "
                   "MoveToBack MoveToDirection ChatTyping LookTarget PanV2 MotionLoop EyeBlink").split()
_TMP_CLASSES = {"TextMeshProUGUI", "RubyTextMeshProUGUI", "RubyEmojiTextMeshProUGUI"}
_STORY_PNG = re.compile(r"(?:ui/)?assets/([0-9a-f]{64})\.png\Z")
_STORY_FACTS = {"advId", "asset", "playbackMode", "titles", "groups", "commands", "commandCount", "language", "languages"}
_STORY_RESOURCE_KINDS = {"live2d", "stage", "still", "frame", "effect", "posteffect", "timeline", "chatstamp",
                         "audio", "video", "talkwindow", "transition", "chatwindow", "chaticon"}
_MODEL_MANIFEST = re.compile(r"models/[A-Za-z0-9][A-Za-z0-9_.-]*\.json\Z")
_PAGE_SUFFIXES = {"css", "html", "ico", "js", "json", "map", "mjs", "png", "jpg", "jpeg", "svg", "txt", "webp",
                  "ttf", "woff", "woff2"}
_SITE_ASSET_SUFFIXES = {"atlas", "bin", "css", "exp3", "flac", "glb", "glsl", "html", "jpg", "jpeg", "js", "json", "jsonl", "m4a", "moc3", "mjs", "motion3",
                        "physics3", "png", "pose3", "prefab", "skel", "svg", "txt", "webp", "webm"}
_SONG_FILES = {"songs/index.html", "songs/catalog.js", "songs/expectation.js", "songs/ranking.js", "songs/pareto.js",
               "songs/songs.js", "songs/text.js", "songs/replay-panel.js", "songs/replay-worker.js", "songs/replay-preset.js"}
_PLAYER_BUNDLES = {"ournotes-player.element.min.js", "ournotes-player.story.element.min.js", "ournotes-player.live2d.element.min.js"}
_MIME = {"json": "application/json", "onnx": "application/octet-stream", "bin": "application/octet-stream",
         "js": "text/javascript", "mjs": "text/javascript", "wasm": "application/wasm",
         "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
_SITE_MIME = {"css": {"text/css"}, "exp3": {"application/octet-stream"},
              "glsl": {"text/plain", "text/plain; charset=utf-8"}, "html": {"text/html"},
              "ico": {"image/x-icon", "image/vnd.microsoft.icon"}, "jpg": {"image/jpeg"}, "jpeg": {"image/jpeg"},
              "js": {"text/javascript", "application/javascript"}, "json": {"application/json"}, "jsonl": {"application/json"},
              "m4a": {"audio/mp4", "audio/aac"}, "map": {"application/json"}, "moc3": {"application/octet-stream"},
              "mjs": {"text/javascript", "application/javascript"}, "motion3": {"application/octet-stream"},
              "physics3": {"application/json"}, "png": {"image/png"}, "pose3": {"application/json"},
              "prefab": {"application/json"}, "svg": {"image/svg+xml"}, "txt": {"text/plain"},
              "webp": {"image/webp"}, "woff": {"font/woff"}, "woff2": {"font/woff2"}, "ttf": {"font/ttf"},
              "wasm": {"application/wasm"}}
_URL_BYTES = re.compile(rb"(?i)(?:[a-z][a-z0-9+.-]*://[^\s\"'<>`\\),;]+|(?<![:\w])//[a-z0-9.-]+(?:[/:?#]|$))")
_ALLOWED_URL_PREFIXES = (
    b"http://www.w3.org/2000/svg",
    b"http://www.w3.org/1999/xhtml",
    b"http://www.w3.org/1999/xlink",
    b"https://bdon.moe/",
    b"https://assets.bdon.moe/",
    b"https://storage.bdon.moe/",
    b"https://storage-2.pjsk.moe/",
    b"https://github.com/empty-sekai/",
    b"https://github.com/starmoe-org/",
    b"https://cubism.live2d.com/sdk-web/cubismcore/",
)
_ALLOWED_URL_EXACT = frozenset({
    b"https://bdon.moe",
    b"https://assets.bdon.moe",
    b"https://storage.bdon.moe",
    b"https://storage-2.pjsk.moe",
    # Documentation link embedded in the exact-pinned MIT ONNX Runtime Web glue (RECOGNITION_PINS).
    b"https://web.dev/cross-origin-isolation-guide/",
})

# Exact recognition-runtime.json /2 dependency closure. The runtime entries are
# the published ONNX Runtime Web MIT pins; the seven ONNX model pins are the
# nnnotes-recognition model set. No arbitrary manifest-provided code is trusted.
RECOGNITION_PINS = {
    "runtime/ort.wasm.min.js": ("faece07e84faa9001f5104bbe4e5c70861d06cb2376a0dea1fa0ad33a67adc81", 50196, "js"),
    "runtime/ort-wasm-simd-threaded.mjs": ("e13f7f94fc51b4ca72b12faeb1ee95f4ace6dfbc8939bc718aabdc0a27c4299b", 24381, "mjs"),
    "runtime/ort-wasm-simd-threaded.wasm": ("3398c10d07d229bd91b364548e130e0e51a8e5704b88c7c083ebbeb78842dee2", 14239897, "wasm"),
    "models/locator.onnx": ("f160f2a5022a9ff1295426014bd03a76815d42a0bba8826dda93d8dc54120ec6", 11675830, "onnx"),
    "models/member-encoder.onnx": ("e2110efcbef161a7f0783841d07be6f7da742ccd6a5406361e59ae728a837b9a", 4898076, "onnx"),
    "models/snap-encoder.onnx": ("ef3db30237d3d840727c298c7100b86c56dfec77a83aff6faa7712bfcee33b93", 4898076, "onnx"),
    "models/member-fields.onnx": ("bc6ff2c7221d0ea197661dd6670fb12d3bd8d0e6811c00b8caa904a793b59264", 1356781, "onnx"),
    "models/snap-fields.onnx": ("fa35b8a80688e3c1f92b3dbd6c567364b842a3a8f25387fac0879b7f740591b4", 1310681, "onnx"),
    "models/member-rank.onnx": ("e8e8daa2a28def53b7d1baca281980db118fc9a3364cfde02f4bd8b3f8af68fc", 809753, "onnx"),
    "models/snap-rank.onnx": ("38c5eb44cecc3380bcc2adf3c0f59049e904b5618593950b27c2d552412883f1", 809753, "onnx"),
}
_RUNTIME_NAMES = {"glue": "runtime/ort.wasm.min.js", "module": "runtime/ort-wasm-simd-threaded.mjs",
                  "wasm": "runtime/ort-wasm-simd-threaded.wasm"}
MIT_RUNTIME = {role: RECOGNITION_PINS[name] for role, name in _RUNTIME_NAMES.items()}


class CompanionError(IntegrityError):
    pass


def path_name(value):
    if not isinstance(value, str) or len(value) > 512 or not _PATH.fullmatch(value):
        raise CompanionError("Invalid local companion path (URLs are not inputs)")
    try:
        _validate_key(value)
    except ValueError:
        raise CompanionError("Invalid local companion path") from None
    return value


def _fixed_metadata_name(name):
    if name == "build.json" or name in {"index", "meta"}:
        return True
    match = re.fullmatch(r"(?:index|meta)\.([A-Za-z0-9._-]+)", name)
    return bool(match and match[1].rsplit(".", 1)[-1].lower() in _PAGE_SUFFIXES)


def allowed_name(value):
    name = path_name(value)
    site_asset = _SITE_ASSET.fullmatch(name)
    page_file = (name.startswith(("story/", "live2d/"))
                 and name.rsplit(".", 1)[-1].lower() in _PAGE_SUFFIXES)
    bundle = name in _PLAYER_BUNDLES or (name.endswith(".js.map") and name[:-4] in _PLAYER_BUNDLES)
    jp_rel = name[3:] if name.startswith("jp/") else None
    jp_asset = _SITE_ASSET.fullmatch(jp_rel) if jp_rel is not None else None
    jp_page = (jp_rel is not None and jp_rel.startswith(("story/", "live2d/"))
               and jp_rel.rsplit(".", 1)[-1].lower() in _PAGE_SUFFIXES)
    jp_bundle = (jp_rel in _PLAYER_BUNDLES or
                 (jp_rel is not None and jp_rel.endswith(".js.map") and jp_rel[:-4] in _PLAYER_BUNDLES))
    jp_story = (jp_rel is not None and (
        jp_rel in {"stories.json", "models.json", "charts.json"}
        or _STORY_MANIFEST.fullmatch(jp_rel) or _MODEL_MANIFEST.fullmatch(jp_rel)
        or (jp_asset and jp_asset[2] in _SITE_ASSET_SUFFIXES) or jp_page or jp_bundle
    ))
    fixed_metadata = _fixed_metadata_name(name)
    puzzle = name == "slidepuzzle/manifest.json" or name.startswith("slidepuzzle/dist/")
    if not (name == "recognition/current.json" or _ASSET.fullmatch(name) or _UI_FILE.fullmatch(name)
            or name in {"stories.json", "models.json", "charts.json"} or _STORY_MANIFEST.fullmatch(name)
            or _MODEL_MANIFEST.fullmatch(name) or (site_asset and site_asset[2] in _SITE_ASSET_SUFFIXES)
            or page_file or bundle or fixed_metadata or name in _SONG_FILES or puzzle or jp_story):
        raise CompanionError(f"Unsupported companion path or unreviewed producer schema: {name}")
    if any(word in name.lower() for word in ("cubism", "motionsync")):
        raise CompanionError("Proprietary runtime files are excluded")
    if name.startswith("slidepuzzle/dist/") and name.rsplit(".", 1)[-1].lower() in {"apk", "apks", "xapk"}:
        raise CompanionError("Raw APK files are excluded")
    return name


def _integer(value, label, minimum=0, maximum=MAX_TOTAL_BYTES):
    if type(value) is not int or not minimum <= value <= maximum:
        raise CompanionError(f"Invalid {label}")
    return value


def _object(value, label, required=(), exact=False):
    if not isinstance(value, dict) or not set(required) <= value.keys() or (exact and set(value) != set(required)):
        raise CompanionError(f"Missing keys or unknown {label} structure")
    return value


def parse_json(data, label="companion JSON"):
    if len(data) > MAX_JSON_BYTES:
        raise CompanionError("Companion JSON exceeds size limit")

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise CompanionError("Duplicate JSON keys")
        return result

    def invalid(_):
        raise CompanionError("Non-finite JSON number")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError):
        raise CompanionError(f"Invalid {label}") from None


def _reject_external_urls(data, label):
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return
    for match in _URL_BYTES.finditer(data):
        url = match.group(0).lower()
        if url in _ALLOWED_URL_EXACT or url.startswith(_ALLOWED_URL_PREFIXES):
            continue
        raise CompanionError(f"External URL in local companion file: {label}")


def _is_apk(data):
    if not data.startswith(b"PK"):
        return False
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            names = set(archive.namelist())
        return "AndroidManifest.xml" in names and any(name.startswith("classes") and name.endswith(".dex") for name in names)
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def inventory(directory):
    root = Path(directory).absolute()
    _reject_links(root)
    if not root.is_dir():
        raise CompanionError("Companion input must be a local build directory")
    files, folded, total = set(), set(), 0
    pending = [root]
    while pending:
        parent = pending.pop()
        _reject_links(parent)
        with os.scandir(parent) as entries:
            for entry in entries:
                path = Path(entry.path)
                _reject_links(path)
                mode = entry.stat(follow_symlinks=False).st_mode
                name = path.relative_to(root).as_posix()
                path_name(name)
                if name.casefold() in folded:
                    raise CompanionError("Case-colliding companion paths")
                folded.add(name.casefold())
                if stat.S_ISDIR(mode):
                    pending.append(path)
                elif stat.S_ISREG(mode):
                    allowed_name(name)
                    size = entry.stat(follow_symlinks=False).st_size
                    if size > MAX_FILE_BYTES:
                        raise CompanionError("Companion file exceeds size limit")
                    files.add(name)
                    total += size
                else:
                    raise CompanionError("Only regular companion files are allowed")
                if len(folded) > MAX_FILES * 2 or len(files) > MAX_FILES or total > MAX_TOTAL_BYTES:
                    raise CompanionError("Companion directory exceeds limits")
    if not files:
        raise CompanionError("Companion input is empty")
    return files


def read_file(directory, name):
    path = Path(directory).absolute() / allowed_name(name)
    _reject_links(path)
    try:
        if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > MAX_FILE_BYTES:
            raise CompanionError("Invalid companion file type or size")
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        raise CompanionError(f"Missing companion file: {name}") from None
    if len(data) > MAX_FILE_BYTES:
        raise CompanionError("Companion file exceeds size limit")
    return data


def _array(value, label):
    if not isinstance(value, list):
        raise CompanionError(f"Invalid {label} array")
    return value


def _story_name(value, label):
    if not isinstance(value, str) or not value.strip():
        raise CompanionError(f"Invalid {label}")
    return value


def _story_id(value, label):
    if type(value) is not int and not isinstance(value, str) or not str(value).strip():
        raise CompanionError(f"Invalid {label} id")
    return str(value)


def _command_name(raw):
    raw = _integer(raw, "ADV command number")
    return _STORY_COMMANDS[raw] if raw < len(_STORY_COMMANDS) else f"Cmd{raw}"


def _story_episode(data, label, adv_id):
    episode = _object(parse_json(data, label), label, ("advId", "asset", "commandCount", "commands", "text", "sounds",
                                                       "cuesheets", "videos", "resources", "master", "title"))
    master = _object(episode["master"], f"{label} master", ("_id", "_advEpisodeAsset", "_playbackMode"))
    if (_integer(episode["advId"], "episode id", 1) != adv_id or _integer(master["_id"], "master id", 1) != adv_id
            or _story_name(episode["asset"], "episode asset") != master["_advEpisodeAsset"]):
        raise CompanionError(f"{label} episode identity mismatch")
    _integer(master["_playbackMode"], "story playback mode", 0, 1)
    for field in ("text", "sounds", "cuesheets", "videos"):
        for key, record in _object(episode[field], f"{label}.{field}").items():
            if not key or _story_id(_object(record, field).get("_id", key), field) != key:
                raise CompanionError(f"{label} mismatched {field} row")
    if _integer(episode["commandCount"], "command count") != len(_array(episode["commands"], "episode commands")):
        raise CompanionError(f"{label} command count mismatch")
    for command in episode["commands"]:
        _object(command, "story command", ("i", "cmd", "raw"))
        if (type(command["i"]) is not int or command["cmd"] != _command_name(command["raw"])
                or type(command.get("IgnoreData", False)) not in (bool, int)
                or any(not isinstance(command.get(k, ""), str) for k in ("TargetName", "TargetAssetName"))):
            raise CompanionError(f"{label} invalid command identity")
        if command.get("IgnoreData"):
            continue
        text_id = _story_id(command.get("AdvTextID", 0), "text")
        if text_id != "0" and text_id not in episode["text"]:
            raise CompanionError(f"{label} command references missing text")
        for voice in _array(command.get("VoiceIDs", []), "voice ids"):
            if _story_id(voice, "voice") not in episode["sounds"]:
                raise CompanionError(f"{label} command references missing voice")
    return episode


def _story_nodes(nodes, label):
    by_path = {}
    for node in _array(nodes, f"{label} nodes"):
        path = _story_name(_object(node, label).get("path"), f"{label} node path")
        if path in by_path:
            raise CompanionError(f"Duplicate {label} node {path}")
        by_path[path] = node
    return by_path


def _prefab_texts(record, label, group, statuses=None):
    prefix, root_type = {"frames": ("Adv/Frame/", "AdvFrame"), "windows": ("Adv/Chat/Prefabs/", "AdvChatWindow"),
                         "effects": ("Adv/Effect/", "AdvParticleEffect"), "stills": ("Adv/Still/", "AdvStill"),
                         "talkWindows": ("UI/Prefab/Parts/Adv/Talk/", "UIAdvTalkWindow")}[group]
    key = record.get("key")
    if key != prefix + label and not (group == "talkWindows" and key == "Emb" + prefix + label):
        raise CompanionError(f"Mismatched {group} prefab key: {label}")
    raw_nodes = _array(record.get("nodes"), f"{label} nodes")
    texts, seen, roots = set(), set(), 0
    for node in raw_nodes:
        path = _story_name(_object(node, label).get("path"), f"{label} node path")
        parent, _, name = path.rpartition("/")
        # Unity allows duplicate sibling GameObject names (e.g. decorative icons under one parent);
        # keep the root unique and reject ambiguous TMP text paths below.
        if (parent and parent not in seen) or (not parent and seen) or name != node.get("name"):
            raise CompanionError(f"Invalid {label} prefab hierarchy: {path}")
        if group != "effects":
            if not parent or node.get("rect") is not None:
                _object(node.get("rect"), f"{label} RectTransform")
        seen.add(path)
        for component in _array(node.get("components"), f"{label} components"):
            _object(component, f"{label} component")
            name = _story_name(component.get("class") or component.get("type"), "component type").rsplit(".", 1)[-1]
            if group != "effects" and (name in _TMP_CLASSES or name in ("Image", "RawImage")):
                _object(node.get("rect"), f"{label} RectTransform")
            if name == root_type and not parent:
                roots += 1
            if name in _TMP_CLASSES:
                if path in texts:
                    raise CompanionError(f"Ambiguous TMP component: {path}")
                texts.add(path)
            if statuses is not None and name == "AdvChatWindow":
                fields = _object(component.get("fields", component), "chat window fields")
                for key in ("_incomingCallStatusTextKey", "_lockScreenStatusTextKey"):
                    value = fields.get(key, component.get(key))
                    if value is None or value == "" or _story_id(value, "chat status") == "0":
                        if fields.get(key[:-3]) is not None:
                            raise CompanionError(f"Unbound chat status node: {key}")
                    else:
                        statuses.add(str(value))
    if roots != 1:
        raise CompanionError(f"Expected one {root_type} on {label} prefab root")
    return texts


def _story_png(data, path, descriptor=None):
    match = _STORY_PNG.fullmatch(path)
    if (not match or digest(data) != match[1] or len(data) < 24
            or not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")):
        raise CompanionError(f"Invalid story PNG or logical SHA-256: {path}")
    for key, pos in (("width", 16), ("height", 20)):
        dimension = int.from_bytes(data[pos:pos + 4], "big")
        if not dimension or (descriptor and key in descriptor and _integer(descriptor[key], key, 1) != dimension):
            raise CompanionError(f"Story PNG {key} mismatch: {path}")


def _story_textures(doc, files, used, ui=False):
    # The UI store resolves paths relative to ui/; scene/media descriptors live at the story root.
    stack = [(doc, None)]
    while stack:
        value, parent = stack.pop()
        if isinstance(value, list):
            stack.extend((item, None) for item in value)
        elif isinstance(value, dict):
            stack.extend((item, value if key == "texture" else None) for key, item in value.items())
        elif isinstance(value, str) and (value.startswith(("assets/", "ui/assets/")) or (parent and value.endswith(".png"))):
            if not _STORY_PNG.fullmatch(value):
                raise CompanionError(f"Invalid story texture path: {value}")
            logical = "ui/" + value if ui else value
            if logical not in files:
                raise CompanionError(f"Missing story texture: {logical}")
            _story_png(files[logical], logical, parent)
            used.add(logical)


def _story_audio_probe_int(value, upper):
    if type(value) is int:
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        number = int(value)
    else:
        raise CompanionError("Invalid story AAC probe integer")
    if number <= 0 or number > upper:
        raise CompanionError("Invalid story AAC probe integer")
    return number


def _story_audio_artifact_cues(metadata, label):
    """(cue names, (sampleRate, channels, samples)) from one AAC artifact's worker metadata.

    Mirrors C# BuildStoryAudioProjection's metadata/probe validation (StoryAudioSegment / StoryAudioProbe).
    """
    _object(metadata, f"{label} metadata", ("cues", "probe"))
    cue_values = _array(metadata["cues"], f"{label} cues")
    if not cue_values:
        raise CompanionError(f"{label} AAC artifact has an empty cue list")
    names = []
    for value in cue_values:
        cue = path_name(value.get("name") if isinstance(value, dict) else value)
        if "/" in cue:
            raise CompanionError(f"{label} has an unsafe AAC cue name")
        names.append(cue)
    probe = _object(metadata["probe"], f"{label} probe")
    streams = _array(probe.get("streams"), f"{label} probe streams")
    if len(streams) != 1:
        raise CompanionError(f"{label} AAC probe must contain exactly one stream")
    stream = _object(streams[0], f"{label} audio stream")
    if stream.get("codec_type") != "audio" or stream.get("codec_name") != "aac":
        raise CompanionError(f"{label} AAC probe has an unsupported stream")
    sample_rate = _story_audio_probe_int(stream.get("sample_rate"), 768_000)
    channels = _story_audio_probe_int(stream.get("channels"), 2)
    if channels not in (1, 2):
        raise CompanionError(f"{label} AAC probe has an unsupported channel count")
    duration_ts = _story_audio_probe_int(stream.get("duration_ts"), 2**63 - 1)
    time_base = stream.get("time_base")
    if not isinstance(time_base, str) or time_base.count("/") != 1:
        raise CompanionError(f"{label} AAC probe has an invalid time base")
    num_text, den_text = time_base.split("/")
    if any(not part or not part.isascii() or not part.isdigit() for part in (num_text, den_text)):
        raise CompanionError(f"{label} AAC probe has an invalid time base")
    numerator, denominator = int(num_text), int(den_text)
    if not (0 < numerator <= 2**63 - 1 and 0 < denominator <= 2**63 - 1):
        raise CompanionError(f"{label} AAC probe has an invalid time base")
    total = duration_ts * numerator * sample_rate
    samples, remainder = divmod(total, denominator)
    if remainder or samples <= 0 or samples > 2**63 - 1:
        raise CompanionError(f"{label} AAC probe has no exact sample count")
    return names, (sample_rate, channels, samples)


def _story_audio(story, episode, common, commands):
    sheets = {}
    for key, row in episode["cuesheets"].items():
        sheet = path_name(row.get("_cueSheetName"))
        if "/" in sheet or sheet in sheets.values():
            raise CompanionError("Duplicate or invalid cue sheet")
        sheets[key] = sheet
    for row in episode["sounds"].values():
        sheet = sheets.get(_story_id(row.get("_soundCueSheetID"), "cue sheet"))
        cue = path_name(row.get("_cueName"))
        if sheet is None or "/" in cue:
            raise CompanionError("Missing cue sheet or invalid cue name")
    for command in commands:
        if command["cmd"] not in ("Bgm", "Se", "Voice"):
            continue
        for key, value in command.items():
            if key.lower() in ("voiceid", "soundid", "bgmid", "seid") and value:
                if _story_id(value, "sound") not in episode["sounds"]:
                    raise CompanionError("Audio command references missing sound")
    # ournotes-player validate-data and nnnotes story.py carry every episode cue sheet directory. A -Sound row
    # whose _cueName is not in cues.json (unreferenced/IgnoreData row, silent ACB cue, or cue absent from the ACB)
    # is valid: StorySession.preload substitutes MISSING_CUE silence for that cue name.
    if story["audio"] != {sheet: f"audio/{sheet}" for sheet in sorted(sheets.values())}:
        raise CompanionError("Story audio directories differ from cue sheets")
    paths = set()
    for sheet in sorted(sheets.values()):
        directory = story["audio"][sheet] + "/"
        logical = directory + "cues.json"
        if logical not in common:
            raise CompanionError(f"Missing audio cue document: {logical}")
        paths.add(logical)
        rows = _object(parse_json(common[logical], logical), logical)
        desc_path = "resources/audio/" + digest(f"audio\0Cri/Sound/{sheet}".encode("utf-8")) + ".json"
        if desc_path not in common:
            raise CompanionError(f"Missing audio resource descriptor for {sheet}")
        descriptor = _object(parse_json(common[desc_path], desc_path), desc_path,
                             ("kind", "address", "present", "artifacts"), exact=True)
        if (descriptor["kind"] != "audio" or descriptor["address"] != f"Cri/Sound/{sheet}"
                or descriptor["present"] is not True):
            raise CompanionError(f"Audio resource descriptor identity mismatch for {sheet}")
        artifacts = _array(descriptor["artifacts"], f"{sheet} audio artifacts")
        if not artifacts:
            raise CompanionError(f"Empty audio resource descriptor for {sheet}")
        expected = {}
        for artifact in artifacts:
            _object(artifact, f"{sheet} audio artifact", ("sha256", "bytes", "metadata"))
            names, timing = _story_audio_artifact_cues(artifact["metadata"], f"{sheet} AAC artifact")
            sha, size = artifact["sha256"], artifact["bytes"]
            if not isinstance(sha, str) or type(size) is not int or size <= 0:
                raise CompanionError(f"Invalid audio artifact digest or size for {sheet}")
            for cue in names:
                if cue in expected:
                    raise CompanionError(f"Duplicate exported audio cue {sheet}/{cue}")
                expected[cue] = (timing, sha, size)
        # cues.json names exactly the exported ACB waveform cues (like nnnotes cri.decode), never the unfulfilled
        # shard cue names; every mapped cue must be present and backed by its verified artifact blob.
        if not expected or rows.keys() != expected.keys():
            raise CompanionError(f"Missing or orphan cues in {logical}")
        for cue, row in rows.items():
            _object(row, "audio cue", ("file", "sampleRate", "channels", "samples"))
            for key in ("sampleRate", "channels", "samples"):
                _integer(row[key], f"cue {key}", 1, 2**63 - 1)
            if "loopStart" in row or "loopEnd" in row:
                start = _integer(row.get("loopStart"), "loopStart", 0, row["samples"] - 1)
                _integer(row.get("loopEnd"), "loopEnd", start + 1, row["samples"])
            _integer(row.get("encoderDelay", 0), "encoderDelay")
            name = path_name(row["file"])
            path = directory + name
            timing, sha, size = expected[cue]
            if (name != cue + ".m4a" or path not in common
                    or (row["sampleRate"], row["channels"], row["samples"]) != timing
                    or len(common[path]) != size or digest(common[path]) != sha
                    or common[path][4:8] != b"ftyp"):
                raise CompanionError(f"Missing or invalid audio cue file for {sheet}/{cue}")
            paths.add(path)
    return paths


def _story_chat(doc, commands):
    for key in ("chats", "windows", "icons", "stamps"):
        _object(doc.get(key), f"chat.{key}")
    for key in ("text", "sounds", "cueSheets"):
        seen = set()
        for row in _array(doc.get(key), f"chat.{key}"):
            identity = _story_id(_object(row, f"chat.{key}").get("_id"), key)
            if identity in seen:
                raise CompanionError(f"Duplicate chat {key} id")
            seen.add(identity)
    wanted = {key: set() for key in ("chats", "windows", "icons", "stamps")}
    for row in commands:
        cmd = row["cmd"]
        if cmd not in ("ChatWindow", "ChatTalk", "ChatStamp", "ChatRead", "ChatTyping"):
            continue
        chat_id = _story_id(row.get("TargetChatID", 0), "chat")
        if chat_id == "0" and cmd in ("ChatWindow", "ChatRead", "ChatTyping"):
            continue
        chat = _object(doc["chats"].get(chat_id), "chat master")
        if chat_id == "0" or _story_id(chat.get("_id"), "chat master") != chat_id:
            raise CompanionError("Invalid chat master identity")
        wanted["chats"].add(chat_id)
        if cmd == "ChatWindow" and chat.get("_chatWindowAssetName"):
            wanted["windows"].add(path_name(chat["_chatWindowAssetName"]))
        if cmd in ("ChatTalk", "ChatStamp") and chat.get("_chatIconAssetName"):
            wanted["icons"].add(path_name(chat["_chatIconAssetName"]))
        if cmd == "ChatStamp" and row.get("TargetAssetName", "").strip():
            wanted["stamps"].add(path_name(row["TargetAssetName"]))
    for key, expected in wanted.items():
        if doc[key].keys() != expected:
            raise CompanionError(f"Missing or orphan chat {key}")
    for key in ("icons", "stamps"):
        for sprite in doc[key].values():
            texture = _object(_object(sprite, "chat sprite").get("texture"), "chat sprite texture")
            if not _STORY_PNG.fullmatch(path_name(texture.get("texture"))):
                raise CompanionError("Invalid chat sprite texture")
    statuses, texts = set(), {}
    for name, window in doc["windows"].items():
        texts[name] = _prefab_texts(_object(window, "chat window"), name, "windows", statuses)
    return texts, statuses


def _webm(data):
    return data.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82\x84webm" in data[:64]


def _story_videos(records, episode, common):
    paths = {}
    for key, row in records.items():
        _object(row, "video", ("master", "file", "frames", "frameRate", "displayWidth", "displayHeight"))
        master = _object(row["master"], "video master", ("_assetName", "_hasAudio"))
        if (master != episode["videos"].get(key) or _story_id(master.get("_id"), "video master") != key
                or type(master["_hasAudio"]) not in (bool, int) or master["_hasAudio"] not in (0, 1)):
            raise CompanionError("Video master mismatch")
        path_name(master["_assetName"])
        for field in ("frames", "displayWidth", "displayHeight"):
            _integer(row[field], f"video {field}", 1)
        if len(_array(row["frameRate"], "frame rate")) != 2:
            raise CompanionError("Invalid frame rate")
        for value in row["frameRate"]:
            _integer(value, "video frame rate", 1)
        path = path_name(row["file"])
        if (path != f"videos/{master['_assetName']}.webm" or path not in common or not _webm(common[path])
                or paths.setdefault(path.casefold(), path) != path):
            raise CompanionError(f"Missing, duplicate or invalid WebM: {path}")
    return set(paths.values())


def _story_media(story, episode, common, commands):
    paths = _story_audio(story, episode, common, commands)
    targets = {key: set() for key in _STORY_MEDIA}
    instances, frame_texts, chat_texts, statuses = {}, {}, {}, set()
    by_command = {"Frame": "frames", "PostEffect": "postEffects", "Still": "stills", "TalkWindow": "talkWindows"}
    required = set()
    for row in commands:
        cmd = row["cmd"]
        target = row.get("TargetAssetName", "")
        if cmd == "Character" and "Character/Live2D/" + target not in story["models"]:
            raise CompanionError("Character command references missing model")
        if cmd in by_command:
            if cmd == "TalkWindow" and not target.strip():
                target = "UIDefaultTalkWindow"
            if target.strip():
                targets[by_command[cmd]].add(path_name(target))
        elif cmd == "Effect":
            required.add("effects")
            name = row.get("TargetName", "")
            if target.strip():
                targets["effects"].add(path_name(target))
                if name.strip():
                    instances.setdefault(name, target)
        elif cmd in ("ChatWindow", "ChatTalk", "ChatStamp", "ChatRead", "ChatTyping"):
            required.add("chat")
        elif cmd in ("Movie", "Clip"):
            video_id = row.get("VideoID")
            if video_id is None or (type(video_id) is int and video_id == 0) or video_id == "0":
                continue
            targets["videos"].add(str(_integer(video_id, "video id", 1, 2**63 - 1)))
    required.update(key for key, names in targets.items() if names)
    for key, logical in _STORY_MEDIA.items():
        if key not in required:
            if story[key] is not None:
                raise CompanionError(f"Unreferenced story {key} document")
            continue
        if story[key] != logical or logical not in common:
            raise CompanionError(f"Missing or misplaced story {key} document")
        paths.add(logical)
        doc = _object(parse_json(common[logical], logical), logical)
        _story_textures(doc, common, paths)
        if key == "chat":
            chat_texts, statuses = _story_chat(doc, commands)
            continue
        records = _object(doc.get(key), logical)
        if records.keys() != targets[key]:
            raise CompanionError(f"Missing or orphan {key} records")
        if key == "videos":
            paths.update(_story_videos(records, episode, common))
            continue
        if key == "effects" and doc.get("instances") != instances:
            raise CompanionError("Effect instances differ from first TargetName bindings")
        for name, record in records.items():
            _object(record, f"{key}.{name}")
            if key == "postEffects":
                if record.get("asset") != "VolumeProfile":
                    raise CompanionError("Invalid post effect profile")
                _story_name(record.get("name"), "post effect name")
                for component in _array(record.get("components"), "post effect components"):
                    _object(component, "post effect component", ("asset", "active"))
                    _story_name(component["asset"], "post effect component name")
            else:
                texts = _prefab_texts(record, name, key)
                if key == "frames" and texts:
                    frame_texts[name] = texts
    return paths, frame_texts, chat_texts, statuses


class _Closure:
    def __init__(self, read, names):
        self.read = read
        self.names = set(names)
        self.hashes = {}
        self.sizes = {}

    def take(self, name, sha=None, size=None):
        allowed_name(name)
        if name not in self.names:
            raise CompanionError(f"Missing referenced companion file: {name}")
        data = self.read(name)
        if _is_apk(data):
            raise CompanionError("Raw APK payload is excluded")
        _reject_external_urls(data, name)
        actual = digest(data)
        if sha is not None and actual != checked_hash(sha):
            raise CompanionError(f"Companion SHA-256 mismatch: {name}")
        if size is not None and len(data) != _integer(size, "file size", maximum=MAX_FILE_BYTES):
            raise CompanionError(f"Companion byte count mismatch: {name}")
        if name in self.hashes and self.hashes[name] != actual:
            raise CompanionError("Companion changed while validating")
        self.hashes[name], self.sizes[name] = actual, len(data)
        return data

    def document(self, name, sha=None, size=None):
        return _object(parse_json(self.take(name, sha, size)), name)

    def recognition(self):
        pointer = self.document("recognition/current.json")
        _object(pointer, "recognition pointer", ("format", "bundle"), exact=True)
        if pointer["format"] != "moenotes.recognition-pointer/1":
            raise CompanionError("Unknown recognition pointer format")
        ref = _object(pointer["bundle"], "recognition bundle ref", ("sha256", "bytes"), exact=True)
        sha = checked_hash(ref["sha256"])
        _integer(ref["bytes"], "bundle size", 1, MAX_JSON_BYTES)
        bundle = self.document(f"assets/{sha}.json", sha, ref["bytes"])
        _object(bundle, "recognition bundle", ("format", "inputsSha256", "previous", "entries", "counts", "files"), exact=True)
        if bundle["format"] != "moenotes.recognition-bundle/2":
            raise CompanionError("Unknown recognition bundle format")
        checked_hash(bundle["inputsSha256"])
        if bundle["previous"] is not None:
            previous = _object(bundle["previous"], "previous identity", ("sha256", "bytes"), exact=True)
            checked_hash(previous["sha256"])
            _integer(previous["bytes"], "previous bundle size", 1)
        entries = _object(bundle["entries"], "recognition entries", ("gallery", "models"), exact=True)
        records = _object(bundle["files"], "recognition files")
        counts = _object(bundle["counts"], "recognition counts", ("member", "snap"), exact=True)
        by_path = {}
        for logical, record in records.items():
            path_name(logical)
            _object(record, "recognition file", ("path", "sha256", "bytes", "contentType"), exact=True)
            path = record["path"]
            match = _ASSET.fullmatch(path) if isinstance(path, str) else None
            if not match or match[1] != checked_hash(record["sha256"]):
                raise CompanionError("Unpinned recognition file path or redirect URL")
            _integer(record["bytes"], "recognition file size", 1, MAX_FILE_BYTES)
            if not isinstance(record["contentType"], str) or record["contentType"].split(";", 1)[0] != _MIME[match[2]]:
                raise CompanionError("Unexpected recognition file content type")
            if path in by_path and by_path[path] != record:
                raise CompanionError("Conflicting recognition object identities")
            by_path[path] = record
        needed = set()

        def entry(role, expected):
            logical = entries[role]
            if logical != expected or logical not in records:
                raise CompanionError("Missing recognition entry")
            record = records[logical]
            needed.add(record["path"])
            return self.document(record["path"], record["sha256"], record["bytes"])

        def file_ref(value, extras=()):
            allowed = ("file", "sha256", "bytes", *extras)
            _object(value, "recognition FileRef", ("file", "sha256", "bytes"), exact=True if not extras else False)
            if set(value) - set(allowed):
                raise CompanionError("Unknown recognition FileRef fields")
            sha = checked_hash(value["sha256"])
            if not isinstance(value["file"], str) or not re.fullmatch(sha + r"\.[a-z0-9]+", value["file"]):
                raise CompanionError("Unsafe recognition file reference")
            path = f"assets/{value['file']}"
            record = by_path.get(path)
            if record is None or value["sha256"] != record["sha256"] or value["bytes"] != record["bytes"]:
                raise CompanionError("Recognition reference is outside its bundle")
            needed.add(path)
            self.take(path, value["sha256"], value["bytes"])
            return value

        def expected_pin(logical, value):
            value = file_ref(value)
            expected = RECOGNITION_PINS[logical]
            if (value["sha256"], value["bytes"], value["file"].rsplit(".", 1)[-1]) != expected:
                raise CompanionError("Recognition model is outside nnnotes' exact MIT allowlist")
            return value

        def finite(value, label):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise CompanionError(f"Invalid {label}")
            return value

        def count(value, label):
            if type(value) is not int or value < 1 or value > MAX_TOTAL_BYTES:
                raise CompanionError(f"Invalid {label}")
            return value

        def pair(value, predicate, label):
            if not isinstance(value, list) or len(value) != 2 or any(not predicate(item) for item in value):
                raise CompanionError(f"Invalid {label}")
            return value

        models = entry("models", "models/manifest.json")
        _object(models, "recognition models", ("format", "source", "runtime", "tiles", "locator", "encoders", "fields", "ranks"), exact=True)
        if models["format"] != "moenotes.recognition-models/1" or not isinstance(models["source"], str) or not models["source"]:
            raise CompanionError("Unknown recognition models schema")
        runtime = _object(models["runtime"], "recognition runtime", ("glue", "module", "wasm"), exact=True)
        runtime_names = {"glue": "runtime/ort.wasm.min.js", "module": "runtime/ort-wasm-simd-threaded.mjs", "wasm": "runtime/ort-wasm-simd-threaded.wasm"}
        for role, value in runtime.items():
            value = file_ref(value)
            expected = MIT_RUNTIME[role]
            if (value["sha256"], value["bytes"], value["file"].rsplit(".", 1)[-1]) != expected:
                raise CompanionError("Runtime is outside nnnotes' exact MIT allowlist")
            if expected != RECOGNITION_PINS[runtime_names[role]]:
                raise CompanionError("Recognition runtime allowlist is internally inconsistent")
        tiles = _object(models["tiles"], "recognition tiles", ("member", "snap"), exact=True)
        for kind in ("member", "snap"):
            pair(tiles[kind], lambda item: finite(item, "tile size") > 0, "tile size")
        locator = _object(models["locator"], "recognition locator", ("model", "longEdge", "multiple", "pad", "classes", "stride", "threshold", "minVisible", "overlap", "maxPeaks", "maxDetections"), exact=True)
        expected_pin("models/locator.onnx", locator["model"])
        if locator["classes"] != ["member", "snap"]:
            raise CompanionError("Recognition locator classes differ")
        for key in ("longEdge", "multiple", "stride", "maxPeaks", "maxDetections"):
            count(locator[key], f"locator {key}")
        if type(locator["pad"]) is not int or not 0 <= locator["pad"] <= 255:
            raise CompanionError("Invalid locator pad")
        for key in ("threshold", "minVisible", "overlap"):
            if not 0 <= finite(locator[key], f"locator {key}") <= 1:
                raise CompanionError("Invalid locator threshold")
        for stage in ("encoders", "fields", "ranks"):
            sections = _object(models[stage], stage, ("member", "snap"), exact=True)
            for kind, item in sections.items():
                if stage == "encoders":
                    required = ("model", "input", "inset", "similarity", "margin")
                    expected_keys = "models/%s-encoder.onnx" % kind
                elif stage == "fields":
                    required = ("model", "input", "classes", "left", "bottom", "width", "height", "edge", "confidence", "margin")
                    expected_keys = "models/%s-fields.onnx" % kind
                else:
                    required = ("model", "input", "classes", "center", "size", "icon", "edge", "confidence", "margin")
                    expected_keys = "models/%s-rank.onnx" % kind
                item = _object(item, stage, required, exact=True)
                expected_pin(expected_keys, item["model"])
                pair(item["input"], lambda value: type(value) is int and 1 <= value <= MAX_TOTAL_BYTES, f"{stage} input")
                if stage == "encoders":
                    if finite(item["inset"], "encoder inset") < 0 or not -1 <= finite(item["similarity"], "encoder similarity") <= 1 or not 0 <= finite(item["margin"], "encoder margin") <= 2:
                        raise CompanionError("Invalid encoder parameters")
                else:
                    if count(item["classes"], f"{stage} classes") < 2 or finite(item["edge"], f"{stage} edge") < 0 or not 0 <= finite(item["confidence"], f"{stage} confidence") <= 1 or not 0 <= finite(item["margin"], f"{stage} margin") <= 1:
                        raise CompanionError("Invalid reader parameters")
                    if stage == "fields":
                        for key in ("left", "bottom"):
                            finite(item[key], f"field {key}")
                        for key in ("width", "height"):
                            if finite(item[key], f"field {key}") <= 0:
                                raise CompanionError("Invalid field geometry")
                    else:
                        pair(item["center"], lambda value: finite(value, "rank center"), "rank center")
                        if finite(item["size"], "rank size") <= 0 or any(finite(value, "rank icon") <= 0 for value in pair(item["icon"], lambda value: finite(value, "rank icon") > 0, "rank icon")):
                            raise CompanionError("Invalid rank geometry")
        gallery = entry("gallery", "gallery/manifest.json")
        _object(gallery, "recognition gallery", ("format", "source", "builder", "catalog", "cards", "embeddings", "scope", "galleryId"), exact=True)
        if (gallery["format"] != "moenotes.embedding-gallery/1" or not isinstance(gallery["source"], str)
                or not isinstance(gallery["builder"], str) or gallery["builder"] != "encoder-embed/1"
                or not isinstance(gallery["catalog"], list) or not isinstance(gallery["scope"], str)):
            raise CompanionError("Unknown recognition gallery schema")
        checked_hash(gallery["galleryId"])
        def integer_json(value):
            if isinstance(value, float):
                if not math.isfinite(value):
                    raise CompanionError("Non-finite gallery metadata")
                return int(value) if value.is_integer() else value
            if isinstance(value, list):
                return [integer_json(item) for item in value]
            if isinstance(value, dict):
                return {key: integer_json(item) for key, item in value.items()}
            return value
        identity = integer_json({key: value for key, value in gallery.items() if key != "galleryId"})
        canonical = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if digest(canonical) != gallery["galleryId"]:
            raise CompanionError("Recognition gallery identity mismatch")
        for source in gallery["catalog"]:
            _object(source, "gallery catalog", ("region", "masterVersion", "tables"), exact=True)
            tables = _object(source["tables"], "gallery table hashes")
            if not isinstance(source["region"], str) or not source["region"] or not isinstance(source["masterVersion"], str) or not source["masterVersion"]:
                raise CompanionError("Invalid gallery catalog source")
            for table, record in tables.items():
                if not isinstance(table, str) or not table.startswith("Master"):
                    raise CompanionError("Invalid gallery catalog table")
                # The nnnotes gallery carries {sha256, bytes} per table; the original synthetic
                # contract used a bare SHA-256 string. Both are validated strictly.
                if isinstance(record, str):
                    checked_hash(record)
                else:
                    entry = _object(record, "gallery table record", ("sha256", "bytes"), exact=True)
                    checked_hash(entry["sha256"])
                    _integer(entry["bytes"], "gallery table bytes", 1, MAX_TOTAL_BYTES)
        cards = gallery["cards"]
        if not isinstance(cards, list):
            raise CompanionError("Gallery cards are missing")
        ids, covered = set(), set()
        embeddings = _object(gallery["embeddings"], "gallery embeddings", ("member", "snap"), exact=True)
        for i, card in enumerate(cards):
            _object(card, "gallery card", ("kind", "id", "identity", "regions", "levelLimit", "art"), exact=True)
            if card["kind"] not in counts or not isinstance(card["id"], str) or not re.fullmatch(r"[1-9][0-9]*", card["id"]) or len(card["id"]) > 19 or (len(card["id"]) == 19 and card["id"] > "9223372036854775807"):
                raise CompanionError("Invalid or duplicate gallery card")
            key = (card["kind"], card["id"])
            if key in ids or count(card["levelLimit"], "card level limit") < 1 or not isinstance(card["identity"], dict) or not isinstance(card["regions"], list) or any(not isinstance(region, str) for region in card["regions"]):
                raise CompanionError("Invalid or duplicate gallery card")
            art = _object(card["art"], "gallery artwork metadata", ("assetPath", "bytes", "sha256", "width", "height", "reference"), exact=True)
            checked_hash(art["sha256"])
            _integer(art["bytes"], "artwork byte count", 0, MAX_TOTAL_BYTES)
            if not isinstance(art["assetPath"], str) or "://" in art["assetPath"] or ".." in art["assetPath"] or not isinstance(art["reference"], list):
                raise CompanionError("Unsafe gallery artwork metadata")
            for step in art["reference"]:
                # nnnotes' Member reference has a fitted first step and a box-less bilinear second step.
                if (not isinstance(step, dict) or "size" not in step or "filter" not in step
                        or set(step) - {"box", "size", "filter"}):
                    raise CompanionError("Invalid gallery artwork reference")
                size = step["size"]
                if (not isinstance(size, list) or len(size) != 2
                        or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0
                               for v in size)):
                    raise CompanionError("Invalid gallery artwork reference")
                if "box" in step:
                    box = step["box"]
                    if (not isinstance(box, list) or len(box) != 4
                            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                                   for v in box)):
                        raise CompanionError("Invalid gallery artwork reference")
                if not isinstance(step["filter"], str) or not step["filter"]:
                    raise CompanionError("Invalid gallery artwork reference")
            ids.add(key)
        for kind, section in embeddings.items():
            _object(section, "gallery embedding", ("cards", "dimension", "buffer", "encoder"), exact=True)
            rows = section["cards"]
            dim = count(section["dimension"], "embedding dimension")
            if not isinstance(rows, list):
                raise CompanionError("Invalid embedding rows")
            buffer = file_ref(section["buffer"], extras=("shape",))
            pair(buffer["shape"], lambda value: type(value) is int and value >= 0, "embedding shape")
            if buffer["shape"] != [len(rows), dim] or buffer["bytes"] != 4 * len(rows) * dim:
                raise CompanionError("Invalid embedding shape")
            for i in rows:
                if type(i) is not int or i < 0 or i >= len(cards) or i in covered or cards[i]["kind"] != kind:
                    raise CompanionError("Invalid embedding card index")
                covered.add(i)
            encoder = expected_pin(f"models/{kind}-encoder.onnx", section["encoder"])
            if encoder != models["encoders"][kind]["model"] or count(counts[kind], "recognition count") != len(rows):
                raise CompanionError("Embedding encoder or recognition count differs")
        if covered != set(range(len(cards))) or needed != set(by_path):
            raise CompanionError("Unreferenced recognition rows or bundled files")
        return counts

    def game_ui(self, name):
        match = _UI.fullmatch(name)
        region = match[1]
        raw = self.take(name, match[2])
        doc = _object(parse_json(raw), "game UI manifest", ("schema", "region", "client", "index", "bindingSources", "spriteGeometries", "entries", "files", "layout"))
        if set(doc) - {"schema", "region", "client", "index", "bindingSources", "spriteGeometries", "entries", "files", "layout", "dynamicSprites", "spriteBitmaps"}:
            raise CompanionError("Unknown game UI manifest keys")
        if doc["schema"] != "moenotes.game-ui-library/1" or doc["region"] != region:
            raise CompanionError("Game UI region/schema differs")
        client = _object(doc["client"], "game UI client", ("versionName", "versionCode"))
        if not isinstance(client["versionName"], str) or not client["versionName"]:
            raise CompanionError("Missing game UI client version")
        _integer(client["versionCode"], "game UI client version", 1)
        records = _object(doc["files"], "game UI files")
        base = name.rsplit("/", 1)[0]
        needed = set()
        for path, record in records.items():
            path_name(path)
            allowed_name(f"{base}/{path}")
            _object(record, "game UI resource", ("sha256", "size", "mime"), exact=True)
            checked_hash(record["sha256"])
            _integer(record["size"], "game UI file size", 0, 40_000_000)
            if record["mime"] != _MIME[path.rsplit(".", 1)[-1]]:
                raise CompanionError("Game UI content type differs")

        def take(path):
            path_name(path)
            if path not in records:
                raise CompanionError("Game UI reference is outside its file map")
            needed.add(path)
            record = records[path]
            return self.take(f"{base}/{path}", record["sha256"], record["size"])

        def ref(value, extra=()):
            allowed = {"file", "sha256", "size", "mime", *extra}
            _object(value, "game UI source reference", ("file", "sha256", "size", "mime"))
            if set(value) - allowed:
                raise CompanionError("Unknown game UI source reference fields")
            path = value["file"]
            if path not in records or any(value[key] != records[path][key] for key in ("sha256", "size", "mime")):
                raise CompanionError("Game UI source identity differs")
            return path

        def pair(value, predicate, label):
            if not isinstance(value, list) or len(value) != 2 or any(not predicate(item) for item in value):
                raise CompanionError(f"Invalid {label}")
            return value

        def rect(value):
            _object(value, "game UI rectangle", ("x", "y", "width", "height"), exact=True)
            return (all(not isinstance(value[key], bool) and isinstance(value[key], (int, float)) and math.isfinite(value[key])
                        for key in ("x", "y", "width", "height")) and value["width"] > 0 and value["height"] > 0)

        entries = _object(doc["entries"], "game UI entries", ("formationSlot", "memberSquare", "supportSquare", "formationGroup"), exact=True)
        packs = set()
        for value in entries.values():
            _object(value, "game UI entry", ("id", "file"), exact=True)
            if not isinstance(value["id"], str) or not value["id"]:
                raise CompanionError("Missing game UI prefab id")
            packs.add(path_name(value["file"]))
        layout = _object(doc["layout"], "game UI layout", ("schema", "sourcePack", "rootPath", "rootRect", "leaderSlot", "slots", "sourceCamera"), exact=True)
        source_pack = ref(layout["sourcePack"])
        if layout["schema"] != "moenotes.game-ui-formation-layout/1" or type(layout["leaderSlot"]) is not int or layout["leaderSlot"] != 2 or source_pack != entries["formationGroup"]["file"]:
            raise CompanionError("Game UI layout source differs")
        root_path = path_name(layout["rootPath"])
        if not rect(layout["rootRect"]):
            raise CompanionError("Invalid game UI root rectangle")
        camera_source = _object(layout["sourceCamera"], "game UI camera reference", ("file", "sha256", "size", "mime", "cameraPath", "canvasPath", "referenceViewport"), exact=True)
        camera = ref(camera_source, ("cameraPath", "canvasPath", "referenceViewport"))
        if not isinstance(camera_source["cameraPath"], str) or not isinstance(camera_source["canvasPath"], str):
            raise CompanionError("Invalid game UI camera paths")
        pair(camera_source["referenceViewport"], lambda value: type(value) is int and value > 0, "camera viewport")
        packs.add(camera)
        slots = layout["slots"]
        slot_fields = {"slotIndex", "slotPath", "memberPath", "supportPath", "targetMemberRect", "targetSupportRect"}
        if (not isinstance(slots, list) or len(slots) != 5
                or [row.get("slotIndex") for row in slots if isinstance(row, dict)] != list(range(5))):
            raise CompanionError("Game UI layout slots differ")
        for slot in slots:
            _object(slot, "game UI layout slot", slot_fields, exact=True)
            slot_path = path_name(slot["slotPath"])
            if (not slot_path.startswith(root_path + "/") or not isinstance(slot["memberPath"], str)
                    or not slot["memberPath"].startswith(slot_path + "/") or not isinstance(slot["supportPath"], str)
                    or not slot["supportPath"].startswith(slot_path + "/") or not rect(slot["targetMemberRect"])
                    or not rect(slot["targetSupportRect"])):
                raise CompanionError("Invalid game UI layout slot paths or geometry")
        documents = {ref(doc[key]) for key in ("index", "bindingSources", "spriteGeometries")} | packs
        parsed = {}
        texture_seen = set()

        def texture_closure(texture):
            path_name(texture)
            if texture in texture_seen:
                return
            texture_seen.add(texture)
            data = take(texture)
            if texture.endswith(".json"):
                nested = _object(parse_json(data), "nested UI texture JSON")
                if "texture" in nested:
                    if not isinstance(nested["texture"], str):
                        raise CompanionError("Invalid nested game UI texture target")
                    texture_closure(nested["texture"])

        for path in sorted(documents):
            resource = _object(parse_json(take(path)), "game UI resource JSON")
            parsed[path] = resource
            if path in packs:
                _object(resource, "game UI pack", ("document", "resources"))
                if not isinstance(_object(resource["document"], "UI document", ("nodes",))["nodes"], list):
                    raise CompanionError("Game UI pack nodes are missing")
                resources = _object(resource["resources"], "UI resources")
                if set(resources) - {"textures"}:
                    raise CompanionError("Unreviewed UI resource type (native fonts are excluded)")
                textures = _object(resources.get("textures", {}), "UI textures")
                for texture in textures.values():
                    if not isinstance(texture, str):
                        raise CompanionError("Invalid game UI texture reference")
                    texture_closure(texture)
            if path == doc["bindingSources"]["file"]:
                _object(resource.get("catalogs"), "UI binding catalogs")
            if path == doc["spriteGeometries"]["file"]:
                if (resource.get("schema") != "nnnotes.observed-sprite-geometries/1" or resource.get("region") != region or resource.get("client") != client):
                    raise CompanionError("Game UI sprite geometry identity differs")
                _object(resource.get("sprites"), "UI sprite geometries")
        camera_pack = parsed[camera]
        nodes = _object(camera_pack["document"], "camera pack document", ("nodes",))["nodes"]
        for path, component_name in ((camera_source["cameraPath"], "Camera"), (camera_source["canvasPath"], "Canvas")):
            matches = [node for node in nodes if isinstance(node, dict) and node.get("path") == path]
            components = [item for node in matches for item in node.get("components", [])
                          if isinstance(item, dict) and (item.get("class") or item.get("type")) == component_name]
            if len(matches) != 1 or len(components) != 1:
                raise CompanionError("Missing or ambiguous game UI camera component")
            if component_name == "Canvas":
                scalers = [item for node in matches for item in node.get("components", [])
                           if isinstance(item, dict) and (item.get("class") or item.get("type")) == "CanvasScaler"]
                resolution = scalers[0].get("m_ReferenceResolution") if len(scalers) == 1 else None
                if resolution != {"x": camera_source["referenceViewport"][0], "y": camera_source["referenceViewport"][1]}:
                    raise CompanionError("Game UI canvas resolution differs from its pin")
        if "dynamicSprites" in doc and "spriteBitmaps" in doc:
            raise CompanionError("Mutually exclusive game UI sprite contracts")
        geometry_keys = set(parsed[doc["spriteGeometries"]["file"]]["sprites"])
        for field in ("dynamicSprites", "spriteBitmaps"):
            sprites = _object(doc.get(field, {}), field)
            for key, sprite in sprites.items():
                if (not isinstance(key, str) or "[" not in key or "]" not in key or "\\n" in key or "\\r" in key
                        or (field == "spriteBitmaps" and key not in geometry_keys)):
                    raise CompanionError("Invalid or unbound game UI sprite key")
                path = ref(sprite)
                if not records[path]["mime"].startswith("image/"):
                    raise CompanionError("Game UI sprite is not an image")
                take(path)
        if needed != set(records):
            raise CompanionError("Unreferenced game UI manifest files")
        return region

    def _site_asset(self, name, size, stored, used_assets, prefix=""):
        match = _SITE_ASSET.fullmatch(name) if isinstance(name, str) else None
        if not match or match[2] not in _SITE_ASSET_SUFFIXES:
            raise CompanionError("Story manifest references an unsupported asset path")
        path = prefix + name
        compression = match[3]
        if compression is not None and stored is None:
            raise CompanionError("Compressed story asset must declare stored size")
        raw = self.take(path, size=stored if stored is not None else size)
        try:
            if compression == "gz":
                data = gzip.decompress(raw)
            elif compression == "br":
                try:
                    import brotli
                except ImportError:
                    raise CompanionError("Brotli story asset cannot be verified without brotli support") from None
                data = brotli.decompress(raw)
            else:
                data = raw
        except CompanionError:
            raise
        except Exception:
            raise CompanionError("Content-addressed story asset is not valid compressed data") from None
        if len(data) != _integer(size, "story asset size", 0, MAX_FILE_BYTES) or digest(data) != match[1]:
            raise CompanionError("Content-addressed story asset hash or byte count mismatch")
        if match[2] in {"css", "glsl", "html", "js", "json", "mjs", "physics3", "pose3", "prefab", "svg", "txt"}:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise CompanionError("Text story asset is not valid UTF-8") from None
        _reject_external_urls(data, name)
        used_assets.add(path)
        return data

    def _site_file_entry(self, entry, used_assets, label, prefix=""):
        _object(entry, label, ("size",))
        size = _integer(entry["size"], "manifest logical file size", 0, MAX_FILE_BYTES)
        if "asset" in entry and "parts" not in entry:
            if set(entry) - {"asset", "size", "stored"}:
                raise CompanionError("Unknown content-addressed file entry fields")
            stored = entry.get("stored")
            if stored is not None:
                _integer(stored, "stored asset size", 0, MAX_FILE_BYTES)
            return self._site_asset(entry["asset"], size, stored, used_assets, prefix)
        if "parts" not in entry or "asset" in entry or set(entry) - {"parts", "size"}:
            raise CompanionError("Manifest file entry must use exactly one asset form")
        parts = entry["parts"]
        if not isinstance(parts, list) or not parts:
            raise CompanionError("Split-asset manifest entry has no parts")
        keys, decoded = set(), []
        for part in parts:
            if not isinstance(part, list) or len(part) not in (3, 4):
                raise CompanionError("Invalid split-asset manifest part")
            key, path, part_size = part[:3]
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_$.-]+", key) or key in keys:
                raise CompanionError("Invalid or duplicate split-asset key")
            keys.add(key)
            stored = _integer(part[3], "stored part size", 0, MAX_FILE_BYTES) if len(part) == 4 else None
            decoded.append((key, self._site_asset(path, part_size, stored, used_assets, prefix)))
        try:
            rebuilt = b"{" + b",".join(json.dumps(key).encode("ascii") + b":" + data for key, data in decoded) + b"}"
        except (UnicodeError, ValueError):
            raise CompanionError("Invalid split-asset key") from None
        if len(rebuilt) != size:
            raise CompanionError("Split-asset byte count differs from its manifest")
        return rebuilt

    def _site_manifest_files(self, manifest, used_assets, label, prefix=""):
        records = _object(manifest.get("files"), f"{label} file map")
        output = {}
        for logical, record in records.items():
            path_name(logical)
            output[logical] = self._site_file_entry(record, used_assets, f"{label} file entry", prefix)
            if label != "model":
                extension = logical.rsplit(".", 1)[-1]
                assets = [record["asset"]] if "asset" in record else [part[1] for part in record["parts"]]
                if (("parts" in record and extension != "json") or any(_SITE_ASSET.fullmatch(asset)[2] != extension for asset in assets)):
                    raise CompanionError(f"Logical story file extension differs from asset: {logical}")
        return output

    def _story_resources(self, episode, common, manifest, runtime_models, used_assets, prefix):
        adv_id = episode["advId"]
        sources = {name for name in common if name.startswith("sources/")}
        alias = f"story/{adv_id}.json"
        source_docs = {}
        source_regions = set()
        # The alias and sources are raw episodes. The playable episode merges translations
        # and normalizes text IDs, so byte equality is only meaningful between raw documents.
        if alias not in common:
            raise CompanionError("Missing primary raw story episode alias")
        original = _story_episode(common[alias], alias, adv_id)
        for name in sources:
            match = re.fullmatch(r"sources/([a-z0-9_]+)-([A-Za-z-]+)\.json", name)
            if (not match or match[1] not in manifest["regions"] or match[2] not in _STORY_LOCALES
                    or match[2] in source_docs):
                raise CompanionError(f"Invalid story source identity: {name}")
            source_regions.add(match[1])
            source_docs[match[2]] = _story_episode(common[name], name, adv_id)
        primary = source_docs.get(manifest["language"], original)
        if (not sources or source_regions != set(manifest["regions"]) or manifest["language"] not in source_docs
                or primary != original
                or (primary and any(primary[key] != episode[key] for key in ("asset", "commandCount", "resources", "sounds", "cuesheets", "videos")))):
            raise CompanionError("Missing or inconsistent primary story source")
        expected = {}
        for document in (episode, *source_docs.values()):
            seen = set()
            for row in _array(document["resources"], "story resources"):
                _object(row, "story resource", ("kind", "address", "present"), exact=True)
                kind, address = _story_name(row["kind"], "resource kind"), path_name(row["address"])
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", kind) or row["present"] is not True or (kind, address) in seen:
                    raise CompanionError("Missing, invalid or duplicate story resource")
                seen.add((kind, address))
                if kind == "live2d":
                    if address not in runtime_models:
                        raise CompanionError("Missing story resource model")
                    continue
                sha = digest((kind + "\0" + address).encode("utf-8"))
                expected[f"resources/{kind.lower()}/{sha}.json"] = row
        if {path for path in common if path.startswith("resources/")} != expected.keys():
            raise CompanionError("Missing or orphan story resource descriptors")
        for logical, resource in expected.items():
            doc = _object(parse_json(common[logical], logical), logical, (*resource, "artifacts"), exact=True)
            if any(doc[key] != value for key, value in resource.items()) or doc["present"] is not True:
                raise CompanionError(f"Invalid resource descriptor identity: {logical}")
            artifacts = _array(doc["artifacts"], "resource artifacts")
            if not artifacts:
                raise CompanionError(f"Empty story resource descriptor: {logical}")
            names = set()
            for artifact in artifacts:
                _object(artifact, "resource artifact", ("name", "label", "mime", "bytes", "sha256", "asset", "metadata"), exact=True)
                name = path_name(artifact["name"])
                _story_name(artifact["label"], "resource artifact label")
                ext = name.rsplit(".", 1)[-1].lower()
                mime = {"json": "application/json", "png": "image/png", "webm": "video/webm",
                        "m4a": "audio/mp4", "glsl": "text/plain; charset=utf-8"}
                asset = path_name(artifact["asset"])
                kind = resource["kind"]
                if kind in ("audio", "video"):
                    valid = "/" not in name and name.endswith(".m4a" if kind == "audio" else ".webm")
                else:
                    valid = (name in ("asset.json", "prefab.json") or (name == asset and ext == "png")
                             or name.startswith("shaders/") and (ext == "glsl" or ext == "json" and name.count("/") == 1))
                if (not valid or name in names or ext not in mime or artifact["mime"] != mime[ext]
                        or asset != f"assets/{artifact['sha256']}.{ext}"):
                    raise CompanionError(f"Invalid story resource artifact: {name}")
                names.add(name)
                size = _integer(artifact["bytes"], "resource artifact size", 1, MAX_FILE_BYTES)
                data = self._site_asset(asset, size, size, used_assets, prefix)
                if ext == "json":
                    parse_json(data, name)
                elif ext == "png":
                    _story_png(data, asset)
                elif ext == "webm" and not _webm(data):
                    raise CompanionError(f"Invalid WebM resource artifact: {name}")
                elif ext == "m4a" and data[4:8] != b"ftyp":
                    raise CompanionError(f"Invalid MP4 resource artifact: {name}")
        return sources | expected.keys() | ({alias} if alias in common else set()), source_docs

    def _story_runtime_contract(self, common, languages, manifest, model_keys, used_assets, prefix):
        story = _object(parse_json(common["story.json"], "story.json"), "story.json")
        _object(story, "story.json", ("advId", "episode", "scene", "ui", "models", "audio", "frames",
                                      "effects", "postEffects", "stills", "talkWindows", "chat", "videos"))
        adv_id = story.get("advId")
        if _integer(adv_id, "story id", 1) != manifest["advId"]:
            raise CompanionError("story.json has an invalid advId")
        if (story["episode"], story["scene"], story["ui"]) != ("episode.json", "scene.json", "ui/ui.json"):
            raise CompanionError("Invalid story runtime document paths")
        if story["models"] != {model_keys[key]: key for key in manifest["models"]}:
            raise CompanionError("Story model addresses differ from listed models")
        episode = _story_episode(common["episode.json"], "episode.json", adv_id)
        commands = [row for row in episode["commands"] if not row.get("IgnoreData")]
        paths, sources = self._story_resources(episode, common, manifest, story["models"], used_assets, prefix)
        media_paths, expected_frames, expected_chat, expected_status = _story_media(story, episode, common, commands)
        paths.update(media_paths)
        paths.update(_STORY_COMMON_FILES)
        runtime_paths = paths
        if manifest["audio"] is not bool(story["audio"]) or manifest["audioFormat"] != ("aac" if story["audio"] else None):
            raise CompanionError("Story audio metadata differs from the exported audio")
        facts = manifest["story"]
        title = {} if episode["title"] is None else _object(episode["title"], "episode title")
        expected_titles = {code: title[field] for code, (_, field) in _STORY_LOCALES.items() if title.get(field)}
        if (facts["titles"] != expected_titles or facts["asset"] != episode["asset"] or _integer(facts["commandCount"], "fact command count") != len(episode["commands"])
                or _integer(facts["playbackMode"], "fact playback mode", 0, 1) != episode["master"]["_playbackMode"]
                or facts.get("sheetName", "") != episode["master"].get("_sheetName", "")):
            raise CompanionError("Story listing facts differ from episode")

        def shader_closure(document, label, directory=""):
            shader_fields = _object(document.get("shaders"), f"{label}.shaders")
            index_path = shader_fields.get("index")
            if index_path != "shaders/shaders.json":
                raise CompanionError(f"{label} shader index path is missing or invalid")
            path_name(index_path)
            logical_index = directory + index_path
            if logical_index not in common:
                raise CompanionError(f"{label} shader index is missing from the StoryStore")
            shader_rows = parse_json(common[logical_index], f"{label} shader index")
            if not isinstance(shader_rows, list) or not shader_rows:
                raise CompanionError(f"{label} shader index is empty or invalid")
            expected = {logical_index}
            names = set()
            relative_base = index_path.rsplit("/", 1)[0] if "/" in index_path else ""
            base = directory + (relative_base + "/" if relative_base else "")
            for row in shader_rows:
                _object(row, f"{label} shader row", ("name", "source", "parsed", "variants"), exact=True)
                if not isinstance(row["name"], str) or not row["name"] or row["name"] in names:
                    raise CompanionError(f"{label} shader index has a duplicate or invalid name")
                names.add(row["name"])
                parsed = path_name(row["parsed"])
                parsed_logical = base + parsed
                if parsed_logical not in common:
                    raise CompanionError(f"{label} shader parsed document is missing: {parsed_logical}")
                if not parsed.endswith(".json") or parsed_logical in expected:
                    raise CompanionError(f"Invalid or duplicate parsed shader path: {parsed_logical}")
                summary = _object(parse_json(common[parsed_logical], f"{label} parsed shader {row['name']}"), "parsed shader")
                if summary.get("name") != row["name"]:
                    raise CompanionError(f"{label} parsed shader identity mismatch")
                expected.add(parsed_logical)
                variants = row["variants"]
                if not isinstance(variants, list) or not variants:
                    raise CompanionError(f"{label} shader {row['name']} has no executable variants")
                variant_paths = set()
                for variant in variants:
                    _object(variant, f"{label} shader variant", ("file", "platform", "subShader", "pass", "stage", "type", "keywords"), exact=True)
                    rel = path_name(variant["file"])
                    if rel in variant_paths or variant["platform"] != "gles3" or variant["type"] != "GLES3":
                        raise CompanionError(f"{label} shader variant identity is invalid")
                    variant_paths.add(rel)
                    logical = base + rel
                    if logical not in common or logical in expected:
                        raise CompanionError(f"{label} shader program is missing or duplicated: {logical}")
                    if (not rel.endswith(".glsl") or not common[logical].strip()
                            or not all(isinstance(k, str) and k for k in _array(variant["keywords"], "shader keywords"))):
                        raise CompanionError(f"{label} invalid shader program: {logical}")
                    _integer(variant["subShader"], "shader subShader")
                    _integer(variant["pass"], "shader pass")
                    expected.add(logical)
            if "names" in shader_fields and shader_fields["names"] != sorted(names):
                raise CompanionError(f"{label} shader names differ from the index")
            actual = {logical for logical in common if logical.startswith(base)}
            if actual != expected:
                raise CompanionError(f"{label} shader file closure contains missing or orphan files")
            runtime_paths.update(expected)
            return {row["name"]: [set(v["keywords"]) for v in row["variants"] if v["pass"] == v["subShader"] == 0]
                    for row in shader_rows}

        def material_shaders(document, label):
            keywords = _object(document.get("materialKeywords"), f"{label} materialKeywords")
            for name, material in _object(document.get("materials"), f"{label} materials").items():
                shader = _object(_object(material, "material").get("shader"), "material shader")
                variants = ui_shaders.get(_story_name(shader.get("shader"), "material shader name"), [])
                keys = _array(keywords.get(name), "material keywords")
                if (not all(isinstance(k, str) for k in keys) or not variants
                        or set(keys).intersection(set().union(*variants)) not in variants):
                    raise CompanionError(f"{label} material {name} has no matching shader variant")

        scene = _object(parse_json(common["scene.json"], "scene.json"), "scene.json")
        shader_closure(scene, "scene.json")
        _story_textures(scene, common, runtime_paths)
        settings = _object(scene.get("settings"), "scene.settings")
        _object(settings, "scene.settings", ("playerSettings", "masterIdSettings"))
        player = _object(settings["playerSettings"], "scene playerSettings")
        names = {row["cmd"] for row in commands}
        for key in ("_initializeEpisodes", "_finalizeEpisodes"):
            for row in _array(player.get(key, []), key):
                names.add(_command_name(_object(row, key).get("Command")))
        requires = _object(manifest["requires"], "story requirements", ("commands", "cubismCore", "motionSync"))
        sync = any(row["cmd"] == "Talk" and row.get("TargetName") and row.get("VoiceIDs") and not row.get("IgnoreLipSync")
                   for row in commands)
        if (requires["commands"] != sorted(names) or facts["commands"] != sorted(names)
                or requires["motionSync"] is not sync or requires["cubismCore"] is not True):
            raise CompanionError("Manifest requirements differ from active story commands")
        camera = _object(scene.get("cameraManager"), "scene.cameraManager")
        nodes = camera.get("nodes")
        if not isinstance(nodes, list):
            raise CompanionError("scene.cameraManager.nodes must be an array")
        main = next((node for node in nodes if isinstance(node, dict) and node.get("path") == "CameraManager/MainCamera"), None)
        if main is None or not isinstance(main.get("components"), list) or not any(
                isinstance(component, dict) and component.get("type") == "Camera" for component in main["components"]):
            raise CompanionError("scene.cameraManager.nodes lacks a CameraManager/MainCamera Camera")
        shaders = _object(scene.get("shaders"), "scene.shaders")
        renderers = shaders.get("cameraRenderers")
        if not isinstance(renderers, list) or not renderers or not all(isinstance(renderer, str) and renderer for renderer in renderers):
            raise CompanionError("scene.shaders.cameraRenderers is empty or invalid")
        post = _object(scene.get("postTextures"), "scene.postTextures")
        if renderers[0] not in post:
            raise CompanionError("scene.postTextures lacks its first camera renderer")

        default_files = common | languages[manifest["language"]]
        ui = _object(parse_json(default_files["ui/ui.json"], "ui/ui.json"), "ui/ui.json")
        ui_shaders = shader_closure(ui, "ui/ui.json", "ui/")
        material_shaders(ui, "ui.json")
        nodes_by_path = _story_nodes(ui.get("nodes"), "ui.json")
        paths = set()
        for path in nodes_by_path:
            parent = path.rpartition("/")[0]
            if parent in nodes_by_path and parent not in paths:
                raise CompanionError(f"UI parent must precede child: {path}")
            paths.add(path)
        if "UIAdvWidget" in paths or "UIAdvWidget/FrontCanvas" not in paths or "UIAdvWidget/AdvLetterBoxCanvas" not in paths:
            raise CompanionError("ui.json lacks the required ADV canvases or includes the invalid widget root")
        front = _object(nodes_by_path["UIAdvWidget/FrontCanvas"], "FrontCanvas node")
        canvas = _object(front.get("canvas"), "FrontCanvas canvas")
        scaler = _object(front.get("canvasScaler"), "FrontCanvas CanvasScaler")
        if (canvas.get("m_RenderMode") != 1 or canvas.get("m_PixelPerfect") is not False or
                scaler.get("m_Enabled") is not True or scaler.get("m_UiScaleMode") != 1 or scaler.get("m_ScreenMatchMode") != 1):
            raise CompanionError("FrontCanvas does not match the supported Canvas/CanvasScaler mode")
        letterbox = _object(nodes_by_path["UIAdvWidget/AdvLetterBoxCanvas"], "AdvLetterBoxCanvas node")
        letterbox_canvas = _object(letterbox.get("canvas"), "AdvLetterBoxCanvas canvas")
        if letterbox_canvas.get("m_RenderMode") != 0 or letterbox_canvas.get("m_PixelPerfect") is not False:
            raise CompanionError("AdvLetterBoxCanvas does not match the supported Overlay Canvas mode")
        talk_root = "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow"
        talk_text = talk_root + "/TalkArea/Content/TalkText"
        if talk_root not in nodes_by_path or talk_text not in nodes_by_path:
            raise CompanionError("ui.json lacks the required default talk window structure")
        if not isinstance(nodes_by_path[talk_root].get("talkWindow"), dict):
            raise CompanionError("Default talk window has no serialized UIAdvTalkWindow record")
        text_paths = {path for path, node in nodes_by_path.items() if "textStyle" in node or "textMeshPro" in node}
        if talk_text not in text_paths:
            raise CompanionError("Missing default TalkText projection")
        if any(not isinstance(nodes_by_path[path].get("textStyle"), dict) or
               not isinstance(nodes_by_path[path]["textStyle"].get("fontRole"), str) or
               not nodes_by_path[path]["textStyle"]["fontRole"] for path in text_paths):
            raise CompanionError("ui.json TMP node lacks its textStyle/fontRole projection")
        ui_materials = _object(ui.get("materials"), "ui.json materials")
        ui_sprites = _object(ui.get("sprites"), "ui.json sprites")
        ui_textures = _object(ui.get("textures"), "ui.json textures")
        for path, node in nodes_by_path.items():
            image = node.get("image")
            if isinstance(image, dict):
                material = image.get("material") or "Default UI Material"
                if material not in ui_materials:
                    raise CompanionError(f"ui node {path} references absent Image material {material}")
                sprite = image.get("sprite")
                if sprite is not None and sprite not in ui_sprites:
                    raise CompanionError(f"ui node {path} references absent Sprite {sprite}")
            raw = node.get("rawImage")
            if isinstance(raw, dict):
                material = raw.get("material") or "Default UI Material"
                if material not in ui_materials:
                    raise CompanionError(f"ui node {path} references absent RawImage material {material}")
                texture = raw.get("texture")
                if texture is not None and texture not in ui_textures:
                    raise CompanionError(f"ui node {path} references absent RawImage texture {texture}")

        common_chat_texts = _object(ui.get("chatTexts", {}), "ui.json chatTexts")
        common_chat_status = _object(ui.get("chatStatusTexts", {}), "ui.json chatStatusTexts")
        if (common_chat_texts.keys() != expected_chat.keys() or common_chat_status.keys() != expected_status):
            raise CompanionError("UI chat windows or status keys differ from chat.json components")
        if story["chat"] or ui.get("chatWidget") is not None:
            chat_widget = _object(ui.get("chatWidget"), "ui.json chatWidget")
            chat_widget_nodes = chat_widget.get("nodes")
            if not isinstance(chat_widget_nodes, list):
                raise CompanionError("ui.json chatWidget has no node array")
            chat_by_path = _story_nodes(chat_widget_nodes, "chatWidget")
            chat_paths = ("UIAdvChatWidget/ChatCanvas", "UIAdvChatWidget/ChatCanvas/AdvChatView",
                          "UIAdvChatWidget/ChatCanvas/AdvChatView/Target")
            if set(chat_by_path) != set(chat_paths):
                raise CompanionError("ui.json chatWidget node closure is incomplete or has extras")
            chat_canvas = _object(chat_by_path[chat_paths[0]].get("canvas"), "ChatCanvas canvas")
            chat_scaler = _object(chat_by_path[chat_paths[0]].get("canvasScaler"), "ChatCanvas CanvasScaler")
            if (chat_canvas.get("m_Enabled") is not True or chat_canvas.get("m_RenderMode") != 1 or
                    chat_canvas.get("m_PixelPerfect") is not False or chat_canvas.get("m_OverrideSorting") is not False or
                    type(chat_canvas.get("m_SortingOrder")) is not int or
                    type(chat_canvas.get("m_PlaneDistance")) not in (int, float) or
                    chat_scaler.get("m_Enabled") is not True or chat_scaler.get("m_UiScaleMode") != 1 or
                    chat_scaler.get("m_ScreenMatchMode") != 1):
                raise CompanionError("ChatCanvas is not the supported serialized Canvas/CanvasScaler")
            view = _object(chat_by_path[chat_paths[1]].get("chatView"), "chatWidget AdvChatView")
            if view.get("_windowParentRect") != chat_paths[2]:
                raise CompanionError("chatWidget AdvChatView does not reference its real Target node")
            target_rect = _object(chat_by_path[chat_paths[2]].get("rect"), "chatWidget Target RectTransform")
            for field in ("m_AnchorMin", "m_AnchorMax", "m_AnchoredPosition", "m_SizeDelta", "m_Pivot"):
                vector = _object(target_rect.get(field), f"Target {field}", ("x", "y"))
                if any(type(vector[axis]) not in (int, float) or not math.isfinite(vector[axis]) for axis in ("x", "y")):
                    raise CompanionError(f"Invalid chat Target {field}")
            if target_rect["m_AnchorMin"] != target_rect["m_AnchorMax"] or target_rect["m_SizeDelta"] != {"x": 0, "y": 0}:
                raise CompanionError("chatWidget Target is not the serialized point RectTransform")

        dialogs = {}
        if ui.get("dialogs") is not None:
            for key, dialog in _object(ui["dialogs"], "UI dialogs").items():
                nodes = _story_nodes(_object(dialog, "dialog").get("nodes"), key)
                texts = {path for path, node in nodes.items() if "textStyle" in node}
                if texts:
                    dialogs[key] = texts
        shared_files = set(runtime_paths)
        for locale, own in languages.items():
            files = common | own
            used = shared_files | {"ui/ui.json", *_STORY_LANGUAGE_FILES}
            source = sources.get(locale, sources.get(manifest["language"], episode))
            field = _STORY_LOCALES[locale][1]
            source_title = {} if source["title"] is None else _object(source["title"], "source title")
            localized_title = source_title.get(field)
            if localized_title is None:
                localized_title = source_title.get("_" + field)
            if (source["asset"] != episode["asset"] or (episode["title"] is not None and title.get(field) != localized_title)
                    or any(not isinstance(row.get(field), str) or row[field] != source["text"].get(key, {}).get(field)
                           for key, row in episode["text"].items())):
                raise CompanionError(f"{locale} merged episode differs from source")
            if "text.json" in own:
                text = _object(parse_json(own["text.json"], "text.json"), "text.json", ("advId", "language", "sourceLocale", "text", "title"))
                if (text["language"] != locale or _integer(text["advId"], "text advId", 1) != adv_id
                        or text["sourceLocale"] != (locale if locale in sources else manifest["language"])
                        or text["title"] != localized_title or text["text"] != {key: row.get(field) for key, row in source["text"].items()}
                        or not all(isinstance(line, str) for line in text["text"].values())):
                    raise CompanionError(f"{locale} localized story text mismatch")
                used.add("text.json")
            locale_ui = _object(parse_json(files["ui/ui.json"], f"{locale} ui/ui.json"), f"{locale} ui/ui.json")
            if locale_ui.get("format") != "ournotes.story-ui/1":
                raise CompanionError(f"{locale} ui/ui.json identity is invalid")
            locale_status = _object(locale_ui.get("chatStatusTexts", {}), f"{locale} chatStatusTexts")
            if any(not isinstance(key, str) or not key or not isinstance(text, str) for key, text in locale_status.items()):
                raise CompanionError(f"{locale} chatStatusTexts contains an invalid locale text")
            common_shape = dict(ui)
            locale_shape = dict(locale_ui)
            common_status = common_shape.pop("chatStatusTexts", {})
            locale_shape.pop("chatStatusTexts", None)
            if encode(locale_shape) != encode(common_shape) or set(locale_status) != set(common_status):
                raise CompanionError(f"{locale} ui/ui.json differs outside its localized chat status text map")
            _story_textures(locale_ui, files, used, ui=True)
            fonts = _object(parse_json(files["ui/fonts.json"], f"{locale} ui/fonts.json"), f"{locale} ui/fonts.json")
            _object(fonts, f"{locale} ui/fonts.json", ("format", "language", "source", "fonts", "textures",
                                                          "materials", "materialKeywords", "texts", "coverage"))
            if (fonts.get("language") != locale or fonts.get("format") != "ournotes.story-fonts/1"
                    or fonts["source"] != manifest["fonts"] or fonts["source"] != "open"):
                raise CompanionError(f"{locale} ui/fonts.json identity is invalid")
            material_shaders(fonts, f"{locale} fonts")
            _story_textures(fonts, files, used, ui=True)
            font_assets = _object(fonts.get("fonts"), f"{locale} ui/fonts.json fonts")
            if not font_assets:
                raise CompanionError(f"{locale} ui/fonts.json has no real TMP font records")
            for font_name, font_value in font_assets.items():
                font = _object(font_value, f"{locale} font {font_name}")
                required_font = {"faceInfo", "atlasWidth", "atlasHeight", "atlasPadding", "atlasRenderMode", "atlasPopulationMode",
                                 "atlases", "normalStyle", "normalSpacingOffset", "boldStyle", "boldSpacing", "italicStyle",
                                 "tabSize", "material", "fallbacks", "glyphPairAdjustmentRecords", "characters", "glyphs",
                                 "runtimeCharacters", "runtimeGlyphs", "subset", "browser"}
                if required_font - set(font):
                    raise CompanionError(f"{locale} font {font_name} lacks serialized TMP face/atlas records")
                face = _object(font["faceInfo"], f"{locale} font {font_name} faceInfo")
                if type(face.get("m_PointSize")) not in (int, float) or face["m_PointSize"] <= 0 or type(face.get("m_Scale")) not in (int, float) or face["m_Scale"] <= 0:
                    raise CompanionError(f"{locale} font {font_name} has invalid face metrics")
                browser = _object(font["browser"], f"{locale} font {font_name} browser face")
                if set(browser) - {"family", "weight", "style", "pageWidth", "pageHeight", "underlayOffset", "gameFont"}:
                    raise CompanionError(f"{locale} font {font_name} has unsupported browser font fields")
                if not isinstance(browser.get("family"), str) or not browser["family"]:
                    raise CompanionError(f"{locale} font {font_name} has no browser font family")
                if not isinstance(font.get("atlases"), list) or not isinstance(font.get("characters"), dict) or not isinstance(font.get("glyphs"), dict):
                    raise CompanionError(f"{locale} font {font_name} has invalid browser-generated glyph tables")
                if type(font.get("glyphPairAdjustmentRecords")) is not int or font["glyphPairAdjustmentRecords"] < 0:
                    raise CompanionError(f"{locale} font {font_name} has invalid glyph-pair metadata")
            font_materials = _object(fonts.get("materials"), f"{locale} ui/fonts.json materials")
            if not font_materials:
                raise CompanionError(f"{locale} ui/fonts.json has no real TMP material records")
            for name, value in font_materials.items():
                material = _object(value, f"{locale} font material {name}", ("material", "shader", "keywords", "textures", "floats", "colors"))
                shader = _object(material.get("shader"), f"{locale} font material {name} shader")
                if material.get("material") != name or not isinstance(shader.get("shader"), str) or not shader["shader"]:
                    raise CompanionError(f"{locale} font material {name} has no real shader/material identity")
            font_textures = _object(fonts.get("textures"), f"{locale} ui/fonts.json textures")
            for name, value in font_textures.items():
                texture = _object(value, f"{locale} font texture {name}", ("texture", "name", "width", "height", "mipCount", "settings"))
                if not _STORY_PNG.fullmatch(path_name(texture["texture"])):
                    raise CompanionError(f"{locale} invalid font texture page")
            for font in font_assets.values():
                if (_story_name(font["material"], "font material") not in font_materials
                        or any(_story_name(fallback, "font fallback") not in font_assets for fallback in _array(font["fallbacks"], "fallbacks"))):
                    raise CompanionError(f"{locale} font has an absent material or fallback")
            bindings = _object(fonts.get("texts"), f"{locale} ui/fonts.json texts")
            if set(bindings) != text_paths:
                raise CompanionError(f"{locale} font bindings do not match projected Story UI TMP nodes")
            def validate_text_bindings(mapping, label):
                for path, value in mapping.items():
                    binding = _object(value, f"{label} {path}",
                                      ("class", "enabled", "fontAsset", "material", "localized", "m_fontSize", "m_text"))
                    if (_story_name(binding["class"], "binding class").split(".")[-1] not in _TMP_CLASSES
                            or type(binding["enabled"]) is not bool or not isinstance(binding["m_text"], str)
                            or type(binding["m_fontSize"]) not in (int, float) or not 0 < binding["m_fontSize"] < math.inf
                            or _story_name(binding["fontAsset"], "binding font") not in font_assets
                            or _story_name(binding["material"], "binding material") not in font_materials):
                        raise CompanionError(f"{label} {path} references an absent font/material")
                    localized = _object(binding.get("localized"), f"{label} localized {path}",
                                        ("fontAsset", "material", "lineSpacing", "textId", "text"))
                    if (not isinstance(localized["text"], str) or type(localized["lineSpacing"]) not in (int, float)
                            or _story_name(localized["fontAsset"], "localized font") not in font_assets
                            or _story_name(localized["material"], "localized material") not in font_materials):
                        raise CompanionError(f"{label} localized {path} references an absent font/material")

            validate_text_bindings(bindings, f"{locale} font binding")
            ui_chat = _object(locale_ui.get("chatTexts", {}), f"{locale} ui/ui.json chatTexts")
            for name, window in ui_chat.items():
                if _object(window, "chat text projections").keys() != expected_chat[name]:
                    raise CompanionError(f"{locale} UI chat text paths differ from actual TMP nodes")
                for node in window.values():
                    style = _object(_object(node, "chat text").get("textStyle"), "chat text style")
                    _story_name(style.get("fontRole"), "chat fontRole")
            for group, expected in (("chatTexts", expected_chat), ("frameTexts", expected_frames), ("dialogTexts", dialogs)):
                bound = _object(fonts.get(group, {}), f"{locale} {group}")
                if bound.keys() != expected.keys():
                    raise CompanionError(f"{locale} {group} font groups differ from TMP groups")
                for name, wanted in expected.items():
                    texts = _object(bound[name], f"{locale} {group}.{name}")
                    if texts.keys() != wanted:
                        raise CompanionError(f"{locale} {group}.{name} bindings differ from TMP nodes")
                    validate_text_bindings(texts, f"{locale} {group}.{name}")
            language = _object(parse_json(files["ui/languages.json"], f"{locale} ui/languages.json"),
                               f"{locale} ui/languages.json")
            _object(language, f"{locale} ui/languages.json", ("format", "language", "mode", "field", "lineSpacing", "fonts", "roles"))
            if language.get("language") != locale or language.get("format") != "ournotes.story-language/1":
                raise CompanionError(f"{locale} ui/languages.json identity is invalid")
            if (type(language["mode"]) is not int or (language["mode"], language["field"]) != _STORY_LOCALES[locale]
                    or language["fonts"] != fonts["source"] or type(language["lineSpacing"]) not in (float, int)):
                raise CompanionError(f"{locale} ui/languages.json mode, field or fonts source is invalid")
            for role in _object(language["roles"], "language roles").values():
                if _story_name(_object(role, "font role").get("fontAsset"), "role font") not in font_assets:
                    raise CompanionError(f"{locale} language role references missing font")
            if own.keys() - used:
                raise CompanionError(f"{locale} orphan story language files: {sorted(own.keys() - used)[:3]}")
            runtime_paths.update(used & common.keys())
        if common.keys() - runtime_paths:
            raise CompanionError(f"Orphan common story files: {sorted(common.keys() - runtime_paths)[:3]}")

    def story_site(self, names, prefix=""):
        if prefix not in {"", "jp/"}:
            raise CompanionError("Unsupported story-site root")
        required = {prefix + name for name in ("stories.json", "models.json", "charts.json")}
        if not required <= self.names:
            raise CompanionError("Story site is missing a required local index")
        stories_index = self.document(prefix + "stories.json")
        _object(stories_index, "stories index", ("format", "stories"), exact=True)
        if stories_index["format"] != "ournotes.stories/1" or not isinstance(stories_index["stories"], list):
            raise CompanionError("Unknown stories.json format")
        models_index = self.document(prefix + "models.json")
        _object(models_index, "models index", ("format", "models"), exact=True)
        if models_index["format"] != 2 or not isinstance(models_index["models"], list):
            raise CompanionError("Unknown models.json format")
        charts_index = self.document(prefix + "charts.json")
        _object(charts_index, "story-site charts index", ("format", "charts"), exact=True)
        if charts_index.get("format") != 2 or charts_index.get("charts") != []:
            raise CompanionError("Story-only site has unexpected chart data")

        model_paths, model_ids, used_assets = set(), {}, set()
        model_keys, model_sizes = {}, {}
        site_names = {name for name in self.names
                      if (name.startswith(prefix) if prefix else not name.startswith("jp/"))}
        for row in models_index["models"]:
            base_fields = {"id", "manifest", "key", "files", "bytes"}
            _object(row, "model index entry", base_fields)
            model_id = row["id"]
            if not isinstance(model_id, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", model_id):
                raise CompanionError("Invalid model id")
            rel = f"models/{model_id}.json"
            if row["manifest"] != rel or rel in model_paths:
                raise CompanionError("Model index path is not exact or is duplicated")
            if not isinstance(row["key"], str) or not re.fullmatch(
                    rf"Character/Live2D/[^/]+/{re.escape(model_id)}/model/{re.escape(model_id)}", row["key"]):
                raise CompanionError("Invalid model index key")
            model_doc = self.document(prefix + rel)
            _object(model_doc, "model manifest", ("format", "id", "key", "files"))
            if set(model_doc) - {"format", "id", "key", "files", "model", "builder", "inputs"}:
                raise CompanionError("Unknown model manifest fields")
            summary = _object(model_doc.get("model", {}), "model summary")
            origin = {"sourceRegion", "sourceLocale", "regions", "apkSha256"}
            if summary.keys() & origin:
                _object(summary, "model origin", origin)
                regions = _array(summary["regions"], "model regions")
                if (not all(isinstance(r, str) and re.fullmatch(r"[a-z0-9_-]+", r) for r in regions)
                        or len(regions) != len(set(regions)) or summary["sourceRegion"] not in regions
                        or _story_name(summary["sourceLocale"], "model source locale") not in _STORY_LOCALES
                        or not re.fullmatch(r"[0-9a-f]{64}", _story_name(summary["apkSha256"], "model APK hash"))):
                    raise CompanionError("Invalid model origin")
            if (summary.keys() - origin - {"group", "canvas", "textures", "nodes", "character", "names", "label"}
                    or encode(summary) != encode({key: row[key] for key in row.keys() - base_fields})
                    or ("group" in summary and summary["group"] != row["key"].split("/")[2])):
                raise CompanionError("Model summary differs from models.json")
            if (model_doc.get("format") not in (2, 3) or model_doc.get("id") != model_id or model_doc.get("key") != row["key"]):
                raise CompanionError("Model manifest identity differs from its index")
            files = self._site_manifest_files(model_doc, used_assets, "model", prefix)
            expected_bytes = sum(_integer(entry.get("size"), "model logical file size", 0, MAX_FILE_BYTES)
                                 for entry in model_doc["files"].values())
            if (_integer(row["files"], "model file count", 0, MAX_FILES) != len(files)
                    or _integer(row["bytes"], "model byte count", 0, MAX_TOTAL_BYTES) != expected_bytes):
                raise CompanionError("Model index counts differ from its manifest")
            model_data = files.get("model.json")
            if model_data is None:
                raise CompanionError("Model manifest has no model.json")
            model = _object(parse_json(model_data, "model.json"), "model.json")
            model_config = model.get("model", model)
            if (type(model.get("format")) is not int or model["format"] != 2 or model.get("name") != model_id
                    or model.get("key") != row["key"] or not isinstance(model_config, dict)):
                raise CompanionError("Invalid model.json identity")
            if type(model.get("motionSync")) is not bool:
                raise CompanionError("Invalid model.json motionSync")
            textures = model_config.get("textures")
            required_files = [model_config.get("moc3"), model_config.get("prefab"), model_config.get("shaders"),
                              *(textures if isinstance(textures, list) else [])]
            if not isinstance(textures, list) or any(not isinstance(path, str) or path not in files for path in required_files):
                raise CompanionError("model.json references a missing logical file")
            model_paths.add(rel)
            model_ids[model_id] = rel
            model_keys[model_id] = row["key"]
            model_sizes[model_id] = expected_bytes

        actual_model_manifests = {name[len(prefix):] for name in site_names
                                  if _MODEL_MANIFEST.fullmatch(name[len(prefix):])}
        if actual_model_manifests != model_paths:
            raise CompanionError("Model manifests are missing, unindexed, or orphaned")

        indexed_stories, story_count = set(), 0
        for row in stories_index["stories"]:
            _object(row, "story index entry", ("id", "advId", "manifest"))
            rel = path_name(row["manifest"])
            if not _STORY_MANIFEST.fullmatch(rel) or rel in indexed_stories:
                raise CompanionError("Invalid or duplicate story manifest path")
            parts = rel.split("/")
            adv_text = parts[-1][:-5]
            if row["id"] != adv_text or type(row["advId"]) is not int or str(row["advId"]) != adv_text:
                raise CompanionError("Story index identity differs from manifest path")
            manifest = self.document(prefix + rel)
            _object(manifest, "story manifest", ("format", "advId", "root", "story", "files", "languages", "language",
                                                "models", "regions", "audio", "audioFormat", "fonts", "requires"), exact=True)
            if (manifest.get("format") != "ournotes.story-manifest/2" or type(manifest.get("advId")) is not int
                    or str(manifest["advId"]) != adv_text):
                raise CompanionError("Invalid story manifest identity")
            depth = 1 if len(parts) == 2 else 2
            if manifest.get("root") != "../" * depth:
                raise CompanionError("Story manifest root does not match its indexed path")
            story_files = self._site_manifest_files(manifest, used_assets, "story", prefix)
            if set(_STORY_COMMON_FILES) - set(story_files):
                raise CompanionError("Story manifest is missing required runtime logical files")
            languages = _object(manifest.get("languages"), "story language groups")
            if not languages:
                raise CompanionError("Story manifest has no language groups")
            if _STORY_LOCALES.keys() - languages.keys():
                raise CompanionError("Story manifest is missing a required language group")
            facts = _object(manifest["story"], "story facts", _STORY_FACTS)
            if (facts.keys() - _STORY_FACTS - {"sheetName"} or _integer(facts["advId"], "story fact id", 1) != manifest["advId"]
                    or languages.keys() != _STORY_LOCALES.keys() or not isinstance(manifest["language"], str)
                    or manifest["language"] not in languages or facts["language"] != manifest["language"]
                    or facts["languages"] != list(_STORY_LOCALES)):
                raise CompanionError("Invalid story facts or language identity")
            for code, title in _object(facts["titles"], "story titles").items():
                if code not in languages or not isinstance(title, str) or not title:
                    raise CompanionError("Invalid story title")
            for group in _array(facts["groups"], "story groups"):
                _object(group, "story group", ("kind", "id", "characters"))
            regions = _array(manifest["regions"], "story regions")
            if (not regions or not all(isinstance(r, str) and re.fullmatch(r"[a-z0-9_-]+", r) and (r == "jp") == bool(prefix)
                                       for r in regions) or len(set(regions)) != len(regions)
                    or (depth == 2 and parts[1] not in regions)):
                raise CompanionError("Invalid story regions")
            runtime_languages = {}
            for locale, group in languages.items():
                _object(group, "story language group", ("files",), exact=True)
                language_files = self._site_manifest_files(group, used_assets, "story language", prefix)
                if language_files.keys() & story_files.keys():
                    raise CompanionError("Duplicate common and language story paths")
                if set(_STORY_LANGUAGE_FILES) - language_files.keys() or "ui/ui.json" not in story_files.keys() | language_files.keys():
                    raise CompanionError("Story language is missing required UI logical files")
                runtime_languages[locale] = language_files
            models = _object(manifest["models"], "story model references")
            for model_id, model_path in models.items():
                if model_id not in model_ids or model_ids[model_id] != model_path:
                    raise CompanionError("Story model reference does not resolve through models.json")
            size = {"common": sum(map(len, story_files.values())), "models": sum(model_sizes[key] for key in models),
                    "languages": {code: sum(map(len, files.values())) for code, files in runtime_languages.items()}}
            expected_row = {"id": adv_text, "manifest": rel, **facts, "size": size,
                            **{key: manifest[key] for key in ("audio", "audioFormat", "fonts", "regions")}}
            if encode(row) != encode(expected_row):
                raise CompanionError("Story index facts or sizes differ from manifest")
            self._story_runtime_contract(story_files, runtime_languages, manifest, model_keys, used_assets, prefix)
            indexed_stories.add(rel)
            story_count += 1
        if not indexed_stories:
            raise CompanionError("Story index has no local story manifests")
        actual_story_manifests = {name[len(prefix):] for name in site_names
                                  if name.startswith(prefix + "stories/")}
        if actual_story_manifests != indexed_stories:
            raise CompanionError("Story manifests are missing, unindexed, or orphaned")

        bundles = {prefix + name for name in _PLAYER_BUNDLES}
        pages = {name for name in self.names
                 if name.startswith((prefix + "story/", prefix + "live2d/")) or name in bundles
                 or (name.endswith(".js.map") and name[:-4] in bundles)}
        if (not any(name.startswith(prefix + "story/") for name in pages)
                or not any(name.startswith(prefix + "live2d/") for name in pages)):
            raise CompanionError("Story and Live2D producer pages are both required")
        if not bundles <= pages:
            raise CompanionError("Story site is missing a fixed player bundle")
        metadata_names = {name for name in self.names if _fixed_metadata_name(name)}
        for name in sorted(pages | metadata_names):
            data = self.take(name)
            suffix = name.rsplit(".", 1)[-1].lower()
            textual = suffix in {"css", "html", "js", "json", "map", "mjs", "svg", "txt"} or name in metadata_names
            if textual:
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise CompanionError("Producer page or metadata is not valid UTF-8") from None
                if suffix == "json":
                    parse_json(data, "producer metadata JSON")

        return {"stories": story_count, "models": len(model_paths), "assets": len(used_assets)}

    def songs(self, names):
        if set(name for name in self.names if name.startswith("songs/")) != _SONG_FILES:
            raise CompanionError("Songs page must contain the exact ten-file producer closure")
        hashes = {}
        for name in sorted(_SONG_FILES):
            data = self.take(name)
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise CompanionError("Songs page files must be UTF-8 text") from None
            hashes[name] = digest(data)
        content_sha = digest(encode(hashes))
        producer = self.document("build.json") if "build.json" in self.names else None
        player_commit = producer.get("player_commit") if producer is not None else None
        if not isinstance(player_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", player_commit):
            raise CompanionError("Songs metadata must pin a local player_commit")
        if "content_sha256" in producer and checked_hash(producer["content_sha256"]) != content_sha:
            raise CompanionError("Songs content SHA differs from fixed producer metadata")
        return {"player_commit": player_commit, "content_sha256": content_sha}

    def slidepuzzle(self, names):
        manifest = self.document("slidepuzzle/manifest.json")
        _object(manifest, "slidepuzzle manifest", ("format", "files"))
        if set(manifest) - {"format", "files", "producer_commit"}:
            raise CompanionError("Unknown slidepuzzle manifest fields")
        if manifest["format"] != "moenotes.slidepuzzle/1":
            raise CompanionError("Unknown slidepuzzle manifest format")
        records = _object(manifest["files"], "slidepuzzle file map")
        if not records:
            raise CompanionError("Slidepuzzle manifest has no dist files")
        expected, seen = set(), set()
        for rel, record in records.items():
            rel = path_name(rel)
            target = rel if rel.startswith("dist/") else f"dist/{rel}"
            path = f"slidepuzzle/{target}"
            if path in seen:
                raise CompanionError("Duplicate slidepuzzle output path")
            seen.add(path)
            _object(record, "slidepuzzle file record", ("sha256", "bytes", "mime"), exact=True)
            sha = checked_hash(record["sha256"])
            size = _integer(record["bytes"], "slidepuzzle file size", 0, MAX_FILE_BYTES)
            if not isinstance(record["mime"], str):
                raise CompanionError("Invalid slidepuzzle MIME type")
            ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
            allowed_mime = _SITE_MIME.get(ext)
            mime = record["mime"].split(";", 1)[0].strip().lower()
            if allowed_mime is None or mime not in allowed_mime:
                raise CompanionError("Unreviewed slidepuzzle file type")
            data = self.take(path, sha, size)
            if mime.startswith("text/") or mime in {"application/javascript", "application/json", "image/svg+xml"}:
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise CompanionError("Text slidepuzzle asset is not valid UTF-8") from None
            expected.add(path)
        actual = {name for name in self.names if name.startswith("slidepuzzle/dist/")}
        if actual != expected:
            raise CompanionError("Slidepuzzle dist files are missing, unindexed, or orphaned")
        return {"files": len(expected)}


def _verify_full(read, names):
    names = set(names)
    if not names or len(names) > MAX_FILES:
        raise CompanionError("Missing or oversized companion inventory")
    for name in names:
        allowed_name(name)
    closure = _Closure(read, names)
    roots, ui, counts, families = [], {}, Counter(), []
    if "recognition/current.json" in names:
        recognition = closure.recognition()
        counts.update(recognition=1, recognition_member=recognition["member"], recognition_snap=recognition["snap"])
        roots.append("recognition/current.json")
        families.append("recognition")
    for name in sorted(names):
        if _UI.fullmatch(name):
            region = closure.game_ui(name)
            if region in ui:
                raise CompanionError("Multiple game UI roots for one region")
            ui[region] = name
            roots.append(name)
            counts["game_ui"] += 1
    if ui:
        families.append("game_ui")
    story_roots = []
    for prefix in ("", "jp/"):
        story_markers = {prefix + name for name in ("stories.json", "models.json", "charts.json")}
        bundles = {prefix + name for name in _PLAYER_BUNDLES}
        if (story_markers & names or any(
                name.startswith((prefix + "stories/", prefix + "models/", prefix + "story/", prefix + "live2d/"))
                or name in bundles or (name.endswith(".js.map") and name[:-4] in bundles) for name in names)):
            story_roots.append(prefix)
    if story_roots:
        story_counts = [closure.story_site(names, prefix) for prefix in story_roots]
        roots.extend(prefix + "stories.json" for prefix in story_roots)
        counts.update(story_site=1, stories=sum(item["stories"] for item in story_counts),
                      models=sum(item["models"] for item in story_counts))
        families.append("story_site")
    if any(name.startswith("songs/") for name in names):
        songs = closure.songs(names)
        roots.append("songs/index.html")
        counts["songs"] = 1
        families.append("songs")
    if "slidepuzzle/manifest.json" in names or any(name.startswith("slidepuzzle/") for name in names):
        puzzle = closure.slidepuzzle(names)
        roots.append("slidepuzzle/manifest.json")
        counts.update(slidepuzzle=1, slidepuzzle_files=puzzle["files"])
        families.append("slidepuzzle")
    if set(closure.hashes) != set(names):
        raise CompanionError("Missing, unsupported, or unreferenced companion files")
    total = sum(closure.sizes.values())
    if total > MAX_TOTAL_BYTES:
        raise CompanionError("Companion closure exceeds total byte limit")
    metadata = dict(roots=sorted(roots), game_ui=ui, counts=dict(counts), files=len(names), bytes=total)
    if set(families) - {"recognition", "game_ui"}:
        metadata["families"] = sorted(families)
    if "songs" in families:
        metadata["songs"] = songs
    if "slidepuzzle" in families:
        metadata["slidepuzzle"] = puzzle
    return dict(sorted(closure.hashes.items())), metadata, dict(closure.sizes)


def _verify(read, names):
    files, metadata, _ = _verify_full(read, names)
    return files, metadata


def verify(root):
    names = inventory(root)
    try:
        files, metadata, _ = _verify_full(lambda name: read_file(root, name), names)
    finally:
        pass
    if inventory(root) != names:
        raise CompanionError("Companion inventory changed while validating")
    return files, metadata


def verify_with_sizes(root):
    names = inventory(root)
    files, metadata, sizes = _verify_full(lambda name: read_file(root, name), names)
    if inventory(root) != names:
        raise CompanionError("Companion inventory changed while validating")
    return files, metadata, sizes


def blob_key(sha):
    return f"store/companions/{checked_hash(sha)[:2]}/{sha}"


def load(store, sha, public_url=None):
    checked_hash(sha)
    public_urls = {blob_key(sha): public_url} if public_url else None
    demand.require(store, [blob_key(sha)], "companion-required-descriptor", public_urls=public_urls)
    item = store.read(blob_key(sha))
    if not item or len(item[0]) > MAX_FILE_BYTES or digest(item[0]) != sha:
        raise CompanionError("Missing or damaged companion SHA object")
    return item[0]


def _immutable(store, key, data):
    try:
        store.write(key, data)
    except Conflict:
        pass
    item = store.read(key)
    if not item or item[0] != data:
        raise CompanionError("Immutable companion object differs")



def _family_set(metadata):
    families = set(metadata.get("families", ()))
    counts = metadata.get("counts", {})
    for family in ("recognition", "songs", "game_ui", "story_site", "slidepuzzle"):
        if counts.get(family):
            families.add(family)
    return families


def _story_prefixes(metadata):
    return tuple(prefix for prefix in ("", "jp/")
                 if prefix + "stories.json" in metadata.get("roots", ()))


def _story_page_name(name, prefix):
    if prefix == "jp/":
        if not name.startswith("jp/"):
            return False
        rel = name[3:]
    else:
        if name.startswith("jp/"):
            return False
        rel = name
    return (rel.startswith(("story/", "live2d/")) or rel in _PLAYER_BUNDLES
            or (rel.endswith(".js.map") and rel[:-4] in _PLAYER_BUNDLES))


def _story_pages(prefix, files, sizes, read_bytes):
    pages = {}
    for name, sha in files.items():
        if not _story_page_name(name, prefix):
            continue
        if sizes is not None and name in sizes:
            size = sizes[name]
        else:
            data = read_bytes(name)
            if digest(data) != sha:
                raise CompanionError(f"Companion file digest mismatch: {name}")
            size = len(data)
        pages[name] = (sha, size)
    return pages


def _entry_asset_refs(entry, label):
    if not isinstance(entry, dict):
        raise CompanionError(f"Invalid {label} file entry")
    if "asset" in entry and "parts" not in entry:
        raw, size = entry.get("asset"), entry.get("size")
        stored = entry.get("stored")
        if not isinstance(raw, str) or type(size) is not int or size < 0:
            raise CompanionError(f"Invalid {label} asset entry")
        if stored is not None and (type(stored) is not int or stored < 0):
            raise CompanionError(f"Invalid {label} stored size")
        return [(raw, size, stored)]
    if "parts" in entry and "asset" not in entry:
        parts = entry.get("parts")
        if not isinstance(parts, list) or not parts:
            raise CompanionError(f"Invalid {label} parts entry")
        refs = []
        for part in parts:
            if not isinstance(part, list) or len(part) not in (3, 4):
                raise CompanionError(f"Invalid {label} part entry")
            _, raw, size = part[:3]
            stored = part[3] if len(part) == 4 else None
            if not isinstance(raw, str) or type(size) is not int or size < 0:
                raise CompanionError(f"Invalid {label} part entry")
            if stored is not None and (type(stored) is not int or stored < 0):
                raise CompanionError(f"Invalid {label} stored part size")
            refs.append((raw, size, stored))
        return refs
    raise CompanionError(f"Invalid {label} file entry")


def _decode_descriptor(raw, stored):
    if raw.endswith(".gz"):
        try:
            return gzip.decompress(stored)
        except Exception:
            raise CompanionError("Invalid compressed story resource descriptor") from None
    if raw.endswith(".br"):
        try:
            import brotli
            return brotli.decompress(stored)
        except Exception:
            raise CompanionError("Invalid compressed story resource descriptor") from None
    return stored


def _story_document_from_bytes(data, name):
    doc = parse_json(data, name)
    if not isinstance(doc, dict):
        raise CompanionError(f"Invalid {name}")
    return doc


def _story_index_documents(prefix, read_bytes, available):
    out = {}
    for index_name, version in (("stories.json", "ournotes.stories/1"), ("models.json", 2),
                                ("charts.json", 2)):
        name = prefix + index_name
        if name not in available:
            raise CompanionError(f"Story site is missing {name}")
        data = read_bytes(name)
        doc = _story_document_from_bytes(data, name)
        if doc.get("format") != version:
            raise CompanionError(f"Unexpected {name} format")
        if index_name == "stories.json":
            if set(doc) != {"format", "stories"} or not isinstance(doc["stories"], list):
                raise CompanionError("Invalid stories.json")
        elif index_name == "models.json":
            if set(doc) != {"format", "models"} or not isinstance(doc["models"], list):
                raise CompanionError("Invalid models.json")
        else:
            if set(doc) != {"format", "charts"} or doc["charts"] != []:
                raise CompanionError("Invalid story-site charts.json")
        out[index_name] = (doc, data)
    return out


def _story_closure_files(prefix, stories_doc, models_doc, available, read_bytes,
                         file_shas, sizes, pages):
    result = dict(pages)
    asset_files = {}
    seen_story_ids = set()
    seen_manifests = set()

    def record_manifest(name, data, label):
        if name not in available or name not in file_shas:
            raise CompanionError(f"Missing story manifest: {name}")
        sha = file_shas[name]
        if digest(data) != sha:
            raise CompanionError(f"Companion file digest mismatch: {name}")
        if sizes is not None and name in sizes and sizes[name] != len(data):
            raise CompanionError(f"Companion file size mismatch: {name}")
        if name in seen_manifests:
            raise CompanionError("Duplicate story manifest")
        seen_manifests.add(name)
        result[name] = (sha, len(data))

    def record_asset(raw, declared, stored):
        match = _SITE_ASSET.fullmatch(raw) if isinstance(raw, str) else None
        if match is None:
            raise CompanionError(f"Invalid story asset path: {raw}")
        full = prefix + raw
        if full not in available or full not in file_shas:
            raise CompanionError(f"Missing story asset: {full}")
        sha = file_shas[full]
        compression = match[3]
        if stored is not None:
            expected = stored
        else:
            expected = declared
        if sizes is not None and full in sizes:
            actual = sizes[full]
            if stored is not None and actual != stored:
                raise CompanionError(f"Story stored asset size mismatch: {full}")
            if stored is None and compression is None and actual != declared:
                raise CompanionError(f"Story asset size mismatch: {full}")
        else:
            if compression is not None and stored is None:
                raise CompanionError(f"Missing stored size for compressed story asset: {full}")
            actual = expected
        if compression is None and sha != match[1]:
            raise CompanionError(f"Story asset digest differs from content address: {full}")
        previous = asset_files.get(full)
        if previous is not None and previous != (sha, actual):
            raise CompanionError(f"Conflicting story asset: {full}")
        asset_files[full] = (sha, actual)

    def load_manifest_entries(name, data, label, descriptors):
        doc = _story_document_from_bytes(data, name)
        maps = [doc.get("files")]
        languages = doc.get("languages", {})
        if not isinstance(languages, dict):
            raise CompanionError(f"Invalid {label} languages")
        for group in languages.values():
            if not isinstance(group, dict) or not isinstance(group.get("files"), dict):
                raise CompanionError(f"Invalid {label} language files")
            maps.append(group["files"])
        for entries in maps:
            if not isinstance(entries, dict):
                raise CompanionError(f"Invalid {label} file map")
            for logical, entry in entries.items():
                refs = _entry_asset_refs(entry, label)
                for raw, declared, stored in refs:
                    record_asset(raw, declared, stored)
                if descriptors and isinstance(logical, str) and logical.startswith("resources/") and "asset" in entry:
                    descriptor_name = prefix + entry["asset"]
                    if descriptor_name not in available or descriptor_name not in file_shas:
                        raise CompanionError(f"Missing story resource descriptor: {descriptor_name}")
                    raw_data = read_bytes(descriptor_name)
                    if digest(raw_data) != file_shas[descriptor_name]:
                        raise CompanionError(f"Companion file digest mismatch: {descriptor_name}")
                    decoded = _decode_descriptor(entry["asset"], raw_data)
                    descriptor = _story_document_from_bytes(decoded, descriptor_name)
                    artifacts = descriptor.get("artifacts")
                    if not isinstance(artifacts, list) or not artifacts:
                        raise CompanionError(f"Invalid story resource descriptor: {descriptor_name}")
                    for artifact in artifacts:
                        if not isinstance(artifact, dict) or not isinstance(artifact.get("asset"), str):
                            raise CompanionError(f"Invalid story resource artifact: {descriptor_name}")
                        size = artifact.get("bytes")
                        if type(size) is not int or size < 1:
                            raise CompanionError(f"Invalid story resource artifact size: {descriptor_name}")
                        record_asset(artifact["asset"], size, None)

    for row in stories_doc["stories"]:
        if not isinstance(row, dict):
            raise CompanionError("Invalid story index row")
        rel = path_name(row.get("manifest"))
        if not _STORY_MANIFEST.fullmatch(rel):
            raise CompanionError("Invalid story manifest path")
        key = str(row.get("advId"))
        if key in seen_story_ids:
            raise CompanionError("Duplicate story id")
        seen_story_ids.add(key)
        full = prefix + rel
        data = read_bytes(full)
        record_manifest(full, data, "story")
        load_manifest_entries(full, data, "story", True)

    for row in models_doc["models"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise CompanionError("Invalid model index row")
        rel = path_name(row.get("manifest"))
        if not _MODEL_MANIFEST.fullmatch(rel) or rel != f"models/{row['id']}.json":
            raise CompanionError("Invalid model manifest path")
        full = prefix + rel
        data = read_bytes(full)
        record_manifest(full, data, "model")
        load_manifest_entries(full, data, "model", False)

    result.update(asset_files)
    return result


def _previous_recognition_files(store, prev_files):
    """Resolve the old recognition bundle's exact file set from only its two small JSON manifests."""
    pointer_name = "recognition/current.json"
    if pointer_name not in prev_files:
        raise CompanionError("Previous recognition pointer is missing from its revision")
    pointer_sha = prev_files[pointer_name]
    pointer = _story_document_from_bytes(load(store, pointer_sha, public_url=pointer_name), pointer_name)
    _object(pointer, "recognition pointer", ("format", "bundle"), exact=True)
    if pointer["format"] != "moenotes.recognition-pointer/1":
        raise CompanionError("Unknown recognition pointer format")
    ref = _object(pointer["bundle"], "recognition bundle ref", ("sha256", "bytes"), exact=True)
    bundle_sha = checked_hash(ref["sha256"])
    _integer(ref["bytes"], "bundle size", 1, MAX_JSON_BYTES)
    bundle_name = f"assets/{bundle_sha}.json"
    if bundle_name not in prev_files or prev_files[bundle_name] != bundle_sha:
        raise CompanionError("Previous recognition bundle is missing from its revision")
    bundle_data = load(store, bundle_sha, public_url=bundle_name)
    if len(bundle_data) != ref["bytes"]:
        raise CompanionError("Previous recognition bundle size differs")
    bundle = _story_document_from_bytes(bundle_data, bundle_name)
    _object(bundle, "recognition bundle", ("format", "inputsSha256", "previous", "entries", "counts", "files"), exact=True)
    if bundle["format"] != "moenotes.recognition-bundle/2":
        raise CompanionError("Unknown recognition bundle format")
    checked_hash(bundle["inputsSha256"])
    if bundle["previous"] is not None:
        previous = _object(bundle["previous"], "previous identity", ("sha256", "bytes"), exact=True)
        checked_hash(previous["sha256"])
        _integer(previous["bytes"], "previous bundle size", 1)
    entries = _object(bundle["entries"], "recognition entries", ("gallery", "models"), exact=True)
    records = _object(bundle["files"], "recognition files")
    counts = _object(bundle["counts"], "recognition counts", ("member", "snap"), exact=True)
    for kind in ("member", "snap"):
        _integer(counts[kind], f"recognition {kind} count", 1, MAX_FILES)
    for role, expected in (("gallery", "gallery/manifest.json"), ("models", "models/manifest.json")):
        if entries[role] != expected or entries[role] not in records:
            raise CompanionError("Missing recognition entry")
    names = {pointer_name, bundle_name}
    for logical, record in records.items():
        path_name(logical)
        _object(record, "recognition file", ("path", "sha256", "bytes", "contentType"), exact=True)
        path = record["path"]
        match = _ASSET.fullmatch(path) if isinstance(path, str) else None
        if not match or match[1] != checked_hash(record["sha256"]):
            raise CompanionError("Unpinned recognition file path or redirect URL")
        _integer(record["bytes"], "recognition file size", 1, MAX_FILE_BYTES)
        if not isinstance(record["contentType"], str) or record["contentType"].split(";", 1)[0] != _MIME[match[2]]:
            raise CompanionError("Unexpected recognition file content type")
        if path not in prev_files or prev_files[path] != record["sha256"]:
            raise CompanionError(f"Previous recognition file differs from its revision: {path}")
        names.add(path)
    return names


def _read_previous_story_roots(store, prev_files, prev_sizes, prev_meta):
    result = {}
    prefixes = _story_prefixes(prev_meta)
    if not prefixes:
        return result
    index_names = [prefix + index for prefix in prefixes
                   for index in ("stories.json", "models.json", "charts.json") if prefix + index in prev_files]
    demand.require(store, (blob_key(prev_files[name]) for name in index_names), "story-merge-indexes",
                   public_urls={blob_key(prev_files[name]): name for name in index_names})
    def read_prev(name):
        if name not in prev_files:
            raise CompanionError(f"Missing previous companion file: {name}")
        return load(store, prev_files[name], public_url=name)
    for prefix in prefixes:
        indexes = _story_index_documents(prefix, read_prev, prev_files)
        stories_doc, stories_bytes = indexes["stories.json"]
        models_doc, models_bytes = indexes["models.json"]
        names = [prefix + path_name(row["manifest"]) for row in stories_doc["stories"] + models_doc["models"]]
        reachable = [name for name in names if name in prev_files]
        demand.require(store, (blob_key(prev_files[name]) for name in reachable),
                       "story-merge-reachable-manifests",
                       public_urls={blob_key(prev_files[name]): name for name in reachable})
        pages = _story_pages(prefix, prev_files, prev_sizes, read_prev)
        files = _story_closure_files(prefix, stories_doc, models_doc, prev_files, read_prev,
                                     prev_files, prev_sizes, pages)
        for index_name, (_, data) in indexes.items():
            name = prefix + index_name
            sha = prev_files[name]
            if digest(data) != sha:
                raise CompanionError(f"Companion file digest mismatch: {name}")
            if prev_sizes is not None and name in prev_sizes and prev_sizes[name] != len(data):
                raise CompanionError(f"Companion file size mismatch: {name}")
            files[name] = (sha, len(data))
        result[prefix] = {
            "files": files,
            "stories": stories_doc,
            "models": models_doc,
            "stories_count": len(stories_doc["stories"]),
            "models_count": len(models_doc["models"]),
            "roots": [prefix + name for name in ("stories.json", "models.json", "charts.json")],
        }
    return result


def _merge_story_rows(old_doc, new_doc, kind):
    rows = {}
    for row in old_doc.get(kind, []):
        if not isinstance(row, dict):
            raise CompanionError("Invalid story index row")
        key = str(row.get("advId")) if kind == "stories" else row.get("id")
        if not isinstance(key, str) or key in rows:
            raise CompanionError("Invalid or duplicate story index row")
        rows[key] = row
    for row in new_doc.get(kind, []):
        if not isinstance(row, dict):
            raise CompanionError("Invalid story index row")
        key = str(row.get("advId")) if kind == "stories" else row.get("id")
        if not isinstance(key, str):
            raise CompanionError("Invalid story index row")
        old = rows.get(key)
        if kind == "models" and old is not None and old.get("key") != row.get("key"):
            raise CompanionError("Story model key changed for an existing model id")
        rows[key] = row
    field = "manifest"
    ordered = sorted(rows.values(), key=lambda row: (str(row.get(field)), str(row.get("id", row.get("advId")))))
    return {"stories" if kind == "stories" else "models": ordered,
            "format": "ournotes.stories/1" if kind == "stories" else 2}


def _combine_metadata(local_meta, story_counts, story_roots, has_story, files_count, total_bytes):
    metadata = dict(local_meta)
    counts = dict(local_meta["counts"])
    if has_story:
        counts["story_site"] = 1
        counts["stories"] = story_counts[0]
        counts["models"] = story_counts[1]
    else:
        for key in ("story_site", "stories", "models"):
            counts.pop(key, None)
    metadata["counts"] = counts
    story_root_names = {prefix + "stories.json" for prefix in story_roots}
    roots = [root for root in local_meta["roots"] if root not in story_root_names]
    if has_story:
        roots.extend(story_root_names)
    metadata["roots"] = sorted(set(roots))
    families = _family_set(local_meta)
    if has_story:
        families.add("story_site")
    else:
        families.discard("story_site")
    if families - {"recognition", "game_ui"}:
        metadata["families"] = sorted(families)
    else:
        metadata.pop("families", None)
    metadata["files"] = files_count
    metadata["bytes"] = total_bytes
    return metadata


def stage_incremental(store, root, previous):
    """Stage a complete local closure while carrying verified immutable previous story files.

    Every local file is fully verified by verify_with_sizes(). Previous non-story families must be
    covered by the local closure. Previous story_site files are carried by SHA-256 reference; when
    local root also contains story_site, the story model and story indexes are merged and old
    content-addressed assets are only carried if still reachable from the merged manifests.
    """
    if previous is None:
        return stage(store, root, None)
    prev_files, prev_meta, prev_sizes = _read_revision(store, checked_hash(previous))
    local_files, local_meta, local_sizes = verify_with_sizes(root)
    prev_families = _family_set(prev_meta)
    local_families = _family_set(local_meta)
    if not (set(prev_meta["game_ui"]) <= set(local_meta["game_ui"])):
        raise CompanionError("Missing previously included companion family or region")
    carry_recognition = (demand.enabled(store) and "recognition" in prev_families
                         and "recognition" not in local_families)
    missing = (prev_families - {"story_site"}) - local_families
    if carry_recognition:
        missing.discard("recognition")
    if missing:
        raise CompanionError("Missing previously included companion family or region")

    local_has_story = "story_site" in local_families
    # Stories and recognition share the assets/ namespace. When neither is being
    # replaced, their verified union can be carried by reference without rewalking it.
    carry_union = (demand.enabled(store) and not local_has_story and prev_sizes is not None
                   and (carry_recognition or "recognition" not in prev_families))
    # Rebuilding recognition on a sparse runner must not pull every previous story manifest:
    # the old recognition owns exactly two small manifests plus its own asset paths, so the
    # remaining previous revision is the complete story closure carried by SHA-256 reference.
    carry_sparse_story = (demand.enabled(store) and not local_has_story and prev_sizes is not None
                          and "story_site" in prev_families and not carry_recognition
                          and "recognition" in prev_families)
    old_recognition_names = (_previous_recognition_files(store, prev_files)
                             if carry_sparse_story else set())
    prev_story = (_read_previous_story_roots(store, prev_files, prev_sizes, prev_meta)
                  if "story_site" in prev_families and not carry_union and not carry_sparse_story else {})
    local_story_files = {}
    generated = {}
    final_files = {}
    final_sizes = {}
    final_story = {}
    story_counts = (0, 0)
    story_roots = ()

    if not local_has_story:
        # Keep the previous story site untouched; replace songs/recognition from the local closure.
        if prev_story:
            for prefix, info in prev_story.items():
                final_story.update(info["files"])
            counts = prev_meta["counts"]
            story_counts = (sum(info["stories_count"] for info in prev_story.values()),
                            sum(info["models_count"] for info in prev_story.values()))
            story_roots = tuple(prev_story)
        final_files.update(local_files)
        final_sizes.update(local_sizes)
        for name, (sha, size) in final_story.items():
            if name in final_files:
                if final_files[name] != sha:
                    raise CompanionError(f"Conflicting local and carried companion file: {name}")
                continue
            if name not in prev_files or prev_files[name] != sha:
                raise CompanionError(f"Carried companion file differs from previous revision: {name}")
            final_files[name] = sha
            final_sizes[name] = size
    elif not prev_story:
        # No previous story site to merge; the local closure is complete.
        final_files.update(local_files)
        final_sizes.update(local_sizes)
        story_counts = (local_meta["counts"].get("stories", 0), local_meta["counts"].get("models", 0))
        story_roots = _story_prefixes(local_meta)
    else:
        # Merge the local story subset with the previous story closure.
        local_prefixes = set(_story_prefixes(local_meta))
        prefixes = sorted(set(prev_story) | local_prefixes,
                          key=lambda value: (value != "", value))
        # Read the local story indexes and compute the exact local story file set for provenance.
        local_indexes = {prefix: _story_index_documents(prefix, lambda name: read_file(root, name),
                                                         local_files) for prefix in local_prefixes}
        local_story_closure = {}
        for prefix in local_prefixes:
            stories_doc, _ = local_indexes[prefix]["stories.json"]
            models_doc, _ = local_indexes[prefix]["models.json"]
            pages = _story_pages(prefix, local_files, local_sizes, lambda name: read_file(root, name))
            files = _story_closure_files(prefix, stories_doc, models_doc, local_files,
                                         lambda name: read_file(root, name), local_files,
                                         local_sizes, pages)
            for index_name, (_, data) in local_indexes[prefix].items():
                name = prefix + index_name
                sha = local_files[name]
                if digest(data) != sha:
                    raise CompanionError(f"Companion file digest mismatch: {name}")
                if local_sizes[name] != len(data):
                    raise CompanionError(f"Companion file size mismatch: {name}")
                files[name] = (sha, len(data))
            local_story_closure.update(files)
        # Non-story files from the local closure (songs, recognition, other preserved families).
        for name, sha in local_files.items():
            if name in local_story_closure:
                continue
            final_files[name] = sha
            final_sizes[name] = local_sizes[name]

        available = set(prev_files) | set(local_files)
        file_shas = dict(prev_files)
        file_shas.update(local_files)
        # Existing old files that are carried keep previous sizes; new files use local sizes.
        known_sizes = dict(prev_sizes) if prev_sizes is not None else {}
        known_sizes.update(local_sizes)
        # For old revisions without a size map, derive manifest/model sizes by reading the small JSON.
        def old_size(name):
            if prev_sizes is not None and name in prev_sizes:
                return prev_sizes[name]
            if name in prev_files:
                return len(load(store, prev_files[name], public_url=name))
            return None

        merged_docs = {}
        total_stories = total_models = 0
        for prefix in prefixes:
            old_info = prev_story.get(prefix)
            new_info = None
            if prefix in local_prefixes:
                new_info = local_indexes[prefix]
            old_stories = old_info["stories"] if old_info else {"format": "ournotes.stories/1", "stories": []}
            old_models = old_info["models"] if old_info else {"format": 2, "models": []}
            new_stories = new_info["stories.json"][0] if new_info else {"format": "ournotes.stories/1", "stories": []}
            new_models = new_info["models.json"][0] if new_info else {"format": 2, "models": []}
            stories_doc = _merge_story_rows(old_stories, new_stories, "stories")
            models_doc = _merge_story_rows(old_models, new_models, "models")
            encoded_stories = encode(stories_doc)
            encoded_models = encode(models_doc)
            encoded_charts = encode({"format": 2, "charts": []})
            merged_docs[prefix] = (stories_doc, models_doc)

            def read_merged(name, _prefix=prefix):
                if name in generated:
                    return generated[name]
                if name in local_files:
                    return read_file(root, name)
                if name in prev_files:
                    return load(store, prev_files[name], public_url=name)
                raise CompanionError(f"Missing story dependency: {name}")

            # Local story pages replace old ones when local provides them; otherwise carry previous pages.
            local_pages = _story_pages(prefix, local_files, local_sizes, lambda name: read_file(root, name))
            if local_pages:
                pages = local_pages
            elif old_info:
                pages = {name: value for name, value in old_info["files"].items()
                         if _story_page_name(name, prefix)}
            else:
                pages = {}
            names = {
                prefix + "stories.json": encoded_stories,
                prefix + "models.json": encoded_models,
                prefix + "charts.json": encoded_charts,
            }
            merged_index_shas = {}
            for name, data in names.items():
                generated[name] = data
                sha = digest(data)
                available.add(name)
                file_shas[name] = sha
                merged_index_shas[name] = sha
                known_sizes[name] = len(data)
            # Total size lookup: prefer explicit old/local sizes; fall back to old_size for pages.
            lookup_sizes = dict(known_sizes)
            for name in list(pages):
                if name not in lookup_sizes:
                    if name in local_sizes:
                        lookup_sizes[name] = local_sizes[name]
                    else:
                        value = old_size(name)
                        if value is None:
                            raise CompanionError(f"Missing size for story page: {name}")
                        lookup_sizes[name] = value
            files = _story_closure_files(prefix, stories_doc, models_doc, available, read_merged,
                                         file_shas, lookup_sizes, pages)
            for name, data in names.items():
                files[name] = (digest(data), len(data))
            for name, (sha, size) in files.items():
                if name in final_files:
                    if final_files[name] != sha:
                        raise CompanionError(f"Conflicting story companion file: {name}")
                    continue
                if name in prev_files and name not in local_files and name not in generated:
                    if prev_files[name] != sha:
                        raise CompanionError(f"Carried story file differs from previous revision: {name}")
                final_files[name] = sha
                final_sizes[name] = size
            total_stories += len(stories_doc["stories"])
            total_models += len(models_doc["models"])
        story_counts = (total_stories, total_models)
        story_roots = tuple(prefixes)

    if carry_union:
        story_roots = _story_prefixes(prev_meta)
        story_counts = (prev_meta["counts"].get("stories", 0), prev_meta["counts"].get("models", 0))
    if carry_sparse_story:
        story_roots = _story_prefixes(prev_meta)
        story_counts = (prev_meta["counts"].get("stories", 0), prev_meta["counts"].get("models", 0))
        for name, sha in prev_files.items():
            if (name in _SONG_FILES or name.startswith(("songs/", "slidepuzzle/", "game-ui/"))
                    or name == "build.json" or name in old_recognition_names):
                continue
            if name in final_files:
                if final_files[name] != sha:
                    raise CompanionError(f"Conflicting carried companion file: {name}")
                continue
            final_files[name] = sha
            final_sizes[name] = prev_sizes[name]
    if carry_union or carry_recognition:
        old_story_names = {name for info in prev_story.values() for name in info["files"]}
        for name, sha in prev_files.items():
            if name in _SONG_FILES or name.startswith(("songs/", "slidepuzzle/", "game-ui/")) or name == "build.json":
                continue
            if not carry_union and name in old_story_names:
                continue
            if name in final_files:
                if final_files[name] != sha:
                    raise CompanionError(f"Conflicting carried companion file: {name}")
                continue
            final_files[name] = sha
            final_sizes[name] = prev_sizes[name] if prev_sizes is not None else len(load(store, sha, public_url=name))
        if carry_recognition:
            counts = dict(local_meta["counts"])
            counts.update({k: v for k, v in prev_meta["counts"].items() if k.startswith("recognition")})
            local_meta = dict(local_meta, counts=counts,
                              roots=sorted(set(local_meta["roots"]) | {"recognition/current.json"}))
    metadata = _combine_metadata(local_meta, story_counts, story_roots,
                                 bool(story_roots), len(final_files), sum(final_sizes.values()))
    _validate_metadata(metadata, final_files)
    if not (set(prev_meta["game_ui"]) <= set(metadata["game_ui"])) or not (prev_families <= _family_set(metadata)):
        raise CompanionError("Missing previously included companion family or region")

    # Persist new local files and merged indexes; carried prior blobs stay remote-only.
    for name, sha in sorted(final_files.items()):
        if name in generated:
            data = generated[name]
            if digest(data) != sha:
                raise Conflict(f"Generated companion file changed: {name}")
            _immutable(store, blob_key(sha), data)
        elif name in local_files:
            data = read_file(root, name)
            if digest(data) != sha:
                raise Conflict("Companion file changed during staging")
            _immutable(store, blob_key(sha), data)
        else:
            if name not in prev_files or prev_files[name] != sha:
                raise CompanionError(f"Carried companion file differs from previous revision: {name}")
    if inventory(root) != set(local_files):
        raise Conflict("Companion inventory changed during staging")
    index = encode(dict(format=FORMAT, files=final_files, metadata=metadata,
                        sizes={name: final_sizes[name] for name in final_files}))
    revision = digest(index)
    _immutable(store, version_key(revision, "companions"), index)
    return revision


_METADATA_COUNTS = {
    "recognition", "recognition_member", "recognition_snap", "game_ui", "story_site",
    "stories", "models", "songs", "slidepuzzle", "slidepuzzle_files",
}
_METADATA_FAMILIES = {"recognition", "game_ui", "story_site", "songs", "slidepuzzle"}
_METADATA_KEYS = {"roots", "game_ui", "counts", "files", "bytes", "families", "songs", "slidepuzzle"}


def _validate_metadata(metadata, files):
    metadata = _object(metadata, "companions metadata", ("roots", "game_ui", "counts", "files", "bytes"))
    if set(metadata) - _METADATA_KEYS:
        raise CompanionError("Unknown companions metadata fields")
    roots = metadata["roots"]
    if not isinstance(roots, list):
        raise CompanionError("Invalid companions metadata roots")
    for root in roots:
        allowed_name(root)
    if roots != sorted(set(roots)):
        raise CompanionError("Companions metadata roots are not sorted and unique")
    ui = _object(metadata["game_ui"], "companions metadata game_ui")
    for region, path in ui.items():
        if region not in ("tw", "jp") or not isinstance(path, str) or not _UI.fullmatch(path) or path not in files:
            raise CompanionError("Invalid companions metadata game_ui")
    counts = _object(metadata["counts"], "companions metadata counts")
    if set(counts) - _METADATA_COUNTS:
        raise CompanionError("Unknown companions metadata count")
    for value in counts.values():
        if type(value) is not int or value < 0 or value > MAX_FILES:
            raise CompanionError("Invalid companions metadata count")
    if _integer(metadata["files"], "companions metadata file count", 0, MAX_FILES) != len(files):
        raise CompanionError("Companions metadata file count differs")
    _integer(metadata["bytes"], "companions metadata byte count", 0, MAX_TOTAL_BYTES)
    if "families" in metadata:
        families = metadata["families"]
        if (not isinstance(families, list) or not families or families != sorted(set(families))
                or any(not isinstance(family, str) or family not in _METADATA_FAMILIES for family in families)):
            raise CompanionError("Invalid companions metadata families")
    if "songs" in metadata:
        songs = _object(metadata["songs"], "companions songs metadata", ("player_commit", "content_sha256"))
        commit = songs["player_commit"]
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise CompanionError("Invalid companions songs metadata")
        checked_hash(songs["content_sha256"])
    if "slidepuzzle" in metadata:
        puzzle = _object(metadata["slidepuzzle"], "companions slidepuzzle metadata", ("files",))
        _integer(puzzle["files"], "slidepuzzle metadata file count", 0, MAX_FILES)
    return metadata


def _read_revision(store, revision):
    revision = checked_hash(revision)
    try:
        index = read_version(store, revision, "companions", FORMAT)
    except (IntegrityError, ValueError, KeyError, TypeError):
        raise CompanionError("Missing or damaged companions revision") from None
    _object(index, "companions index", ("format", "files", "metadata"))
    if set(index) - {"format", "files", "metadata", "sizes"}:
        raise CompanionError("Unknown companions index fields")
    if index["format"] != FORMAT:
        raise CompanionError("Unknown companions publication format")
    files = _object(index["files"], "companions SHA map")
    if not files or len(files) > MAX_FILES:
        raise CompanionError("Missing or oversized companion SHA map")
    for name, sha in files.items():
        allowed_name(name)
        try:
            checked_hash(sha)
        except IntegrityError:
            raise CompanionError("Invalid companion file SHA-256") from None
    metadata = _validate_metadata(index["metadata"], files)
    sizes = index.get("sizes")
    if sizes is not None:
        sizes = _object(sizes, "companions size map", set(files), exact=True)
        for name, size in sizes.items():
            _integer(size, "companion file size", 0, MAX_FILE_BYTES)
        if sum(sizes.values()) != metadata["bytes"]:
            raise CompanionError("Companion size map differs from metadata bytes")
    return files, metadata, sizes


def restore(store, revision, *, verify_blobs=True):
    files, metadata, sizes = _read_revision(store, revision)
    if not verify_blobs:
        return files, metadata
    actual, verified, actual_sizes = _verify_full(lambda name: load(store, files[name], public_url=name), files)
    if actual != files or verified != metadata:
        raise CompanionError("Companion snapshot metadata or closure differs")
    if sizes is not None and actual_sizes != sizes:
        raise CompanionError("Companion snapshot size map differs")
    return actual, verified


def revision_sizes(store, revision):
    return _read_revision(store, revision)[2]


def published_story_ids(store, revision):
    """Ids with complete story manifests in both story roots of a verified previous revision."""
    files, metadata, _ = _read_revision(store, checked_hash(revision))
    roots = _story_prefixes(metadata)
    if set(roots) != {"", "jp/"}:
        return set()
    found = []
    index_names = [prefix + "stories.json" for prefix in roots]
    demand.require(store, (blob_key(files[name]) for name in index_names), "story-existing-id-index",
                   public_urls={blob_key(files[name]): name for name in index_names})
    for prefix in ("", "jp/"):
        name = prefix + "stories.json"
        data = load(store, files[name], public_url=name)
        if digest(data) != files[name]:
            raise CompanionError("Damaged previous story index")
        doc = _story_document_from_bytes(data, name)
        if doc.get("format") != "ournotes.stories/1" or not isinstance(doc.get("stories"), list):
            raise CompanionError("Invalid previous story index")
        ids = set()
        for row in doc["stories"]:
            if not isinstance(row, dict) or type(row.get("advId")) is not int:
                raise CompanionError("Invalid previous story row")
            manifest = path_name(row.get("manifest"))
            if prefix + manifest not in files:
                raise CompanionError("Previous story manifest is missing from its revision")
            ids.add(row["advId"])
        found.append(ids)
    return found[0] & found[1]


def stage(store, root, previous=None):
    files, metadata = verify(root)
    if previous is not None:
        _, prior, _ = _read_revision(store, checked_hash(previous))
        if (not set(prior["game_ui"]) <= set(metadata["game_ui"])
                or any(prior["counts"].get(family) and not metadata["counts"].get(family)
                       for family in ("recognition", "story_site", "songs", "slidepuzzle"))):
            raise CompanionError("Missing previously included companion family or region")
    sizes = {}
    for name, sha in files.items():
        data = read_file(root, name)
        if digest(data) != sha:
            raise Conflict("Companion file changed during staging")
        sizes[name] = len(data)
        _immutable(store, blob_key(sha), data)
    if inventory(root) != set(files):
        raise Conflict("Companion inventory changed during staging")
    index = encode(dict(format=FORMAT, files=files, metadata=metadata, sizes=sizes))
    revision = digest(index)
    _immutable(store, version_key(revision, "companions"), index)
    return revision
