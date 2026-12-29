"""Demand planning for the opt-in sparse runner. Never used by normal local stores."""
import json
import os
from pathlib import Path

from .publication import digest, encode, object_key
from .storage import LocalStore


def enabled(store):
    return (os.environ.get("MOENOTES_LAZY_STORE") == "1" and isinstance(store, LocalStore)
            and store._root.resolve() == Path(os.environ["MOENOTES_LAZY_ROOT"]).resolve())


def require(store, paths, group, *, public_urls=None):
    if not enabled(store):
        return
    # Call only after the producing stage is complete. Existing local output wins.
    missing = sorted({key for key in paths if not (store._root / key).is_file()})
    if missing:
        from deploy.store_cache import ensure_blobs
        ensure_blobs(store._root, missing, group, public_urls=public_urls)


def require_refs(pub, refs, group, *, public_urls=None):
    require(pub.store, (object_key(ref) for ref in refs), group, public_urls=public_urls)


def _key(kind, inputs):
    identity = digest(encode(["moenotes.validation/1", kind, inputs]))
    return f"state/music-validation/{identity}.json", identity


def receipt(store, kind, inputs):
    if not enabled(store) or os.environ.get("MOENOTES_FORCE_VALIDATION") == "1":
        return None
    key, identity = _key(kind, inputs)
    item = store.read(key)
    if item:
        try:
            doc = json.loads(item[0])
            result = doc["result"]
            if doc["sha256"] == digest(encode([identity, result])):
                return result
        except (ValueError, KeyError, TypeError):
            pass
    return None


def remember(store, kind, inputs, result):
    if not enabled(store):
        return
    key, identity = _key(kind, inputs)
    raw = encode(dict(result=result, sha256=digest(encode([identity, result]))))
    prior = store.read(key)
    if not prior or prior[0] != raw:
        store.write(key, raw, prior[1] if prior else None)
