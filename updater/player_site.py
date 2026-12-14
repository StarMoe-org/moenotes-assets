"""Verify the format 2 indexes, manifests and shared assets of a local C# player site."""
import json
import re

from .publication import IntegrityError, digest
from .storage import _reject_links, _validate_key


def read_file(directory, name):
    _validate_key(name)
    path = directory / name
    _reject_links(path)
    if not path.is_file():
        raise IntegrityError(f"Missing player file: {name}")
    return path.read_bytes()


def verify(directory):
    hashes = {}
    sizes = {}
    counts = {}

    def document(name):
        data = read_file(directory, name)
        hashes[name] = digest(data)
        doc = json.loads(data)
        if not isinstance(doc, dict) or type(doc.get("format")) is not int or doc["format"] != 2:
            raise IntegrityError(f"Expected format 2: {name}")
        return doc

    def asset(name, size):
        if not isinstance(name, str) or not re.fullmatch(r"assets/[a-f0-9]{64}\.[a-z0-9]+", name):
            raise IntegrityError(f"Invalid player asset path: {name}")
        if name not in hashes:
            data = read_file(directory, name)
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
        if not (directory / index).exists():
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
        counts[kind] = len(seen)
    if not any(counts.values()):
        raise IntegrityError("No player charts or models")
    return hashes, counts
