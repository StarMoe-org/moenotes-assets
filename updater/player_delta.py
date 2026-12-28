"""Merge a verified partial player with revision-bound metadata, never old asset bytes."""
import json
import sys

from . import chart_pack, player_site
from .music_site import immutable
from .publication import IntegrityError, checked_hash, digest, encode, version_key


KINDS = ("charts", "models")
INDEXES = {"charts.json", "models.json", "packs.json"}


def _key(revision):
    return f"state/playeritems/{checked_hash(revision)}.json"


def _check(condition, message):
    if not condition:
        raise IntegrityError("Player delta: " + message)


def _recipe(components):
    # All actual dependencies of individual items are checked by the producer.
    # Never reuse across toolchain, assembly, APK, mode or pack format changes.
    return {name: checked_hash(components[name]) for name in
            ("assembly_sha256", "chart_pack_recipe", "apk", "skip_stories", "format")}


def _validate(record, files, counts):
    used = set(INDEXES)
    packs = record["packs"]
    _check(packs["format"] == chart_pack.CHART_PACK_INDEX_FORMAT and
           packs["version"] == chart_pack.CHART_PACK_INDEX_VERSION, "pack format mismatch")
    _check(digest(encode(packs)) == files["packs.json"], "pack index drift")
    items = record["items"]
    seen = set()
    for kind, shared, kinds, single in (("charts", "items", ("chart-shared", "chart-band"), "chart-diff"),
                                         ("models", "modelShared", ("model-shared",), "model")):
        rows = record[kind]
        _check(digest(encode({"format": 2, kind: rows})) == files[kind + ".json"], "item index drift")
        _check(len(rows) == counts[kind] and rows, "empty or incomplete " + kind)
        _check(set(packs[kind]) == {row["id"] for row in rows}, "pack ownership mismatch")
        shared_items, shared_assets = chart_pack._validate_item_list(packs[shared], kinds, shared)
        assets = set()
        packed = list(shared_items)
        for row in rows:
            path = row["manifest"]
            _check(path == f"{kind}/{row['id']}.json" and path not in seen, "invalid item path")
            seen.add(path)
            used.add(path)
            checked_hash(items[path]["input"])
            own = set(items[path]["assets"])
            _check(own and all(key.startswith("assets/") for key in own), "invalid item dependencies")
            assets.update(own)
            packs_here, provides = chart_pack._validate_item_list(packs[kind][row["id"]], (single,), path)
            _check(not provides & shared_assets and provides <= own, "overlapping or unrelated pack")
            packed.extend(packs_here)
        _check(shared_assets <= assets, "orphan shared pack dependency")
        used.update(assets)
        for pack in packed:
            path = pack["path"]
            _check(files.get(path) == pack["sha256"], "pack not bound to manifest")
            used.add(path)
    _check(seen == set(items), "unreachable item")
    _check(used == {path for path in files if not path.startswith("apk-data/")}, "invalid file closure")


def load(store, revision, components):
    if not revision or not components:
        return None
    item = store.read(_key(revision))
    if not item:
        print("[player] item-plan=full reason=no-receipt", file=sys.stderr, flush=True)
        return None
    try:
        envelope = json.loads(item[0])
        record = envelope["record"]
        _check(envelope["digest"] == digest(encode(record)) and record["revision"] == revision
               and record["recipe"] == _recipe(components), "receipt binding mismatch")
        files, counts = player_site.restore(store, revision, verify_blobs=False)
        _validate(record, files, counts)
        return record, files
    except (IntegrityError, chart_pack.PackError, KeyError, TypeError, AttributeError, ValueError):
        print("[player] item-plan=full reason=invalid-or-incompatible-receipt", file=sys.stderr, flush=True)
        return None


def _merge_packs(old, fresh, record, reused):
    # Packs are optional accelerators; all referenced loose assets remain reachable.
    # Drop a whole obsolete pack instead of loading old bodies to split it.
    result = {"format": fresh["format"], "version": fresh["version"]}
    for kind, shared in (("charts", "items"), ("models", "modelShared")):
        rows = record[kind]
        keep = {row["manifest"] for row in rows if row["manifest"] in reused}
        old_assets = {a for path in keep for a in record["items"][path]["assets"]}
        live = {a for row in rows for a in record["items"][row["manifest"]]["assets"]}
        groups = result[shared] = []
        covered = set()
        for pack in old[shared] + fresh[shared]:
            keys = set(pack["provides"])
            if pack in old[shared] and not keys & old_assets:
                continue
            if keys <= live and not keys & covered:
                groups.append(pack)
                covered.update(keys)
        result[kind] = {}
        for row in rows:
            source = old if row["manifest"] in keep else fresh
            own = source[kind][row["id"]]
            result[kind][row["id"]] = [pack for pack in own if not set(pack["provides"]) & covered]
    return result


def stage(store, root, output, prior, components, local, counts):
    """Called only after verifying all newly produced indexes, blobs and pack bytes."""
    old, old_files = prior or ({}, {})
    inputs, requested = output["item_inputs"], output["reused_items"]
    _check(isinstance(inputs, dict) and isinstance(requested, list), "invalid producer response")
    reused = set(requested)
    _check(len(reused) == len(requested) and reused <= inputs.keys(), "invalid reused item set")
    items = {}
    record = {"items": items, "recipe": _recipe(components)}
    files = {name: sha for name, sha in local.items() if name.startswith("apk-data/")}
    counts = dict(counts)
    def include(name, source):
        _check(name in source and files.setdefault(name, source[name]) == source[name], "conflicting dependency")
    for kind in KINDS:
        rows = json.loads(player_site.read_file(root, kind + ".json"))[kind]
        for row in rows:
            path = row["manifest"]
            _check(path in inputs and path not in reused, "unexpected producer item")
            doc = json.loads(player_site.read_file(root, path))
            assets = sorted({key for entry in doc["files"].values() for key in chart_pack._iter_entry_blobs(entry)})
            items[path] = {"input": checked_hash(inputs[path]), "assets": assets}
        for row in old.get(kind, []):
            path = row["manifest"]
            if path in reused:
                previous = old["items"][path]
                _check(previous["input"] == inputs[path], "reused item inputs changed")
                items[path] = previous
                rows.append(row)
        rows.sort(key=(lambda r: (r["musicId"], ("easy", "normal", "hard", "expert").index(r["difficulty"])))
                  if kind == "charts" else lambda r: r["id"])
        record[kind] = rows
        counts[kind] = len(rows)
        _check(rows and len(rows) == output[kind], "empty or incomplete " + kind)
    _check(items.keys() == inputs.keys(), "missing expected item")
    for path, item in items.items():
        origin = old_files if path in reused else local
        for name in (path, *item["assets"]):
            include(name, origin)
    fresh = json.loads(player_site.read_file(root, "packs.json"))
    packs = record["packs"] = _merge_packs(old["packs"], fresh, record, reused) if reused else fresh
    groups = [packs["items"], packs["modelShared"], *packs["charts"].values(), *packs["models"].values()]
    for group in groups:
        for pack in group:
            name = pack["path"]
            include(name, local if name in local else old_files)
    indexes = {kind + ".json": encode({"format": 2, kind: record[kind]}) for kind in KINDS}
    indexes["packs.json"] = encode(packs)
    files.update({name: digest(data) for name, data in indexes.items()})
    _validate(record, files, counts)
    for name, sha in files.items():
        if reused and old_files.get(name) == sha:
            continue
        raw = indexes[name] if name in indexes else player_site.read_file(root, name)
        _check(digest(raw) == sha, "file changed after verification")
        immutable(store, player_site.blob_key(sha), raw)
    index = encode(dict(format=player_site.FORMAT, files=files, counts=counts))
    revision = record["revision"] = digest(index)
    immutable(store, version_key(revision, "player"), index)
    state = encode({"record": record, "digest": digest(encode(record))})
    key = _key(revision)
    existing = store.read(key)
    if not existing or existing[0] != state:
        store.write(key, state, existing[1] if existing else None)
    print(f"[player] item-plan built={len(items)-len(reused)} reused={len(reused)} "
          f"removed={len(set(old.get('items', {}))-items.keys())}", file=sys.stderr, flush=True)
    return revision, files, counts
