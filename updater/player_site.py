"""Verify the format 2 indexes, manifests and shared assets of a local C# player site."""
import gzip
import json
import re

from .music_site import immutable
from .publication import IntegrityError, checked_hash, digest, encode, read_version, version_key
from .storage import Conflict, _reject_links, _validate_key


FORMAT = "moenotes.player/1"


def read_file(directory, name):
    _validate_key(name)
    path = directory / name
    _reject_links(path)
    if not path.is_file():
        raise IntegrityError(f"Missing player file: {name}")
    return path.read_bytes()


def verify(directory):
    hashes, counts = _verify(
        lambda name: read_file(directory, name),
        lambda name: (directory / name).exists(),
        directory=directory,
    )
    root = directory / "apk-data"
    if root.exists():
        _reject_links(root)
        actual = set()
        for path in root.rglob("*"):
            _reject_links(path)
            if path.is_file():
                actual.add(path.relative_to(directory).as_posix())
        expected = {name for name in hashes if name.startswith("apk-data/")}
        if actual != expected:
            raise IntegrityError("APK-derived data contains missing or unreferenced files")
    return hashes, counts


def blob_key(sha):
    return f"store/player/{checked_hash(sha)[:2]}/{sha}"


def load(store, sha):
    item = store.read(blob_key(sha))
    if not item or digest(item[0]) != sha:
        raise IntegrityError(f"Missing or damaged player object: {sha}")
    return item[0]


def stage(store, directory, previous=None):
    files, counts = verify(directory)
    if previous:
        prior = read_version(store, previous, "player", FORMAT)["counts"]
        for kind in ("charts", "models", "apk_data"):
            if prior.get(kind) and not counts.get(kind):
                raise IntegrityError(f"Missing previously included player {kind}")
    for name, sha in files.items():
        data = read_file(directory, name)
        if digest(data) != sha:
            raise Conflict(f"Player file changed during publication: {name}")
        immutable(store, blob_key(sha), data)
    index = encode(dict(format=FORMAT, files=files, counts=counts))
    revision = digest(index)
    immutable(store, version_key(revision, "player"), index)
    return revision


def validate_counts(counts):
    if not isinstance(counts, dict) or not set(counts) <= {"charts", "models", "apk_data"}:
        raise IntegrityError("Invalid player counts")
    for kind, value in counts.items():
        if type(value) is not int or value < 0:
            raise IntegrityError("Invalid player count")
    if not any(counts.values()):
        raise IntegrityError("No player charts, models, or APK-derived data")
    return counts


def restore(store, revision, *, verify_blobs=True):
    index = read_version(store, revision, "player", FORMAT)
    files = index.get("files")
    if not isinstance(files, dict):
        raise IntegrityError("Invalid player file map")
    counts = index.get("counts")
    if not verify_blobs:
        for name, sha in files.items():
            try:
                _validate_key(name)
            except ValueError as error:
                raise IntegrityError("Invalid player file path") from error
            checked_hash(sha)
        validate_counts(counts)
        return files, counts

    def read(name):
        if name not in files:
            raise IntegrityError(f"Missing player file: {name}")
        return load(store, files[name])

    hashes, verified_counts = _verify(read, files.__contains__)
    if hashes != files or verified_counts != counts:
        raise IntegrityError("Player snapshot differs from its manifests")
    return hashes, verified_counts


_ASSET_NAME = re.compile(r"assets/([a-f0-9]{64})\.([a-z0-9]+)(?:\.(gz))?\Z")
_PART_KEY = re.compile(r"[a-zA-Z0-9_$.-]+")


def _decode_player_asset(name, disk, size, stored):
    match = _ASSET_NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        raise IntegrityError(f"Invalid player asset path: {name}")
    if type(size) is not int or size < 0:
        raise IntegrityError(f"Invalid player asset size: {name}")
    if stored is not None and (type(stored) is not int or stored < 0):
        raise IntegrityError(f"Invalid player asset stored size: {name}")
    if (match.group(3) == "gz") != (stored is not None):
        raise IntegrityError(f"Player asset stored/.gz mismatch: {name}")
    if len(disk) != (stored if stored is not None else size):
        raise IntegrityError(f"Player asset stored/disk size mismatch: {name}")
    if match.group(3) == "gz":
        try:
            raw = gzip.decompress(disk)
        except Exception as error:
            raise IntegrityError(f"Invalid gzip player asset: {name}") from error
    else:
        raw = disk
    if len(raw) != size or digest(raw) != match.group(1):
        raise IntegrityError(f"Damaged player asset: {name}")
    return raw


def _check_references(read, kind, doc, entry_bytes):
    files = doc["files"]

    def require(path):
        if not isinstance(path, str) or path not in files:
            raise IntegrityError(f"Missing logical player file: {path}")
        return files[path]

    def document(path):
        return json.loads(entry_bytes(require(path)))

    try:
        if kind == "models":
            model = document("model.json")
            if (type(model.get("format")) is not int or model["format"] not in (1, 2)
                    or (model["format"] == 2 and type(model.get("motionSync")) is not bool)
                    or model["name"] != doc["id"] or model["key"] != doc["key"]
                    or not isinstance(model["textures"], list)):
                raise IntegrityError("Mismatched model.json")
            for path in (model["moc3"], model["prefab"], model["shaders"], *model["textures"]):
                require(path)
            return

        live = document("live.json")
        if live["musicId"] != doc["musicId"] or live["difficulty"] != doc["difficulty"]:
            raise IntegrityError("Mismatched live.json")
        for field in ("notes", "scene", "noteAssets"):
            require(live[field])
        if "audio" in live:
            require(live["audio"]["file"])
            for path in live["audio"].get("cues", {}).values():
                require(path)
        audio = document(live["liveAudio"])
        sounds = audio["sounds"]
        music = sounds[str(audio["music"]["soundId"])]
        if audio["musicId"] != doc["musicId"] or not music["layers"]:
            raise IntegrityError("Mismatched player audio")
        for sound in sounds.values():
            for layer in sound.get("layers", []):
                require(layer["file"])
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise IntegrityError(f"Invalid {kind} entry document: {error}") from error


def _apk_data_files(read, exists, hashes, prefix):
    manifest = prefix + "apk.json"
    if not exists(manifest):
        return 0
    try:
        data = read(manifest)
        doc = json.loads(data)
        if not isinstance(doc, dict) or type(doc.get("format")) is not int or doc["format"] != 1:
            raise IntegrityError("Invalid APK-derived data format")
        apk = doc.get("apk")
        scripts = doc.get("scripts")
        if (not isinstance(apk, dict) or type(apk.get("bytes")) is not int or apk["bytes"] <= 0
                or not isinstance(apk.get("unityVersion"), str) or not apk["unityVersion"]
                or not isinstance(scripts, dict) or not isinstance(scripts.get("file"), str)
                or not isinstance(scripts.get("classes"), list) or not scripts["classes"]
                or not isinstance(doc.get("resources"), dict) or not isinstance(doc.get("shaders"), list)):
            raise IntegrityError("Invalid APK-derived data manifest")
        apk_sha = checked_hash(apk.get("sha256"))
        source_manifest = prefix + "source.json"
        if not exists(source_manifest):
            raise IntegrityError("APK-derived source provenance is missing")
        source_data = read(source_manifest)
        source = json.loads(source_data)
        if (not isinstance(source, dict) or type(source.get("format")) is not int or source["format"] != 1
                or not isinstance(source.get("package"), str) or not source["package"]
                or type(source.get("versionCode")) is not int or source["versionCode"] <= 0
                or not isinstance(source.get("versionName"), str)
                or source.get("baseSha256") != apk_sha or source.get("playSha256") != apk_sha
                or source.get("baseBytes") != apk["bytes"]
                or source.get("scriptsSha256") != apk.get("scriptsSha256")
                or source.get("bootSha256", apk_sha) != apk.get("bootSha256", apk_sha)):
            raise IntegrityError("APK-derived source provenance does not match apk.json")
        checked_hash(source.get("manifestSha256"))
        asset_hashes = apk.get("assetsSha256")
        if asset_hashes is not None:
            if (not isinstance(asset_hashes, list) or not asset_hashes
                    or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in asset_hashes)):
                raise IntegrityError("Invalid APK asset split digests")
        if source.get("assetsSha256") != asset_hashes:
            raise IntegrityError("APK-derived source provenance does not match apk.json")
        for row in scripts["classes"]:
            if (not isinstance(row, list) or len(row) != 4 or type(row[0]) is not int
                    or any(not isinstance(value, str) for value in row[1:])):
                raise IntegrityError("Invalid APK script class record")

        hashes[manifest] = digest(data)
        hashes[source_manifest] = digest(source_data)
        referenced = {manifest, source_manifest}

        def shader_file(relative):
            if not isinstance(relative, str) or "\\\\" in relative or relative.startswith("/"):
                raise IntegrityError("Invalid APK shader path")
            path = prefix + "shaders/" + relative
            try:
                _validate_key(path)
            except ValueError as error:
                raise IntegrityError("Invalid APK shader path") from error
            if path not in referenced:
                raw = read(path)
                hashes[path] = digest(raw)
                referenced.add(path)
            return path

        shader_names = set()
        for shader in doc["shaders"]:
            if not isinstance(shader, dict) or not isinstance(shader.get("name"), str) or not shader["name"]:
                raise IntegrityError("Invalid APK shader record")
            if shader["name"] in shader_names:
                raise IntegrityError("Duplicate APK shader name")
            shader_names.add(shader["name"])
            shader_file(shader.get("parsed"))
            variants = shader.get("variants")
            if not isinstance(variants, list):
                raise IntegrityError("Invalid APK shader variants")
            for variant in variants:
                if not isinstance(variant, dict) or not isinstance(variant.get("file"), str):
                    raise IntegrityError("Invalid APK shader variant")
                shader_file(variant["file"])

        story_runtime = doc.get("storyRuntime")
        if story_runtime is not None:
            if not isinstance(story_runtime, dict) or set(story_runtime) != {"entries"} or not isinstance(story_runtime["entries"], dict):
                raise IntegrityError("Invalid APK story runtime manifest")
            runtime_files = {}

            def runtime_file(relative, sha, size, media, label):
                if not isinstance(relative, str) or not relative.startswith("story-runtime/"):
                    raise IntegrityError(f"Invalid APK story runtime path: {label}")
                if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha) or type(size) is not int or size <= 0:
                    raise IntegrityError(f"Invalid APK story runtime artifact: {label}")
                path = prefix + relative
                try:
                    _validate_key(path)
                except ValueError as error:
                    raise IntegrityError(f"Invalid APK story runtime path: {label}") from error
                suffix = relative.rsplit(".", 1)[-1] if "." in relative else ""
                if suffix not in ("json", "png", "glsl"):
                    raise IntegrityError(f"Unsupported APK story runtime file extension: {label}")
                existing = runtime_files.get(path)
                if existing is not None:
                    if existing != (sha, size, media):
                        raise IntegrityError(f"Conflicting APK story runtime artifact: {label}")
                    return
                if path not in referenced:
                    raw = read(path)
                    if len(raw) != size or digest(raw) != sha:
                        raise IntegrityError(f"APK story runtime artifact digest mismatch: {label}")
                    if suffix == "png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                        raise IntegrityError(f"APK story runtime PNG header mismatch: {label}")
                    hashes[path] = sha
                    referenced.add(path)
                runtime_files[path] = (sha, size, media)

            for key, entry in story_runtime["entries"].items():
                if not isinstance(key, str) or not key or len(key) > 1024 or any(ord(c) < 32 for c in key):
                    raise IntegrityError("Invalid APK story runtime key")
                if not isinstance(entry, dict) or set(entry) != {"document", "artifacts"}:
                    raise IntegrityError(f"Invalid APK story runtime entry: {key}")
                document = entry["document"]
                artifacts = entry["artifacts"]
                if not isinstance(document, str) or not isinstance(artifacts, list) or not artifacts:
                    raise IntegrityError(f"Invalid APK story runtime entry: {key}")
                names = set()
                document_path = None
                for artifact in artifacts:
                    if (not isinstance(artifact, dict)
                            or set(artifact) != {"name", "path", "mediaType", "bytes", "sha256"}):
                        raise IntegrityError(f"Invalid APK story runtime artifact in {key}")
                    name = artifact["name"]
                    path = artifact["path"]
                    media = artifact["mediaType"]
                    size = artifact["bytes"]
                    sha = artifact["sha256"]
                    if not isinstance(name, str) or not isinstance(media, str) or name in names:
                        raise IntegrityError(f"Invalid or duplicate APK story runtime artifact name in {key}")
                    names.add(name)
                    if name in ("prefab.json", "asset.json"):
                        if (media != "application/json" or path != document or document_path is not None
                                or not re.fullmatch(r"story-runtime/entries/[0-9a-f]{64}\.json", path)):
                            raise IntegrityError(f"Invalid APK story runtime document in {key}")
                        document_path = path
                    elif name.startswith("assets/"):
                        match = re.fullmatch(r"assets/([0-9a-f]{64})\.png", name)
                        if (match is None or match.group(1) != sha or media != "image/png"
                                or path != "story-runtime/" + name):
                            raise IntegrityError(f"Invalid APK story runtime PNG in {key}")
                    elif name.startswith("shaders/"):
                        if "\\" in name or name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
                            raise IntegrityError(f"Invalid APK story runtime shader name in {key}")
                        if name.endswith(".json"):
                            expected_media, extension = "application/json", ".json"
                        elif name.endswith(".glsl"):
                            expected_media, extension = "text/plain; charset=utf-8", ".glsl"
                        else:
                            raise IntegrityError(f"Invalid APK story runtime shader in {key}")
                        if media != expected_media or path != f"story-runtime/shaders/{sha}{extension}":
                            raise IntegrityError(f"Invalid APK story runtime shader in {key}")
                    else:
                        raise IntegrityError(f"Invalid APK story runtime artifact name in {key}")
                    runtime_file(path, sha, size, media, f"{key}/{name}")
                if document_path is None or document_path != document:
                    raise IntegrityError(f"APK story runtime entry {key} has no document")
        return len(referenced)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise IntegrityError("Invalid APK-derived data manifest") from error


def _verify(read, exists, directory=None):
    hashes = {}
    seen_assets = {}
    counts = {}

    def document(name, formats=(2,)):
        data = read(name)
        hashes[name] = digest(data)
        doc = json.loads(data)
        if not isinstance(doc, dict) or type(doc.get("format")) is not int or doc["format"] not in formats:
            raise IntegrityError(f"Unexpected player document format ({formats}): {name}")
        return doc

    def asset(name, size, stored=None):
        # Validate argument types before consulting dedupe state so malformed repeat refs fail too.
        if (type(size) is not int or size < 0
                or (stored is not None and (type(stored) is not int or stored < 0))
                or (isinstance(name, str) and name.endswith(".gz")) != (stored is not None)):
            raise IntegrityError(f"Invalid player asset descriptor: {name}")
        if not isinstance(name, str) or _ASSET_NAME.fullmatch(name) is None:
            raise IntegrityError(f"Invalid player asset path: {name}")
        if name in seen_assets:
            if seen_assets[name] != (size, stored):
                raise IntegrityError(f"Conflicting player asset descriptors: {name}")
            return
        data = read(name)
        _decode_player_asset(name, data, size, stored)
        # Stored player blobs are indexed by the SHA-256 of the on-disk bytes (compressed bytes for .gz).
        hashes[name] = digest(data)
        seen_assets[name] = (size, stored)

    def raw_asset(name, size, stored=None):
        return _decode_player_asset(name, read(name), size, stored)

    def entry_bytes(entry):
        if "asset" in entry:
            return raw_asset(entry["asset"], entry.get("size"), entry.get("stored"))
        rebuilt = b"{" + b",".join(
            json.dumps(part[0]).encode("ascii") + b":" +
            raw_asset(part[1], part[2], part[3] if len(part) == 4 else None)
            for part in entry["parts"]
        ) + b"}"
        if len(rebuilt) != entry["size"]:
            raise IntegrityError("Player split JSON byte count mismatch")
        return rebuilt

    def check_file(entry):
        if not isinstance(entry, dict) or type(entry.get("size")) is not int or entry["size"] < 0:
            raise IntegrityError("Invalid player file entry")
        size = entry["size"]
        if ("asset" in entry) == ("parts" in entry):
            raise IntegrityError("Invalid player file entry")
        if "asset" in entry:
            if set(entry) - {"asset", "size", "stored"}:
                raise IntegrityError("Unknown player file entry fields")
            asset(entry["asset"], size, entry.get("stored"))
        else:
            if set(entry) - {"parts", "size"} or not isinstance(entry["parts"], list) or not entry["parts"]:
                raise IntegrityError("Invalid player parts entry")
            keys = set()
            total = 2
            for index, part in enumerate(entry["parts"]):
                if not isinstance(part, list) or len(part) not in (3, 4):
                    raise IntegrityError("Invalid split part tuple")
                key, name, length = part[:3]
                stored = part[3] if len(part) == 4 else None
                if (not isinstance(key, str) or not _PART_KEY.fullmatch(key) or key in keys
                        or type(length) is not int or length < 0):
                    raise IntegrityError(f"Invalid split key or size: {key}")
                asset(name, length, stored)
                total += (1 if index else 0) + len(key.encode("utf-8")) + 3 + length
                keys.add(key)
            if total != size:
                raise IntegrityError("Invalid split file length")
        return size

    for kind in ("charts", "models"):
        index = kind + ".json"
        if not exists(index):
            continue
        rows = document(index, (2,)).get(kind)
        if not isinstance(rows, list):
            raise IntegrityError(f"Expected player list: {index}")
        seen = set()
        for row in rows:
            key = row.get("id") if isinstance(row, dict) else None
            name = f"{kind}/{key}.json"
            if (not isinstance(key, str) or not re.fullmatch(r"[a-z0-9_]+", key)
                    or key in seen or row.get("manifest") != name):
                raise IntegrityError(f"Invalid or duplicate player manifest: {name}")
            seen.add(key)
            doc = document(name, (2, 3) if kind == "models" else (2,))
            files = doc.get("files")
            if not isinstance(files, dict) or type(row.get("bytes")) is not int:
                raise IntegrityError(f"Invalid player file list: {name}")
            if kind == "charts":
                if (type(doc.get("musicId")) is not int or doc["musicId"] <= 0 or type(row.get("musicId")) is not int
                        or doc.get("difficulty") not in ("easy", "normal", "hard", "expert")
                        or key != f"{doc['musicId']}_{doc['difficulty']}" or "live.json" not in files
                        or row["musicId"] != doc["musicId"] or row.get("difficulty") != doc["difficulty"]):
                    raise IntegrityError(f"Mismatched chart: {name}")
            elif (key != doc.get("id") or "model.json" not in files or type(row.get("files")) is not int
                  or row["files"] != len(files) or not isinstance(doc.get("key"), str) or row.get("key") != doc["key"]
                  or not re.fullmatch(rf"Character/Live2D/[^/]+/{key}/model/{key}", doc["key"])):
                raise IntegrityError(f"Mismatched model: {name}")
            if sum(check_file(entry) for entry in files.values()) != row["bytes"]:
                raise IntegrityError(f"Mismatched byte count: {name}")
            _check_references(read, kind, doc, entry_bytes)
        counts[kind] = len(seen)
    apk_files = sum(_apk_data_files(read, exists, hashes, prefix) for prefix in ("apk-data/", "apk-data/jp/"))
    if apk_files:
        counts["apk_data"] = apk_files
    if not any(counts.values()):
        raise IntegrityError("No player charts, models, or APK-derived data")
    if exists("packs.json"):
        from . import chart_pack
        wire_sizes = {
            name: (stored if stored is not None else size)
            for name, (size, stored) in seen_assets.items()
        }
        try:
            pack_hashes, _pack_summary = chart_pack.verify_chart_packs(
                read, exists, directory=directory, verified_assets=wire_sizes
            )
        except chart_pack.PackError as error:
            raise IntegrityError(f"Invalid chart-site packs: {error}") from error
        hashes.update(pack_hashes)
    return hashes, counts
