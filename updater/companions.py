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

from .publication import IntegrityError, checked_hash, digest, encode, version_key
from .storage import Conflict, _reject_links, _validate_key


FORMAT = "moenotes.companions/1"
LOCK_FORMAT = "moenotes.companions-input/1"
MAX_FILES = 100_000
MAX_FILE_BYTES = 256 << 20
MAX_TOTAL_BYTES = 4 << 30
MAX_JSON_BYTES = 16 << 20
_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
_ASSET = re.compile(r"assets/([0-9a-f]{64})\.(json|onnx|bin|js|mjs|wasm)\Z")
_SITE_ASSET = re.compile(r"assets/([0-9a-f]{64})\.([a-z0-9]+)(?:\.(gz|br))?\Z")
_UI = re.compile(r"game-ui/(tw|jp)/([0-9a-f]{64})/manifest\.json\Z")
_UI_FILE = re.compile(r"game-ui/(tw|jp)/[0-9a-f]{64}/[A-Za-z0-9_./-]+\.(json|png|webp|jpg|jpeg)\Z")
_STORY_MANIFEST = re.compile(r"stories/(?:[A-Za-z0-9][A-Za-z0-9_-]{0,31}/)?[0-9]+\.json\Z")
_STORY_COMMON_FILES = ("story.json", "episode.json", "scene.json", "ui/ui.json")
_STORY_REQUIRED_LOCALES = ("ja", "en", "zh-Hant", "zh-Hans", "ko")
_STORY_LANGUAGE_FILES = ("ui/fonts.json", "ui/languages.json")
_MODEL_MANIFEST = re.compile(r"models/[A-Za-z0-9][A-Za-z0-9_.-]*\.json\Z")
_PAGE_SUFFIXES = {"css", "html", "ico", "js", "json", "map", "mjs", "png", "jpg", "jpeg", "svg", "txt", "webp",
                  "ttf", "woff", "woff2"}
_SITE_ASSET_SUFFIXES = {"css", "exp3", "html", "jpg", "jpeg", "js", "json", "jsonl", "m4a", "moc3", "mjs", "motion3",
                        "physics3", "png", "pose3", "prefab", "svg", "txt", "webp"}
_SONG_FILES = {"songs/index.html", "songs/catalog.js", "songs/expectation.js", "songs/ranking.js", "songs/pareto.js",
               "songs/songs.js", "songs/text.js", "songs/replay-panel.js", "songs/replay-worker.js", "songs/replay-preset.js"}
_PLAYER_BUNDLES = {"ournotes-player.element.min.js", "ournotes-player.story.element.min.js", "ournotes-player.live2d.element.min.js"}
_MIME = {"json": "application/json", "onnx": "application/octet-stream", "bin": "application/octet-stream",
         "js": "text/javascript", "mjs": "text/javascript", "wasm": "application/wasm",
         "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
_SITE_MIME = {"css": {"text/css"}, "exp3": {"application/octet-stream"}, "html": {"text/html"},
              "ico": {"image/x-icon", "image/vnd.microsoft.icon"}, "jpg": {"image/jpeg"}, "jpeg": {"image/jpeg"},
              "js": {"text/javascript", "application/javascript"}, "json": {"application/json"}, "jsonl": {"application/json"},
              "m4a": {"audio/mp4", "audio/aac"}, "map": {"application/json"}, "moc3": {"application/octet-stream"},
              "mjs": {"text/javascript", "application/javascript"}, "motion3": {"application/octet-stream"},
              "physics3": {"application/json"}, "png": {"image/png"}, "pose3": {"application/json"},
              "prefab": {"application/json"}, "svg": {"image/svg+xml"}, "txt": {"text/plain"},
              "webp": {"image/webp"}, "woff": {"font/woff"}, "woff2": {"font/woff2"}, "ttf": {"font/ttf"},
              "wasm": {"application/wasm"}}
_URL_BYTES = re.compile(rb"(?i)(?:[a-z][a-z0-9+.-]*://|(?<![:\w])//[a-z0-9.-]+(?:[/:?#]|$))")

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
    if _URL_BYTES.search(data):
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
            for table, sha in tables.items():
                if not isinstance(table, str) or not table.startswith("Master"):
                    raise CompanionError("Invalid gallery catalog table")
                checked_hash(sha)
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
                if not isinstance(step, dict) or "box" not in step or "size" not in step or "filter" not in step:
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
        raw = self.take(path, size=stored)
        compression = match[3]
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
        if match[2] in {"css", "html", "js", "json", "mjs", "physics3", "pose3", "prefab", "svg", "txt"}:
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
        return output

    @staticmethod
    def _story_runtime_contract(common, languages):
        story = _object(parse_json(common["story.json"], "story.json"), "story.json")
        _object(story, "story.json", ("advId", "episode", "scene", "ui", "models", "audio", "frames",
                                      "effects", "postEffects", "stills", "talkWindows", "chat", "videos"))
        adv_id = story.get("advId")
        if type(adv_id) is not int or adv_id < 1:
            raise CompanionError("story.json has an invalid advId")
        for key in ("episode", "scene", "ui"):
            logical = story[key]
            if not isinstance(logical, str) or logical not in common:
                raise CompanionError(f"story.json references a missing {key} logical file")

        episode = _object(parse_json(common["episode.json"], "episode.json"), "episode.json")
        _object(episode, "episode.json", ("advId", "asset", "commandCount", "commands", "text", "sounds",
                                           "cuesheets", "videos", "resources", "master", "title"))
        if episode.get("advId") != adv_id:
            raise CompanionError("episode.json identity differs from story.json")
        scene = _object(parse_json(common["scene.json"], "scene.json"), "scene.json")
        settings = _object(scene.get("settings"), "scene.settings")
        _object(settings, "scene.settings", ("playerSettings", "masterIdSettings"))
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

        ui = _object(parse_json(common["ui/ui.json"], "ui/ui.json"), "ui/ui.json")
        ui_nodes = ui.get("nodes")
        if not isinstance(ui_nodes, list):
            raise CompanionError("ui.json nodes must be an array")
        paths = {node.get("path") for node in ui_nodes if isinstance(node, dict)}
        if "UIAdvWidget/FrontCanvas" not in paths or "UIAdvWidget/AdvLetterBoxCanvas" not in paths:
            raise CompanionError("ui.json lacks the required ADV canvases")

        for locale, files in languages.items():
            fonts = _object(parse_json(files["ui/fonts.json"], f"{locale} ui/fonts.json"), f"{locale} ui/fonts.json")
            _object(fonts, f"{locale} ui/fonts.json", ("format", "language", "source", "fonts", "textures",
                                                          "materials", "materialKeywords", "texts", "coverage"))
            if fonts.get("language") != locale or fonts.get("format") != "ournotes.story-fonts/1":
                raise CompanionError(f"{locale} ui/fonts.json identity is invalid")
            language = _object(parse_json(files["ui/languages.json"], f"{locale} ui/languages.json"),
                               f"{locale} ui/languages.json")
            _object(language, f"{locale} ui/languages.json", ("format", "language", "mode", "field", "lineSpacing", "fonts", "roles"))
            if language.get("language") != locale or language.get("format") != "ournotes.story-language/1":
                raise CompanionError(f"{locale} ui/languages.json identity is invalid")
            if type(language.get("mode")) is not int or language["mode"] not in range(5):
                raise CompanionError(f"{locale} ui/languages.json mode is invalid")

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
        site_names = {name for name in self.names
                      if (name.startswith(prefix) if prefix else not name.startswith("jp/"))}
        for row in models_index["models"]:
            _object(row, "model index entry", ("id", "manifest", "key", "files", "bytes"), exact=True)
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
            if set(model_doc) - {"format", "id", "key", "files", "model"}:
                raise CompanionError("Unknown model manifest fields")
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
            textures = model_config.get("textures")
            required_files = [model_config.get("moc3"), model_config.get("prefab"), model_config.get("shaders"),
                              *(textures if isinstance(textures, list) else [])]
            if not isinstance(textures, list) or any(not isinstance(path, str) or path not in files for path in required_files):
                raise CompanionError("model.json references a missing logical file")
            model_paths.add(rel)
            model_ids[model_id] = rel

        actual_model_manifests = {name[len(prefix):] for name in site_names
                                  if _MODEL_MANIFEST.fullmatch(name[len(prefix):])}
        if actual_model_manifests != model_paths:
            raise CompanionError("Model manifests are missing, unindexed, or orphaned")

        indexed_stories, story_count = set(), 0
        for row in stories_index["stories"]:
            _object(row, "story index entry", ("id", "advId", "manifest"), exact=True)
            rel = path_name(row["manifest"])
            if not _STORY_MANIFEST.fullmatch(rel) or rel in indexed_stories:
                raise CompanionError("Invalid or duplicate story manifest path")
            parts = rel.split("/")
            adv_text = parts[-1][:-5]
            if row["id"] != adv_text or type(row["advId"]) is not int or str(row["advId"]) != adv_text:
                raise CompanionError("Story index identity differs from manifest path")
            manifest = self.document(prefix + rel)
            _object(manifest, "story manifest", ("format", "advId", "root", "story", "files", "languages"))
            if set(manifest) - {"format", "advId", "root", "story", "files", "languages", "models", "regions", "audio", "audioFormat", "fonts", "requires", "host"}:
                raise CompanionError("Unknown story manifest fields")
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
            if set(_STORY_REQUIRED_LOCALES) - set(languages):
                raise CompanionError("Story manifest is missing a required language group")
            runtime_languages = {}
            for locale, group in languages.items():
                if not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", locale):
                    raise CompanionError("Invalid story locale")
                _object(group, "story language group", ("files",))
                language_files = self._site_manifest_files({"files": group["files"]}, used_assets, "story language", prefix)
                if locale in _STORY_REQUIRED_LOCALES and set(_STORY_LANGUAGE_FILES) - set(language_files):
                    raise CompanionError("Story language is missing required UI logical files")
                if locale in _STORY_REQUIRED_LOCALES:
                    runtime_languages[locale] = language_files
            self._story_runtime_contract(story_files, runtime_languages)
            models = _object(manifest.get("models", {}), "story model references")
            for model_id, model_path in models.items():
                if not isinstance(model_id, str) or model_ids.get(model_id) != model_path:
                    raise CompanionError("Story model reference does not resolve through models.json")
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


def _verify(read, names):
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
    return dict(sorted(closure.hashes.items())), metadata


def verify(root):
    names = inventory(root)
    result = _verify(lambda name: read_file(root, name), names)
    if inventory(root) != names:
        raise CompanionError("Companion inventory changed while validating")
    return result


def blob_key(sha):
    return f"store/companions/{checked_hash(sha)[:2]}/{sha}"


def load(store, sha):
    checked_hash(sha)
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


def stage(store, root, previous=None):
    files, metadata = verify(root)
    if previous is not None:
        _, prior = restore(store, checked_hash(previous))
        if (not set(prior["game_ui"]) <= set(metadata["game_ui"])
                or any(prior["counts"].get(family) and not metadata["counts"].get(family)
                       for family in ("recognition", "story_site", "songs", "slidepuzzle"))):
            raise CompanionError("Missing previously included companion family or region")
    for name, sha in files.items():
        data = read_file(root, name)
        if digest(data) != sha:
            raise Conflict("Companion file changed during staging")
        _immutable(store, blob_key(sha), data)
    if inventory(root) != set(files):
        raise Conflict("Companion inventory changed during staging")
    index = encode(dict(format=FORMAT, files=files, metadata=metadata))
    revision = digest(index)
    _immutable(store, version_key(revision, "companions"), index)
    return revision


def restore(store, revision):
    revision = checked_hash(revision)
    item = store.read(version_key(revision, "companions"))
    if not item or digest(item[0]) != revision:
        raise CompanionError("Missing or damaged companions revision")
    index = _object(parse_json(item[0]), "companions index", ("format", "files", "metadata"), exact=True)
    if index["format"] != FORMAT:
        raise CompanionError("Unknown companions publication format")
    files = _object(index["files"], "companions SHA map")
    for name, sha in files.items():
        allowed_name(name)
        checked_hash(sha)
    actual, metadata = _verify(lambda name: load(store, files[name]), files)
    if actual != files or metadata != index["metadata"]:
        raise CompanionError("Companion snapshot metadata or closure differs")
    return actual, metadata
