"""Verify the format 2 indexes, manifests and shared assets of a local C# player site."""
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
    return _verify(lambda name: read_file(directory, name), lambda name: (directory / name).exists())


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
        for kind in ("charts", "models"):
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


def restore(store, revision):
    index = read_version(store, revision, "player", FORMAT)
    files = index.get("files")
    if not isinstance(files, dict):
        raise IntegrityError("Invalid player file map")

    def read(name):
        if name not in files:
            raise IntegrityError(f"Missing player file: {name}")
        return load(store, files[name])

    hashes, counts = _verify(read, files.__contains__)
    if hashes != files or counts != index.get("counts"):
        raise IntegrityError("Player snapshot differs from its manifests")
    return hashes, counts


def _check_references(read, kind, doc):
    files = doc["files"]

    def require(path):
        if not isinstance(path, str) or path not in files:
            raise IntegrityError(f"Missing logical player file: {path}")
        return files[path]

    def document(path):
        entry = require(path)
        if "asset" in entry:
            return json.loads(read(entry["asset"]))
        return {key: json.loads(read(asset)) for key, asset, _ in entry["parts"]}

    try:
        if kind == "models":
            model = document("model.json")
            if (model["format"] != 1 or model["name"] != doc["id"] or model["key"] != doc["key"]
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


def _verify(read, exists):
    hashes = {}
    sizes = {}
    counts = {}

    def document(name):
        data = read(name)
        hashes[name] = digest(data)
        doc = json.loads(data)
        if not isinstance(doc, dict) or type(doc.get("format")) is not int or doc["format"] != 2:
            raise IntegrityError(f"Expected format 2: {name}")
        return doc

    def asset(name, size):
        if not isinstance(name, str) or not re.fullmatch(r"assets/[a-f0-9]{64}\.[a-z0-9]+", name):
            raise IntegrityError(f"Invalid player asset path: {name}")
        if name not in hashes:
            data = read(name)
            if digest(data) != name[7:71]:
                raise IntegrityError(f"Damaged player asset: {name}")
            hashes[name] = name[7:71]
            sizes[name] = len(data)
        if type(size) is not int or size != sizes[name]:
            raise IntegrityError(f"Player asset size mismatch: {name}")

    def check_file(entry):
        size = entry["size"]
        if type(size) is not int or size < 0 or ("asset" in entry) == ("parts" in entry):
            raise IntegrityError("Invalid player file entry")
        if "asset" in entry:
            asset(entry["asset"], size)
        else:
            keys = set()
            total = 2
            for key, name, length in entry["parts"]:
                if not re.fullmatch(r"[a-zA-Z0-9_$.-]+", key) or key in keys:
                    raise IntegrityError(f"Invalid split key: {key}")
                asset(name, length)
                total += int(bool(keys)) + len(key) + 3 + length
                keys.add(key)
            if not keys or total != size:
                raise IntegrityError("Invalid split file length")
        return size

    for kind in ("charts", "models"):
        index = kind + ".json"
        if not exists(index):
            continue
        rows = document(index).get(kind)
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
            doc = document(name)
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
            _check_references(read, kind, doc)
        counts[kind] = len(seen)
    if not any(counts.values()):
        raise IntegrityError("No player charts or models")
    return hashes, counts
