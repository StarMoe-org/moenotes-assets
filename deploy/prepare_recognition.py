"""Build a complete ``moenotes.recognition-bundle/2`` companion closure from local inputs.

All card metadata comes from a local MasterData checkout, all card thumbnails come from
the local moenotes-assets store (``published/assets/current.json``), and the pinned ONNX
models / ONNX Runtime Web files come from their reviewed upstream releases. No legacy
``assets.bdon.moe`` / ``metadata.bdon.moe`` / ``storage.bdon.moe`` endpoint is used.

The ten pinned files are verified byte-for-byte against
``updater.companions.RECOGNITION_PINS``; every other input is checked the same way and
the finished directory must pass ``updater.companions.verify()`` before it is published.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import io
import json
import math
import os
import re
import stat
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from updater import companions

SPEC_PATH = Path(__file__).with_name("recognition-runtime.json")
SPEC_FORMAT = "moenotes.recognition-runtime/2"
RECIPE = "moenotes.recognition-gallery/2"
BUNDLE_FORMAT = "moenotes.recognition-bundle/2"
GALLERY_FORMAT = "moenotes.embedding-gallery/1"
MODELS_FORMAT = "moenotes.recognition-models/1"
POINTER = "recognition/current.json"
POINTER_FORMAT = "moenotes.recognition-pointer/1"
TYPES = {"json": "application/json", "js": "text/javascript; charset=utf-8",
         "mjs": "text/javascript; charset=utf-8", "wasm": "application/wasm",
         "onnx": "application/octet-stream", "bin": "application/octet-stream",
         "webp": "image/webp", "png": "image/png"}
ASSET_REGIONS = {"hk-tw-mo": "tw/zh-Hans", "en": "en/en", "kr": "kr/ko", "jp": "jp/ja"}
PUBLIC_REGIONS = {"hk-tw-mo": "zh-Hans", "en": "en/en", "kr": "kr/ko", "jp": "jp/ja"}
_PUBLIC_ASSET_PREFIXES = {ASSET_REGIONS[region]: PUBLIC_REGIONS[region] for region in ASSET_REGIONS}
REGION_LANGUAGE = {"hk-tw-mo": "zh-cn", "en": "en-us", "kr": "ko-kr", "jp": "ja-jp"}
DEFAULT_REGIONS = ("hk-tw-mo", "en", "kr", "jp")
KINDS = {"member": {"table": "MasterMemberCard", "directory": "MemberCard", "label": "member_thumbnail",
                    "file": "square.webp", "levels": "MasterMemberCardLevel", "limits": "MasterMemberCardLevelLimit"},
         "snap": {"table": "MasterSupportCard", "directory": "SupportCard", "label": "snap_thumbnail",
                  "file": "snap_thumbnail.webp", "levels": "MasterSupportCardLevel", "limits": "MasterSupportCardRank"}}
GROWTH_TABLES = tuple(info[key] for info in KINDS.values() for key in ("levels", "limits"))
STAGES = ("encoders", "fields", "ranks")
RUNTIME_ROLES = ("glue", "module", "wasm")
HEX64 = re.compile(r"[a-f0-9]{64}")
WEIGHTS_RELEASE = "https://github.com/empty-sekai/ournotes-boxlens/releases/download/v0.2.0"
WEIGHTS_ZIP = "ournotes-boxlens-v0.2.0-weights.zip"
WEIGHTS_TOP = "ournotes-boxlens-v0.2.0-weights"
NPM_VERSION = "1.30.0"
NPM_METADATA = f"https://registry.npmjs.org/onnxruntime-web/{NPM_VERSION}"
NPM_TARBALL = f"https://registry.npmjs.org/onnxruntime-web/-/onnxruntime-web-{NPM_VERSION}.tgz"
NPM_MEMBERS = {"runtime/ort.wasm.min.js": "package/dist/ort.wasm.min.js",
               "runtime/ort-wasm-simd-threaded.mjs": "package/dist/ort-wasm-simd-threaded.mjs",
               "runtime/ort-wasm-simd-threaded.wasm": "package/dist/ort-wasm-simd-threaded.wasm"}
MODEL_NAMES = ("models/locator.onnx", "models/member-encoder.onnx", "models/snap-encoder.onnx",
               "models/member-fields.onnx", "models/snap-fields.onnx", "models/member-rank.onnx",
               "models/snap-rank.onnx")
RUNTIME_NAMES = ("runtime/ort.wasm.min.js", "runtime/ort-wasm-simd-threaded.mjs",
                 "runtime/ort-wasm-simd-threaded.wasm")
MEDIA_EXT = {"image/webp": "webp", "image/png": "png"}
DOWNLOAD_LIMIT = 256 << 20
REDIRECT_CODES = {301, 302, 303, 307, 308}
SCOPE = ("Gallery of reference embeddings for {member} Member and {snap} Snap cards: a card is identified when the cosine "
         "similarity of its artwork window to the nearest same-kind reference reaches the encoder's `similarity` and "
         "exceeds the second nearest by `margin`; otherwise it stays unknown. IDs are exact decimal strings. Files are "
         "relative to this manifest.")


class RecognitionError(RuntimeError):
    """A checked condition that stopped the build (the message is safe to print)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require(condition, message):
    if not condition:
        raise RecognitionError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- JSON helpers (identical to nnnotes recognition.py)
def js_numbers(value):
    if isinstance(value, float):
        require(math.isfinite(value), "non-finite number in a manifest")
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        return {key: js_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [js_numbers(item) for item in value]
    return value


def canonical(value):
    return json.dumps(js_numbers(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def document(value):
    return (json.dumps(js_numbers(value), ensure_ascii=False, indent=2) + "\n").encode()


def strict_json(raw, label):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f"{label}: duplicate JSON keys")
        return result

    def invalid(_):
        raise RecognitionError(f"{label}: non-finite JSON number")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    except RecognitionError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise RecognitionError(f"{label}: invalid JSON") from None


# ---------------------------------------------------------------- HTTP downloads
def fetch_bytes(url, *, token=None, timeout=300, limit=DOWNLOAD_LIMIT):
    headers = {"User-Agent": "moenotes-assets-recognition", "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
    for attempt in range(4):
        current = url
        try:
            for _ in range(6):
                host = (urllib.parse.urlsplit(current).hostname or "").lower()
                request_headers = dict(headers)
                if token and host in ("github.com", "api.github.com"):
                    request_headers["Authorization"] = f"Bearer {token}"
                request = urllib.request.Request(current, headers=request_headers)
                try:
                    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
                        expected_length = response.headers.get("Content-Length")
                        data = response.read(limit + 1)
                        require(len(data) <= limit, "downloaded file exceeds size limit")
                        if expected_length is not None and expected_length.isdigit() and int(expected_length) != len(data):
                            raise http.client.IncompleteRead(data, max(0, int(expected_length) - len(data)))
                        return data
                except urllib.error.HTTPError as error:
                    if error.code in REDIRECT_CODES:
                        location = error.headers.get("Location")
                        require(bool(location), f"HTTP {error.code} without Location: {current}")
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                        break
                    raise RecognitionError(f"HTTP {error.code}: {current}") from None
            else:
                raise RecognitionError(f"too many redirects: {url}")
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as error:
            if attempt == 3:
                raise RecognitionError(f"transport failed ({type(error).__name__}): {url}") from None
        time.sleep(1 + 2 * attempt)
    raise RecognitionError(f"unreachable: {url}")


def download_cached(url, target, expected_sha256=None, *, token=None, limit=DOWNLOAD_LIMIT, validate=None):
    target = Path(target)

    def acceptable(data):
        if len(data) > limit:
            return False
        if expected_sha256 is not None and digest(data) != expected_sha256:
            return False
        return validate is None or validate(data)

    if target.is_file() and not target.is_symlink():
        data = target.read_bytes()
        if acceptable(data):
            return target
    if expected_sha256 is not None:
        require(isinstance(expected_sha256, str) and HEX64.fullmatch(expected_sha256), "Invalid expected SHA-256")
    target.parent.mkdir(parents=True, exist_ok=True)
    require(not target.parent.is_symlink() and not target.is_symlink(), "Cache path contains a symlink")
    data = None
    for attempt in range(4):
        candidate = fetch_bytes(url, token=token, limit=limit)
        if acceptable(candidate):
            data = candidate
            break
        if attempt < 3:
            time.sleep(2 + 2 * attempt)
    require(data is not None, f"{target.name}: SHA-256 or integrity differs from its published checksum")
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    return target


# ---------------------------------------------------------------- runtime spec / pins
def _number(value, what, low=None, high=None, integer=False):
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    ok = ok and (not integer or type(value) is int) and (low is None or value >= low) and (high is None or value <= high)
    require(ok, f"recognition-runtime.json: {what} is invalid")
    return value


def _pair(value, what, low=None, integer=False):
    require(isinstance(value, list) and len(value) == 2, f"recognition-runtime.json: {what} is invalid")
    return [_number(item, what, low, integer=integer) for item in value]


def _check_pipeline(spec):
    files = spec["files"]
    used = []

    def model(stage, what):
        name = stage.get("model")
        require(name in files and files[name]["ext"] == "onnx", f"recognition-runtime.json: {what} model is not pinned")
        used.append(name)

    runtime = spec.get("runtime")
    require(isinstance(runtime, dict) and set(runtime) == set(RUNTIME_ROLES)
            and all(runtime[r] in files for r in RUNTIME_ROLES),
            "recognition-runtime.json: runtime names its glue, module and wasm files")
    used.extend(runtime.values())
    pipeline = spec.get("pipeline")
    require(isinstance(pipeline, dict) and set(pipeline) == {"tiles", "locator", *STAGES},
            "recognition-runtime.json: pipeline has tiles, locator, encoders, fields and ranks")
    require(isinstance(pipeline["tiles"], dict) and set(pipeline["tiles"]) == set(KINDS),
            "recognition-runtime.json: tiles per kind")
    for kind, size in pipeline["tiles"].items():
        _pair(size, f"tiles.{kind}", 1)
    locator = pipeline["locator"]
    require(isinstance(locator, dict), "recognition-runtime.json: locator")
    model(locator, "locator")
    require(locator.get("classes") == list(KINDS), "recognition-runtime.json: locator classes are the card kinds in order")
    for key in ("longEdge", "multiple", "stride", "maxPeaks", "maxDetections"):
        _number(locator.get(key), f"locator.{key}", 1, integer=True)
    _number(locator.get("pad"), "locator.pad", 0, 255, integer=True)
    for key in ("threshold", "overlap", "minVisible"):
        _number(locator.get(key), f"locator.{key}", 0, 1)
    for stage in STAGES:
        require(isinstance(pipeline[stage], dict) and set(pipeline[stage]) == set(KINDS),
                f"recognition-runtime.json: {stage} per kind")
        for kind, item in pipeline[stage].items():
            require(isinstance(item, dict), f"recognition-runtime.json: {stage}.{kind}")
            what = f"{stage}.{kind}"
            model(item, what)
            _pair(item.get("input"), f"{what}.input", 1, integer=True)
            if stage == "encoders":
                require(set(item) == {"model", "input", "inset", "similarity", "margin"}, f"recognition-runtime.json: {what}")
                _number(item.get("inset"), f"{what}.inset", 0)
                _number(item.get("similarity"), f"{what}.similarity", -1, 1)
                _number(item.get("margin"), f"{what}.margin", 0, 2)
                continue
            required = {"model", "input", "classes", "edge", "confidence", "margin"}
            required |= {"left", "bottom", "width", "height"} if stage == "fields" else {"center", "size", "icon"}
            require(set(item) == required, f"recognition-runtime.json: {what}")
            _number(item.get("classes"), f"{what}.classes", 2, integer=True)
            _number(item.get("edge"), f"{what}.edge", 0)
            _number(item.get("confidence"), f"{what}.confidence", 0, 1)
            _number(item.get("margin"), f"{what}.margin", 0, 1)
            if stage == "fields":
                for key in ("left", "bottom"):
                    _number(item.get(key), f"{what}.{key}")
                for key in ("width", "height"):
                    _number(item.get(key), f"{what}.{key}", 1e-9)
            else:
                _pair(item.get("center"), f"{what}.center")
                _number(item.get("size"), f"{what}.size", 1)
                _pair(item.get("icon"), f"{what}.icon", 1)
    require(len(used) == len(set(used)) and set(used) == set(files),
            "recognition-runtime.json: every pinned file is used by exactly one runtime role or model")


def load_spec(path=None):
    path = Path(path) if path is not None else SPEC_PATH
    try:
        spec = strict_json(path.read_bytes(), path.name)
    except OSError:
        raise RecognitionError(f"Cannot read {path.name}") from None
    require(isinstance(spec, dict), "recognition-runtime.json: invalid document")
    require(spec.get("format") == SPEC_FORMAT, "recognition-runtime.json: unknown format")
    require(isinstance(spec.get("release"), str) and re.fullmatch(r"[A-Za-z0-9._-]+", spec["release"]),
            "recognition-runtime.json: invalid release tag")
    require(isinstance(spec.get("source"), str) and spec["source"].startswith("https://"),
            "recognition-runtime.json: source must be an HTTPS URL")
    files = spec.get("files")
    require(isinstance(files, dict) and files, "recognition-runtime.json: no files")
    for name, record in files.items():
        require(isinstance(name, str) and re.fullmatch(r"[a-z]+/[A-Za-z0-9._-]+", name)
                and isinstance(record, dict) and set(record) == {"sha256", "bytes", "ext"}
                and HEX64.fullmatch(str(record.get("sha256")))
                and type(record.get("bytes")) is int and record["bytes"] > 0
                and record.get("ext") in TYPES and name.endswith("." + record["ext"]),
                f"recognition-runtime.json: invalid record {name}")
    _check_pipeline(spec)
    galleries = spec.get("galleries")
    require(isinstance(galleries, dict) and set(galleries) == {"gallery"}
            and isinstance(galleries["gallery"], dict)
            and galleries["gallery"].get("builder") == "encoder-embed/1"
            and isinstance(galleries["gallery"].get("requirements"), list)
            and all(isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+", item)
                    for item in galleries["gallery"]["requirements"]),
            "recognition-runtime.json: unsupported gallery builder or requirements")
    require(set(files) == set(companions.RECOGNITION_PINS),
            "Recognition pin set differs from updater.companions.RECOGNITION_PINS")
    for name, record in files.items():
        expected = companions.RECOGNITION_PINS[name]
        require((record["sha256"], record["bytes"], record["ext"]) == expected,
                f"{name}: pin differs from updater.companions.RECOGNITION_PINS")
    return spec


def _installed_version(name):
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def check_requirements(spec, installed=()):
    wanted = [item for item in spec["galleries"]["gallery"]["requirements"]]
    lookup = dict(installed) if installed else None
    for item in wanted:
        name, _, version = item.partition("==")
        actual = lookup.get(name) if lookup is not None else _installed_version(name)
        require(actual == version, f"{name} {actual or 'missing'}; the recognition recipe pins {version}")


# ---------------------------------------------------------------- pinned file acquisition
def verify_pins(files):
    pins = companions.RECOGNITION_PINS
    require(set(files) == set(pins), "Recognition pinned file set differs from updater.companions.RECOGNITION_PINS")
    for name, (sha, size, ext) in pins.items():
        data = files[name]
        require(isinstance(data, (bytes, bytearray)), f"{name}: missing pinned file bytes")
        require(len(data) == size, f"{name}: byte count differs from RECOGNITION_PINS")
        require(digest(data) == sha, f"{name}: SHA-256 differs from RECOGNITION_PINS")
    return files


def _archive_name_safe(name):
    if not isinstance(name, str) or not name or name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    parts = name.rstrip("/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def fetch_models(cache_dir, token=None):
    cache_dir = Path(cache_dir)
    checksum_url = f"{WEIGHTS_RELEASE}/{WEIGHTS_ZIP}.sha256"
    raw_sum = fetch_bytes(checksum_url, token=token, limit=4096)
    try:
        match = re.match(rb"([0-9a-f]{64})\b", raw_sum)
    except Exception:
        match = None
    require(match is not None, f"{WEIGHTS_ZIP}.sha256 is malformed")
    expected = match[1].decode("ascii")
    archive = download_cached(f"{WEIGHTS_RELEASE}/{WEIGHTS_ZIP}", cache_dir / WEIGHTS_ZIP,
                              expected_sha256=expected, token=token)
    result = {}
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = {}
            for info in bundle.infolist():
                require(_archive_name_safe(info.filename), "Models ZIP contains an unsafe member path")
                mode = (info.external_attr >> 16) & 0o170000
                require(mode not in (stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO),
                        "Models ZIP contains a symlink or special file")
                members[info.filename] = info
            for logical in MODEL_NAMES:
                member = f"{WEIGHTS_TOP}/{logical}"
                require(member in members and not members[member].is_dir(), f"Models ZIP has no {member}")
                data = bundle.read(members[member])
                require(len(data) == members[member].file_size, f"{member}: ZIP member size differs")
                result[logical] = data
    except zipfile.BadZipFile:
        raise RecognitionError(f"{WEIGHTS_ZIP}: invalid ZIP archive") from None
    require(set(result) == set(MODEL_NAMES), "Models ZIP did not provide every pinned ONNX model")
    return result


def fetch_runtime(cache_dir, token=None):
    cache_dir = Path(cache_dir)
    metadata = strict_json(fetch_bytes(NPM_METADATA, token=token, limit=1 << 20), "onnxruntime-web registry metadata")
    require(isinstance(metadata, dict) and metadata.get("name") == "onnxruntime-web"
            and metadata.get("version") == NPM_VERSION,
            f"npm registry did not describe onnxruntime-web@{NPM_VERSION}")
    dist = metadata.get("dist")
    require(isinstance(dist, dict) and dist.get("tarball") == NPM_TARBALL, "npm tarball URL differs")
    integrity = dist.get("integrity")
    require(isinstance(integrity, str) and integrity.startswith("sha512-"), "npm tarball has no sha512 integrity")
    try:
        expected_digest = base64.b64decode(integrity.split("-", 1)[1], validate=True)
    except Exception:
        raise RecognitionError("npm tarball has malformed sha512 integrity") from None
    require(len(expected_digest) == 64, "npm tarball has malformed sha512 integrity")

    def verify_integrity(data):
        return hashlib.sha512(data).digest() == expected_digest

    archive = download_cached(NPM_TARBALL, cache_dir / f"onnxruntime-web-{NPM_VERSION}.tgz",
                              token=token, validate=verify_integrity)
    result = {}
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            members = {}
            for member in bundle.getmembers():
                require(_archive_name_safe(member.name), "npm tarball contains an unsafe member path")
                require(member.isfile() or member.isdir(), "npm tarball contains a non-regular member or symlink")
                require(not member.issym() and not member.islnk() and not member.isdev(),
                        "npm tarball contains a symlink, link or device")
                members[member.name] = member
            for logical, member_name in NPM_MEMBERS.items():
                require(member_name in members and members[member_name].isfile(),
                        f"onnxruntime-web@{NPM_VERSION} has no {member_name}")
                member = members[member_name]
                handle = bundle.extractfile(member)
                require(handle is not None, f"{member_name}: unreadable npm member")
                data = handle.read(member.size + 1)
                require(len(data) == member.size, f"{member_name}: npm member size differs")
                result[logical] = data
    except (OSError, tarfile.TarError):
        raise RecognitionError(f"onnxruntime-web-{NPM_VERSION}.tgz: invalid tar.gz archive") from None
    require(set(result) == set(RUNTIME_NAMES), "npm tarball did not provide every pinned runtime file")
    return result


def fetch_pinned_files(spec, cache_dir, token=None):
    files = {}
    files.update(fetch_models(cache_dir, token))
    files.update(fetch_runtime(cache_dir, token))
    verify_pins(files)
    return files


# ---------------------------------------------------------------- the local card catalog
def decimal(value, what):
    require(type(value) is int and value >= 1, f"{what}: not a positive integer")
    return str(value)


def identity(kind, row):
    characters = [row.get("_characterID")] if kind == "member" else row.get("_characterIDs")
    require(isinstance(characters, list) and characters, f"{kind} {row.get('_id')}: character IDs missing")
    for field in ("_rarity", "_cardType"):
        require(type(row.get(field)) is int, f"{kind} {row.get('_id')}: {field}")
    return {"assetId": decimal(row.get("_assetID"), f"{kind} {row.get('_id')} asset"),
            "characterIds": [decimal(c, f"{kind} {row.get('_id')} character") for c in characters],
            "rarity": row["_rarity"], "cardType": row["_cardType"]}


def integer_field(row, field, what):
    value = row.get(field)
    require(type(value) is int, f"{what}: {field}")
    return value


def level_limit(kind, row, growth):
    what = f"{kind} {row.get('_id')}"
    group = integer_field(row, "_memberCardLevelGroup" if kind == "member" else "_supportCardLevelGroup", what)
    curve = max((integer_field(r, "_level", what) for r in growth[KINDS[kind]["levels"]]
                 if integer_field(r, "_group", what) == group), default=0)
    require(curve >= 1, f"{what}: no level curve")
    if kind == "member":
        rarity = row["_rarity"]
        limits = [integer_field(r, "_limitLevel", what) for r in growth[KINDS[kind]["limits"]]
                  if r.get("_rarity") == rarity]
    else:
        rank_group = integer_field(row, "_supportCardRankGroup", what)
        limits = [integer_field(r, "_limitLevel", what) for r in growth[KINDS[kind]["limits"]]
                  if r.get("_group") == rank_group]
    return min(max(limits), curve) if limits else curve


def _parse_master_table(raw, label):
    document_value = strict_json(raw, label)
    require(isinstance(document_value, dict) and isinstance(document_value.get("_allData"), list),
            f"{label}: no _allData")
    return document_value["_allData"]


def _repo_data_path(entry, slug):
    value = entry.get("data_path") or entry.get("snapshot_path") or slug
    require(isinstance(value, str) and value and not value.startswith("/") and "\\" not in value
            and all(part not in ("", ".", "..") for part in value.split("/")),
            f"{slug}: unsafe MasterData data_path")
    return value


def _region_source(region, version, tables, raw_tables):
    rows, growth = {}, {}
    for kind, info in KINDS.items():
        card_rows = raw_tables.pop(info["table"])
        rows[kind] = {decimal(row.get("_id"), f"{region} {kind} id"): row for row in card_rows}
        require(len(rows[kind]) == len(card_rows), f"{region}: duplicate {kind} card id")
    growth.update(raw_tables)
    return {"region": region, "masterVersion": version, "tables": tables, "rows": rows, "growth": growth}


def master_sources(root, regions):
    """Read every region's card/growth tables from a local MasterData checkout."""
    root = Path(root).absolute()
    require(root.is_dir() and not root.is_symlink(), "MasterData root is missing or a symlink")
    require(all(((region in ASSET_REGIONS) for region in regions)) and len(set(regions)) == len(regions),
            "Invalid recognition region list")
    names = [info["table"] for info in KINDS.values()] + list(GROWTH_TABLES)
    sources = []
    repository = root / "current_version.json"
    index_path = root / "index.json"
    if repository.is_file() and not repository.is_symlink():
        index = strict_json(repository.read_bytes(), "current_version.json")
        require(type(index.get("schema_version")) is int and index["schema_version"] == 1
                and isinstance(index.get("regions"), dict), "Invalid MasterData current_version.json")
        resolved_root = root.resolve()
        for region in regions:
            slug = region
            entry = index["regions"].get(slug)
            require(isinstance(entry, dict), f"MasterData has no region {slug}")
            data_path = _repo_data_path(entry, slug)
            folder = root.joinpath(*data_path.split("/"))
            require(not folder.is_symlink() and folder.is_dir() and folder.resolve().is_relative_to(resolved_root),
                    f"{slug}: invalid MasterData directory")
            manifest_path = folder / "MasterManifest.json"
            require(manifest_path.is_file() and not manifest_path.is_symlink(), f"{slug}: missing MasterManifest.json")
            manifest_raw = manifest_path.read_bytes()
            expected_manifest = entry.get("manifest_sha256")
            require(isinstance(expected_manifest, str) and HEX64.fullmatch(expected_manifest)
                    and digest(manifest_raw) == expected_manifest, f"{slug}: MasterManifest.json SHA-256 differs")
            manifest = strict_json(manifest_raw, f"{slug} MasterManifest.json")
            version = entry.get("version")
            require(isinstance(version, str) and version, f"{slug}: missing master version")
            if "version" in manifest:
                require(manifest["version"] == version, f"{slug}: MasterManifest version differs from index")
            tables, raw_tables = {}, {}
            for table in names:
                path = folder / f"{table}.json"
                require(path.is_file() and not path.is_symlink(), f"{slug}: missing {table}.json")
                raw = path.read_bytes()
                tables[table] = {"sha256": digest(raw), "bytes": len(raw)}
                raw_tables[table] = _parse_master_table(raw, f"{slug} {table}.json")
            sources.append(_region_source(region, version, tables, raw_tables))
    elif index_path.is_file() and not index_path.is_symlink():
        index = strict_json(index_path.read_bytes(), "index.json")
        require(type(index.get("schema_version")) is int and index["schema_version"] == 1
                and isinstance(index.get("regions"), dict), "Invalid MasterData index.json")
        for region in regions:
            slug = region
            entry = index["regions"].get(slug)
            require(isinstance(entry, dict), f"MasterData has no region {slug}")
            require(isinstance(entry.get("path"), str) and re.fullmatch(r"/([a-z]+/)?master/", entry["path"]),
                    f"{slug}: unexpected master path")
            version = (entry.get("entry") or {}).get("version")
            require(isinstance(version, str) and version, f"{slug}: missing master version")
            expected_files = entry.get("files")
            require(isinstance(expected_files, dict), f"{slug}: index.json lists no decoded tables")
            tables, raw_tables = {}, {}
            for table in names:
                name = f"{table}.json"
                expected = expected_files.get(name)
                require(isinstance(expected, str) and HEX64.fullmatch(expected),
                        f"{slug}: index.json lists no {name}")
                path = root / region / "master" / name
                require(path.is_file() and not path.is_symlink(), f"{slug}: missing {name}")
                raw = path.read_bytes()
                require(digest(raw) == expected, f"{slug} {name}: SHA-256 differs from index.json")
                tables[table] = {"sha256": digest(raw), "bytes": len(raw)}
                raw_tables[table] = _parse_master_table(raw, f"{slug} {name}")
            sources.append(_region_source(region, version, tables, raw_tables))
    else:
        raise RecognitionError("MasterData root has neither current_version.json nor index.json")
    return sources


def catalog(sources):
    """The union of every region's cards; identity and level limit come from the first region."""
    cards, warnings = [], []
    for kind in KINDS:
        ids = sorted({card_id for source in sources for card_id in source["rows"][kind]}, key=int)
        for card_id in ids:
            present = [source for source in sources if card_id in source["rows"][kind]]
            row = present[0]["rows"][kind][card_id]
            first = identity(kind, row)
            matching = [source["region"] for source in present
                        if identity(kind, source["rows"][kind][card_id]) == first]
            differing = [source["region"] for source in present if source["region"] not in matching]
            if differing:
                warnings.append(f"{kind}:{card_id}: identity in {', '.join(differing)} differs from {present[0]['region']}")
            cards.append({"kind": kind, "id": card_id, "identity": first, "regions": matching,
                          "source": present[0]["region"],
                          "levelLimit": level_limit(kind, row, present[0]["growth"])})
    require(cards, "the catalog is empty")
    for kind in KINDS:
        require(any(card["kind"] == kind for card in cards), f"the catalog has no {kind} cards")
    return cards, warnings


# ---------------------------------------------------------------- local store artwork
def load_asset_publication(store_root):
    root = Path(store_root).absolute()
    require(root.is_dir() and not root.is_symlink(), "Local store directory is missing or a symlink")
    pointer_path = root / "published" / "assets" / "current.json"
    require(pointer_path.is_file() and not pointer_path.is_symlink(), "Local store has no published assets pointer")
    pointer = strict_json(pointer_path.read_bytes(), "published/assets/current.json")
    revision = pointer.get("revision")
    require(isinstance(revision, str) and HEX64.fullmatch(revision), "Local assets pointer is invalid")
    version_path = root / "published" / "assets" / "versions" / f"{revision}.json"
    require(version_path.is_file() and not version_path.is_symlink(), "Local store has no assets publication version")
    raw = version_path.read_bytes()
    require(digest(raw) == revision, "Local assets publication digest mismatch")
    document_value = strict_json(raw, f"published/assets/versions/{revision}.json")
    require(document_value.get("format") == "moenotes.assets/1"
            and isinstance(document_value.get("languages"), dict), "Unknown local assets publication format")
    return document_value["languages"]


def _art_plan(cards, assets_languages, store_root):
    """Read every card's WebP thumbnail from the local store and verify its SHA-256."""
    root = Path(store_root).absolute()
    resolved = []
    for card in cards:
        info = KINDS[card["kind"]]
        label = f"{card['kind']}:{card['id']}"
        language = REGION_LANGUAGE[card["source"]]
        scope = assets_languages.get(language)
        require(isinstance(scope, dict) and isinstance(scope.get("entries"), dict),
                f"{label}: local assets publication has no language {language}")
        asset_id = card["identity"]["assetId"]
        key = f"{info['directory']}/{asset_id}/{info['label']}"
        entry = scope["entries"].get(key)
        require(isinstance(entry, dict) and isinstance(entry.get("files"), dict),
                f"{label}: local assets lack {key}")
        ref = entry["files"].get(info["file"])
        require(isinstance(ref, dict) and set(ref) == {"sha256", "bytes", "media_type"},
                f"{label}: local assets lack {key}/{info['file']}")
        sha, size, media = ref.get("sha256"), ref.get("bytes"), ref.get("media_type")
        require(isinstance(sha, str) and HEX64.fullmatch(sha), f"{label}: invalid thumbnail SHA-256")
        require(type(size) is int and size > 0, f"{label}: invalid thumbnail byte count")
        require(media in MEDIA_EXT, f"{label}: unsupported thumbnail media type")
        rel_path = f"store/{sha[:2]}/{sha}.{MEDIA_EXT[media]}"
        art = {"assetPath": f"{ASSET_REGIONS[card['source']]}/{info['directory']}/{asset_id}/{info['label']}/{info['file']}",
               "bytes": size, "sha256": sha, "width": None, "height": None}
        resolved.append((art, rel_path, label))
    return resolved


def _require_production_complete(root, plan):
    if os.environ.get("MOENOTES_LAZY_STORE") != "1":
        return
    planned = os.environ.get("MOENOTES_ART_LANGUAGES")
    require(planned and planned == os.environ.get("MOENOTES_ART_READY"),
            "Artwork production pending; complete selected language updates before recognition")
    prior = root / "tmp" / ".prior-art.txt"
    require(prior.is_file(), "Missing pre-production artwork inventory")
    historical = set(prior.read_text(encoding="utf-8").splitlines())
    for _, path, label in plan:
        require((root / path).is_file() or path in historical,
                f"{label}: newly produced artwork is missing; refusing remote recovery")


def _public_art_path(art):
    asset_path = art.get("assetPath") if isinstance(art, dict) else None
    if not isinstance(asset_path, str):
        return None
    for source_prefix, public_prefix in _PUBLIC_ASSET_PREFIXES.items():
        if asset_path.startswith(source_prefix + "/"):
            return public_prefix + asset_path[len(source_prefix):]
    return None


def resolve_art(cards, assets_languages, store_root):
    from deploy.store_cache import ensure_blobs
    root = Path(store_root).absolute()
    plan = _art_plan(cards, assets_languages, store_root)
    _require_production_complete(root, plan)
    public_urls = {}
    for art, rel_path, _ in plan:
        public = _public_art_path(art)
        if public is not None:
            public_urls[rel_path] = public
    ensure_blobs(root, (path for _, path, _ in plan), "recognition-encoder", public_urls=public_urls)
    resolved = []
    for art, rel_path, label in plan:
        size, sha = art["bytes"], art["sha256"]
        blob = root.joinpath(*rel_path.split("/"))
        require(blob.is_file() and not blob.is_symlink() and blob.resolve().is_relative_to(root.resolve()),
                f"{label}: local store is missing {rel_path}")
        data = blob.read_bytes()
        require(len(data) == size, f"{label}: local store blob byte count differs from the assets publication")
        require(digest(data) == sha, f"{label}: local store blob SHA-256 differs from the assets publication")
        resolved.append((art, data))
    return resolved


# ---------------------------------------------------------------- reference embeddings (same logic as nnnotes)
def art_window(spec, kind):
    width, height = spec["pipeline"]["tiles"][kind]
    inset = spec["pipeline"]["encoders"][kind]["inset"]
    return width - 2 * inset, height - 2 * inset


def fit_box(width, height, size):
    live, wanted = width / height, size[0] / size[1]
    if live == wanted:
        crop_width, crop_height = width, height
    elif live >= wanted:
        crop_width, crop_height = wanted * height, height
    else:
        crop_width, crop_height = width, width / wanted
    left, top = (width - crop_width) * 0.5, (height - crop_height) * 0.5
    return [left, top, left + crop_width, top + crop_height]


def decode_artwork(raw, art):
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as image:
            require(art["width"] is None or image.size == (art["width"], art["height"]),
                    f"{art['assetPath']}: decoded size differs from the listing")
            rgb = image.convert("RGB")
    except RecognitionError:
        raise
    except (OSError, ValueError) as error:
        raise RecognitionError(f"{art['assetPath']}: invalid artwork image ({type(error).__name__})") from None
    art["width"], art["height"] = rgb.size
    return rgb


def reference_input(spec, kind, image):
    import numpy as np
    from PIL import Image
    height, width = spec["pipeline"]["encoders"][kind]["input"]
    window = tuple(round(v) for v in art_window(spec, kind))
    box = fit_box(image.width, image.height, window)
    if kind == "member":
        fitted = image.resize(window, Image.Resampling.LANCZOS, box=tuple(box))
        result = fitted.resize((width, height), Image.Resampling.BILINEAR)
        steps = [{"box": box, "size": list(window), "filter": "lanczos"},
                 {"size": [width, height], "filter": "bilinear"}]
    else:
        result = image.resize((width, height), Image.Resampling.BILINEAR, box=tuple(box))
        steps = [{"box": box, "size": [width, height], "filter": "bilinear"}]
    array = np.asarray(result, np.float32).transpose(2, 0, 1) / 255.
    return np.ascontiguousarray(array), steps


def run_encoder(model, batch):
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
    inputs, outputs = session.get_inputs(), session.get_outputs()
    require([i.name for i in inputs] == ["image"] and [o.name for o in outputs] == ["embedding"],
            f"{Path(model).name}: the encoder takes `image` and returns `embedding`")
    return session.run(["embedding"], {"image": batch})[0]


def build_encoder_gallery(spec, cards, images, models):
    import numpy as np
    out = {}
    for kind in KINDS:
        indices = [index for index, card in enumerate(cards) if card["kind"] == kind]
        pending = [index for index in indices if not isinstance(images[index], dict)]
        prepared = [reference_input(spec, kind, images[index]) for index in pending]
        inputs = [data for data, _ in prepared]
        steps = {index: step for index, (_, step) in zip(pending, prepared)}
        name = spec["pipeline"]["encoders"][kind]["model"]
        vectors_by_index = {}
        for start in range(0, len(pending), 32):
            batch = run_encoder(models[name], np.stack(inputs[start:start + 32]))
            vectors_by_index.update(zip(pending[start:start + 32], batch, strict=True))
        for index in indices:
            if index not in vectors_by_index:
                vectors_by_index[index] = np.frombuffer(base64.b64decode(images[index]["vector"]), dtype="<f4")
                steps[index] = images[index]["steps"]
        vectors = np.vstack([vectors_by_index[index] for index in indices]).astype("<f4")
        require(vectors.ndim == 2 and vectors.shape[0] == len(indices) and vectors.shape[1] >= 1,
                f"{kind} embeddings: shape")
        require(np.isfinite(vectors).all() and np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-3),
                f"{kind} embeddings are not unit vectors")
        out[kind] = {"cards": indices, "vectors": vectors, "steps": [steps[index] for index in indices], "model": name}
    return out


# ---------------------------------------------------------------- manifests / bundle
def runtime_records(spec):
    return {name: {"path": f"assets/{record['sha256']}.{record['ext']}", "sha256": record["sha256"],
                   "bytes": record["bytes"], "contentType": TYPES[record["ext"]]}
            for name, record in spec["files"].items()}


def file_reference(record):
    return {"file": record["path"].removeprefix("assets/"), "sha256": record["sha256"], "bytes": record["bytes"]}


def models_manifest(spec, pins):
    pipeline = spec["pipeline"]

    def stage(item):
        return {**item, "model": file_reference(pins[item["model"]])}

    return {"format": MODELS_FORMAT, "source": spec["source"],
            "runtime": {role: file_reference(pins[name]) for role, name in spec["runtime"].items()},
            "tiles": pipeline["tiles"], "locator": stage(pipeline["locator"]),
            **{name: {kind: stage(item) for kind, item in pipeline[name].items()} for name in STAGES}}


def inputs_identity(spec, cards, arts):
    return digest(canonical({
        "recipe": RECIPE, "files": {name: record["sha256"] for name, record in spec["files"].items()},
        "runtime": spec["runtime"], "pipeline": spec["pipeline"], "galleries": spec["galleries"],
        "cards": [{"kind": c["kind"], "id": c["id"], "identity": c["identity"], "regions": c["regions"],
                   "levelLimit": c["levelLimit"], "art": {"sha256": a["sha256"], "assetPath": a["assetPath"]}}
                  for c, a in zip(cards, arts)],
    }))


def pointer_document(sha, size):
    return (json.dumps({"format": POINTER_FORMAT, "bundle": {"sha256": sha, "bytes": size}}, indent=2) + "\n").encode()


def build_site(site, spec, sources, cards, arts, images, pinned, *, checkpoints=None):
    """Write the complete bundle into ``site`` and return summary metadata."""
    site = Path(site)
    assets_dir = site / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    pins = runtime_records(spec)
    for name, record in pins.items():
        raw = pinned[name]
        require(len(raw) == record["bytes"] and digest(raw) == record["sha256"],
                f"{name}: pinned bytes changed during build")
        (site / record["path"]).write_bytes(raw)
    models = {spec["pipeline"]["encoders"][kind]["model"]: site / pins[spec["pipeline"]["encoders"][kind]["model"]]["path"]
              for kind in KINDS}
    embeddings = build_encoder_gallery(spec, cards, images, models)
    builder = spec["galleries"]["gallery"]["builder"]
    files = {}

    def add(name, raw, ext):
        record = {"path": f"assets/{digest(raw)}.{ext}", "sha256": digest(raw), "bytes": len(raw),
                  "contentType": TYPES[ext]}
        files[name] = record
        (site / record["path"]).write_bytes(raw)
        return record

    records = [{"kind": c["kind"], "id": c["id"], "identity": c["identity"], "regions": c["regions"],
                "levelLimit": c["levelLimit"],
                "art": {"assetPath": a["assetPath"], "bytes": a["bytes"], "sha256": a["sha256"],
                        "width": a["width"], "height": a["height"]}}
               for c, a in zip(cards, arts)]
    sections = {}
    for kind, item in embeddings.items():
        for index, steps in zip(item["cards"], item["steps"]):
            records[index]["art"]["reference"] = steps
        if checkpoints is not None:
            for index, steps, vector in zip(item["cards"], item["steps"], item["vectors"], strict=True):
                checkpoints[index] = {"steps": steps, "vector": base64.b64encode(vector.astype("<f4").tobytes()).decode(),
                                      "width": arts[index]["width"], "height": arts[index]["height"]}
        record = add(f"gallery/{kind}.f32.bin", item["vectors"].tobytes(), "bin")
        sections[kind] = {"encoder": file_reference(pins[item["model"]]), "dimension": int(item["vectors"].shape[1]),
                          "cards": item["cards"],
                          "buffer": {**file_reference(record), "shape": list(item["vectors"].shape)}}
    counts = {kind: sum(c["kind"] == kind for c in cards) for kind in KINDS}
    gallery = js_numbers({
        "format": GALLERY_FORMAT, "source": spec["source"], "builder": builder,
        "catalog": [{"region": s["region"], "masterVersion": s["masterVersion"], "tables": s["tables"]} for s in sources],
        "cards": records, "embeddings": sections, "scope": SCOPE.format(**counts),
    })
    gallery["galleryId"] = digest(canonical(gallery))
    closure = {"gallery/manifest.json": add("gallery/manifest.json", document(gallery), "json")}
    closure.update({f"gallery/{kind}.f32.bin": files[f"gallery/{kind}.f32.bin"] for kind in embeddings})
    closure["models/manifest.json"] = add("models/manifest.json", document(models_manifest(spec, pins)), "json")
    closure.update(pins)
    inputs = inputs_identity(spec, cards, arts)
    bundle = {"format": BUNDLE_FORMAT, "inputsSha256": inputs, "previous": None,
              "entries": {"gallery": "gallery/manifest.json", "models": "models/manifest.json"},
              "counts": counts, "files": closure}
    bundle_record = add("bundle.json", document(bundle), "json")
    pointer = pointer_document(bundle_record["sha256"], bundle_record["bytes"])
    pointer_path = site / POINTER
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    pointer_path.write_bytes(pointer)
    return {"bundle_sha256": bundle_record["sha256"], "bundle_bytes": bundle_record["bytes"],
            "gallery_sha256": closure["gallery/manifest.json"]["sha256"],
            "models_sha256": closure["models/manifest.json"]["sha256"],
            "inputsSha256": inputs, "counts": counts}


def prepare(output, *, master_root, store_root, cache=None, regions=DEFAULT_REGIONS, token=None,
            spec_path=None, pinned=None):
    spec = load_spec(spec_path)
    check_requirements(spec)
    output = Path(output).absolute()
    require(not output.is_symlink() and not any(parent.is_symlink() for parent in output.parents),
            "Output path contains a symlink")
    require(output.parent.is_dir(), "Output parent directory must exist")
    require(not output.exists() or (output.is_dir() and not any(output.iterdir())),
            "Output must be an empty directory")
    token = token if token is not None else os.environ.get("GITHUB_TOKEN") or None
    if cache is None:
        with tempfile.TemporaryDirectory(prefix="recognition-cache-") as temp_name:
            return _run_prepare(output, master_root, store_root, Path(temp_name), regions, token, spec, pinned)
    cache_dir = Path(cache).absolute()
    require(not cache_dir.is_symlink() and not any(parent.is_symlink() for parent in cache_dir.parents),
            "Cache path contains a symlink")
    require(cache_dir.resolve() != output.resolve()
            and not cache_dir.resolve().is_relative_to(output.resolve())
            and not output.resolve().is_relative_to(cache_dir.resolve()),
            "Cache and output directories must not overlap")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return _run_prepare(output, master_root, store_root, cache_dir, regions, token, spec, pinned)


def _cached_embedding(path, key):
    try:
        record = json.loads(path.read_bytes())
        payload = record["payload"]
        if digest(canonical([key, payload])) != record["verified"]:
            return None
        return payload
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _verified_prior(root, fingerprint):
    try:
        record = json.loads((root / "state" / "recognition" / f"{fingerprint}.json").read_bytes())
        if record["inputs"] != fingerprint or digest(canonical(record["files"])) != record["verified"]:
            return False
        def version(name, rev):
            if not HEX64.fullmatch(rev):
                raise ValueError("invalid revision")
            raw = (root / "published" / name / "versions" / f"{rev}.json").read_bytes()
            if digest(raw) != rev:
                raise ValueError("invalid digest")
            return json.loads(raw)
        rev = json.loads((root / "published/root/current.json").read_bytes())["revision"]
        prior = version("root", rev)["collections"]["companions"]
        files = version("companions", prior)["files"]
        return POINTER in record["files"] and all(files.get(k) == v for k, v in record["files"].items())
    except (OSError, TypeError, KeyError, ValueError, AttributeError):
        return False


def _run_prepare(output, master_root, store_root, cache_dir, regions, token, spec, pinned):
    if pinned is None:
        pinned = fetch_pinned_files(spec, cache_dir, token)
    else:
        verify_pins(pinned)
    sources = master_sources(master_root, list(regions))
    cards, warnings = catalog(sources)
    languages = load_asset_publication(store_root)
    lazy = os.environ.get("MOENOTES_LAZY_STORE") == "1"
    if lazy:
        plan = _art_plan(cards, languages, store_root)
        _require_production_complete(Path(store_root), plan)
        fingerprint = digest(canonical({"recipe": RECIPE, "spec": spec, "cards": cards,
                                        "sources": [{k: row[k] for k in ("region", "masterVersion", "tables")} for row in sources],
                                        "art": [art for art, _, _ in plan]}))
        if os.environ.get("FORCE_PLAYER") != "true" and _verified_prior(Path(store_root), fingerprint):
            return {"reused": True, "inputs": fingerprint}
    rows = None
    if lazy:
        recipe = digest(canonical([RECIPE, spec]))
        keys = [digest(canonical([recipe, card["kind"], art["sha256"], art["bytes"]]))
                for card, (art, _, _) in zip(cards, plan)]
        paths = [Path(store_root) / "state" / "embedding" / f"{key}.json" for key in keys]
        cached = [_cached_embedding(path, key) if os.environ.get("FORCE_PLAYER") != "true" else None
                  for key, path in zip(keys, paths)]
        missing = [card for card, row in zip(cards, cached) if row is None]
        fresh = iter(resolve_art(missing, languages, store_root))
        arts, images, rows = [], [], {}
        for (art, _, _), row in zip(plan, cached):
            if row is None:
                art, raw = next(fresh)
                images.append(decode_artwork(raw, art))
            else:
                art.update(width=row["width"], height=row["height"])
                images.append(row)
            arts.append(art)
    else:
        resolved = resolve_art(cards, languages, store_root)
        arts = [art for art, _ in resolved]
        images = [decode_artwork(raw, art) for art, raw in resolved]
    with tempfile.TemporaryDirectory(prefix=".recognition-", dir=output.parent) as temp_name:
        site = Path(temp_name) / "site"
        site.mkdir()
        summary = build_site(site, spec, sources, cards, arts, images, pinned, checkpoints=rows)
        verify_pins(pinned)
        companions.verify(site)
        if output.exists():
            output.rmdir()
        os.replace(site, output)
    if lazy:
        for index, row in rows.items():
            if cached[index] is None:
                paths[index].parent.mkdir(parents=True, exist_ok=True)
                paths[index].write_bytes(canonical({"payload": row, "verified": digest(canonical([keys[index], row]))}))
        files = {f.relative_to(output).as_posix(): digest(f.read_bytes()) for f in output.rglob("*") if f.is_file()}
        checkpoint = Path(store_root) / "state" / "recognition" / f"{fingerprint}.json"
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        checkpoint.write_bytes(canonical({"inputs": fingerprint, "files": files, "verified": digest(canonical(files))}))
    return {"output": str(output), **summary, "files": len(companions.inventory(output)),
            "warnings": warnings}


def parse_regions(value):
    names = [name for name in re.split(r"[\s,]+", value.strip()) if name]
    require(bool(names), "Recognition region list is empty")
    require(len(set(names)) == len(names), "Recognition region list has duplicates")
    unknown = [name for name in names if name not in ASSET_REGIONS]
    require(not unknown, f"Recognition region list has unknown region(s): {', '.join(unknown)}")
    return tuple(names)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--master-root", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--regions", default=",".join(DEFAULT_REGIONS))
    args = parser.parse_args(argv)
    try:
        regions = parse_regions(args.regions)
        metadata = prepare(args.output, master_root=args.master_root, store_root=args.store,
                           cache=args.cache, regions=regions)
    except (RecognitionError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"Recognition prepare aborted: {error}", file=sys.stderr)
        return 2
    print(json.dumps(metadata, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
