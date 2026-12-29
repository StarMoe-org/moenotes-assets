import hashlib
import json
import re
from collections import Counter

from .storage import Conflict
from .texture import DELTA, pack_delta, restore_delta


CURRENT = "published/jackets/current.json"
FORMAT = "moenotes.jackets/1"


class IntegrityError(RuntimeError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def checked_hash(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise IntegrityError("Invalid SHA-256")
    return value


_MEDIA_EXTENSIONS = {
    "image/png": "png", "image/webp": "webp", DELTA: "rgba.z",
    "application/json": "json", "application/gzip": "gz",
    "text/plain; charset=utf-8": "sus", "application/x-cri-acb": "acb",
    "text/javascript": "js", "application/wasm": "wasm",
    "audio/mp4": "m4a", "video/mp4": "mp4", "video/webm": "webm", "application/octet-stream": "bin",
}


def object_key(ref):
    sha = checked_hash(ref["sha256"])
    ext = _MEDIA_EXTENSIONS.get(ref["media_type"])
    if ext is None:
        raise IntegrityError("Invalid media type")
    return f"store/{sha[:2]}/{sha}.{ext}"


def check_record_metadata(record):
    """Validate a checkpoint record's references without reading any asset body."""
    if not isinstance(record, dict):
        raise IntegrityError("Invalid checkpoint record")
    if "files" in record:
        files = record["files"]
        if not isinstance(files, dict) or not files:
            raise IntegrityError("Invalid checkpoint record")
        refs = list(files.values())
    elif "file" in record:
        refs = [record["file"]]
    else:
        raise IntegrityError("Invalid checkpoint record")
    if "raw" in record:
        refs.append(record["raw"])
    texture = record.get("music_texture")
    if texture:
        try:
            music_input_id(record)
        except IntegrityError:
            raise
        except (KeyError, TypeError) as error:
            raise IntegrityError("Invalid music texture reference") from error
        refs.append(texture)
    for ref in refs:
        if not isinstance(ref, dict):
            raise IntegrityError("Invalid asset reference")
        checked_hash(ref.get("sha256"))
        if type(ref.get("bytes")) is not int or ref["bytes"] <= 0:
            raise IntegrityError("Invalid asset size")
        object_key(ref)
    return record


def music_input_id(asset):
    ref = asset.get("music_texture")
    if ref is None:
        return checked_hash(asset["texture"])
    if ref["media_type"] == "image/png":
        return checked_hash(ref["sha256"])
    if ref["media_type"] != DELTA or ref.get("base") != asset["texture"]:
        raise IntegrityError("Unbound music texture")
    return checked_hash(ref.get("rgba_sha256"))


def version_key(revision, collection="jackets"):
    return f"published/{collection}/versions/{checked_hash(revision)}.json"


ROOT = "published/root/current.json"
ROOT_FORMAT = "moenotes.root/1"


def read_version(store, revision, collection, expected_format):
    snapshot = store.read(version_key(revision, collection))
    if not snapshot or digest(snapshot[0]) != revision:
        raise IntegrityError(f"Invalid or missing publication: {collection}")
    index = json.loads(snapshot[0])
    if index["format"] != expected_format:
        raise IntegrityError(f"Unknown publication format: {collection}")
    return index


def root_pointer(pointer):
    if pointer is None:
        return None, 0
    data = json.loads(pointer[0])
    generation = data.get("generation") if isinstance(data, dict) else None
    if type(generation) is not int or generation < 1:
        raise IntegrityError("Invalid root generation")
    return checked_hash(data.get("revision")), generation


def root_collections(store, revision):
    refs = read_version(store, revision, "root", ROOT_FORMAT)["collections"]
    if not isinstance(refs, dict) or not {"jackets", "scores"} <= refs.keys() <= {"jackets", "scores", "assets", "player", "companions"}:
        raise IntegrityError("Invalid root collections")
    return {name: checked_hash(value) for name, value in refs.items()}


class Snapshot:
    def __init__(self, store, *, revision=None):
        self.store = store
        self.metrics = Counter(gets=0, puts=0, read_bytes=0, written_bytes=0)
        self.verified = set()
        self.verified_deltas = set()
        self.pinned = revision is not None
        pointer = None if self.pinned else self.read(self.current)
        self.etag = pointer[1] if pointer else None
        self.revision = checked_hash(json.loads(pointer[0])["revision"]) if pointer else revision
        self.languages = {}
        if self.revision is not None:
            self.languages = read_version(self, self.revision, self.collection, self.format)["languages"]

    def read(self, key):
        self.metrics["gets"] += 1
        value = self.store.read(key)
        if value:
            self.metrics["read_bytes"] += len(value[0])
        return value

    def write(self, key, data, expected=None):
        self.metrics["puts"] += 1
        self.store.write(key, data, expected)
        self.metrics["written_bytes"] += len(data)

    def immutable(self, key, data):
        # A previous run can have finished the upload but not its checkpoint.
        if key in self.verified:
            return
        try:
            self.write(key, data)
        except Conflict:
            pass
        result = self.read(key)
        if not result or data != result[0]:
            raise IntegrityError(f"Immutable object mismatch: {key}")
        self.verified.add(key)

    def blob(self, data, media_type):
        ref = dict(sha256=digest(data), bytes=len(data), media_type=media_type)
        self.immutable(object_key(ref), data)
        return ref

    def load(self, ref):
        key = object_key(ref)
        result = self.read(key)
        if not result:
            from .demand import require
            require(self.store, [key], f"{self.collection}-required-content-validation")
            result = self.read(key)
        if not result or len(result[0]) != ref["bytes"] or digest(result[0]) != ref["sha256"]:
            raise IntegrityError(f"Missing or damaged asset: {key}")
        self.verified.add(key)
        return result[0]

    def store_texture(self, base_png, music_png):
        delta = pack_delta(base_png, music_png)
        if delta is None:
            return self.blob(music_png, "image/png")
        packed, meta = delta
        ref = {**self.blob(packed, DELTA), **meta}
        restore_delta(base_png, packed, ref)
        self.verified_deltas.add(encode(ref))
        return ref

    def load_texture(self, asset):
        music_input_id(asset)
        ref = asset.get("music_texture")
        if ref and ref["media_type"] == "image/png":
            return self.load(ref)
        base = next((f for f in asset["files"].values()
                     if f["sha256"] == asset["texture"] and f["media_type"] == "image/png"), None)
        if base is None:
            raise IntegrityError("Missing jacket base PNG")
        png = self.load(base)
        if not ref:
            return png
        try:
            result = restore_delta(png, self.load(ref), ref)
        except (KeyError, ValueError, OSError) as error:
            raise IntegrityError("Invalid music texture delta") from error
        self.verified_deltas.add(encode(ref))
        return result

    def verify(self, record):
        refs = list(record["files"].values()) if "files" in record else [record["file"]]
        if "raw" in record:
            refs.append(record["raw"])
        texture = record.get("music_texture")
        if texture:
            music_input_id(record)
            if texture["media_type"] == DELTA:
                if encode(texture) not in self.verified_deltas:
                    self.load_texture(record)
            else:
                refs.append(texture)
        for ref in refs:
            if object_key(ref) not in self.verified:
                self.load(ref)

    def checkpoint(self, stage, identity, record=None):
        key = f"state/{stage}/{checked_hash(identity)}.json"
        if record is not None:
            self.immutable(key, encode({"record": record, "sha256": digest(encode(record))}))
            return record
        saved = self.read(key)
        if saved is None:
            return None
        doc = json.loads(saved[0])
        if not isinstance(doc, dict) or "record" not in doc:
            raise IntegrityError(f"Invalid checkpoint: {key}")
        record = doc["record"]
        if (not isinstance(record, dict) or doc.get("sha256") != digest(encode(record))
                or record.get("identity") != identity):
            raise IntegrityError(f"Invalid checkpoint: {key}")
        from . import demand
        if demand.enabled(self.store):
            # Sparse runners must not pull historical asset bodies just to re-verify a
            # checkpoint; downstream byte consumers call demand.require_refs explicitly.
            check_record_metadata(record)
        else:
            self.verify(record)
        return record

    def stage(self, languages, *, verify=False):
        data = encode({"format": self.format, "languages": languages})
        revision = digest(data)
        self.validate(languages, verify, revision != self.revision)
        if revision == self.revision or not any(scope["entries"] or scope.get("inventory") for scope in languages.values()):
            return self.revision
        self.immutable(version_key(revision, self.collection), data)
        return revision

    def activate(self, revision):
        if self.pinned:
            raise IntegrityError("Cannot activate a pinned publication")
        if revision != self.revision:
            if version_key(revision, self.collection) not in self.verified:
                raise IntegrityError("Publication was not staged")
            self.write(self.current, encode({"revision": revision}), self.etag)


class Publication(Snapshot):
    collection = "jackets"
    format = FORMAT
    current = CURRENT

    def validate(self, languages, verify, changed):
        for scope in languages.values():
            for key, entry in scope["entries"].items():
                asset = entry["asset"]
                input_id = music_input_id(asset)
                if "music" in entry and entry["music"]["input"] != input_id:
                    raise IntegrityError("Music thumbnail does not match its texture")
                if verify or (changed and key in scope["failures"]):
                    self.verify(entry["asset"])
                    if "music" in entry:
                        self.verify(entry["music"])
                    if "previous_music" in entry:
                        self.verify(entry["previous_music"]["music"])
