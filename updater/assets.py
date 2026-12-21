import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from .diagnostics import emit
from .pipeline import SOURCES, Pipeline, check_file, check_inputs
from .publication import IntegrityError, Snapshot, checked_hash
from .source import SourceError


FORMATS = {
    "image": {".png": "image/png", ".webp": "image/webp"},
    "text": {".json": "application/json", ".txt": "text/plain; charset=utf-8", ".sus": "text/plain; charset=utf-8",
             ".bin": "application/octet-stream"},
    "audio": {".m4a": "audio/mp4"},
    "video": {".mp4": "video/mp4"},
    "cri": {".m4a": "audio/mp4", ".mp4": "video/mp4"},
}


def selection(rows):
    groups = defaultdict(list)
    seen = set()
    for converter, prefix, key in rows:
        if converter not in FORMATS:
            raise ValueError("Unknown asset converter")
        if (not prefix.endswith("/") or not key.startswith(prefix) or "\\" in key
                or any(part in ("", ".", "..") for part in key.split("/")) or key in seen):
            raise ValueError("Expected unique keys under the specified directory prefixes")
        seen.add(key)
        groups[converter, prefix].append(key)
    if not groups:
        raise ValueError("No assets selected")
    return [dict(converter=c, prefix=p, keys=sorted(keys)) for (c, p), keys in sorted(groups.items())]


def check_output(converter, name, ref):
    suffix = PurePosixPath(name).suffix
    if (not name or "/" in name or "\\" in name or suffix not in FORMATS[converter]
            or FORMATS[converter][suffix] != ref["media_type"] or type(ref["bytes"]) is not int or ref["bytes"] <= 0):
        raise IntegrityError("Unexpected converted asset name, length or type")
    checked_hash(ref["sha256"])


_SUMMARY = {"catalog_keys", "assets", "converters", "delegated", "skipped"}
_AUDIT = {"delegated_keys", "skipped_keys", "types"}
_SKIP_REASONS = {"ambiguous_key", "unsafe_key", "local_dependency", "unsupported_type", "unsupported_input"}
_SPECIALISTS = {
    "jackets": ("Image/Jacket/", {"UnityEngine.Texture2D", "UnityEngine.Sprite"}),
    "scores": ("Live/MusicScore/", {"UnityEngine.TextAsset"}),
}
_CONVERTERS = {
    "UnityEngine.Texture2D": "image", "UnityEngine.Sprite": "image", "UnityEngine.U2D.SpriteAtlas": "image",
    "UnityEngine.TextAsset": "text", "CriWare.Assets.CriAtomAcbAsset": "audio", "Fwk.Sound.SplitAcbData": "audio",
    "CriWare.Assets.CriManaUsmAsset": "video",
}


def _safe_key(key):
    return (isinstance(key, str) and all(part and len(part) <= 255 and not part.startswith(".")
            and part not in {"__proto__", "prototype", "constructor"}
            and not re.search(r'[\\:*?"<>|=\x00-\x1f\x7f-\x9f]', part) for part in key.split("/")))


def _specialist(key, resource_type):
    return next((scope for scope, (prefix, types) in _SPECIALISTS.items()
                 if key.startswith(prefix) and resource_type in types), None)


def check_inventory(inventory, asset_count, *, expected=None, require_audit=False):
    """Check legacy totals or a complete, disjoint partition of the canonical catalog keys."""
    if not isinstance(inventory, dict):
        raise IntegrityError("Catalog inventory summary mismatch")
    audited = require_audit or bool(_AUDIT.intersection(inventory))
    fields = _SUMMARY | _AUDIT if audited else _SUMMARY
    if set(inventory) != fields or any(not isinstance(inventory[k], dict) for k in fields - {"catalog_keys", "assets"}):
        raise IntegrityError("Invalid or missing catalog inventory fields")
    delegated, skipped, converters = (inventory[name] for name in ("delegated", "skipped", "converters"))
    counts = [inventory["catalog_keys"], inventory["assets"], *delegated.values(), *skipped.values(), *converters.values()]
    reasons = _SKIP_REASONS if audited else _SKIP_REASONS | {"unsupported_dependency"}
    if (any(type(value) is not int or value < 0 for value in counts)
            or not inventory["catalog_keys"] or delegated.keys() != _SPECIALISTS.keys()
            or converters.keys() - FORMATS.keys() or skipped.keys() - reasons
            or inventory["assets"] != asset_count or sum(converters.values()) != asset_count
            or (expected is not None and dict(Counter(expected.values())) != converters)):
        raise IntegrityError("Catalog inventory summary mismatch")
    if asset_count + sum(delegated.values()) + sum(skipped.values()) != inventory["catalog_keys"]:
        raise IntegrityError("Catalog inventory does not account for every catalog key")
    if not audited:
        return
    types = inventory["types"]
    if (len(types) != inventory["catalog_keys"] or any(not _safe_key(key) or not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.+`]{0,254}", value) for key, value in types.items())):
        raise IntegrityError("Invalid catalog type inventory")
    remaining = set(types)
    for counts, mapping in ((delegated, inventory["delegated_keys"]), (skipped, inventory["skipped_keys"])):
        if counts.keys() != mapping.keys():
            raise IntegrityError("Invalid catalog key categories")
        for category, keys in mapping.items():
            if not isinstance(keys, list) or len(keys) != counts[category]:
                raise IntegrityError("Catalog key count mismatch")
            for key in keys:
                if not isinstance(key, str) or key not in remaining:
                    raise IntegrityError("Duplicate or unknown catalog key")
                remaining.remove(key)
                if category in _SPECIALISTS and _specialist(key, types[key]) != category:
                    raise IntegrityError("Invalid catalog specialist assignment")
                if category == "unsafe_key" and not re.fullmatch("redacted-[0-9a-f]{64}", key):
                    raise IntegrityError("Unredacted unsafe catalog key")
    if expected is not None and remaining != expected.keys():
        raise IntegrityError("Catalog inventory does not match asset keys")
    for key in remaining:
        # A provider may also identify a CRI asset with a non-CriWare resource type.
        if (_specialist(key, types[key]) or (expected is not None
                and expected[key] != _CONVERTERS.get(types[key], "cri"))):
            raise IntegrityError("Invalid catalog converter assignment")


def _check_origin(origin, region, locale):
    allowed = {"region", "locale", "metadata_region", "resource_version", "resource_hash", "snapshot", "catalog_sha256", "probe"}
    if (not isinstance(origin, dict) or origin.keys() - allowed
            or (origin.get("region"), origin.get("locale")) != (region, locale)):
        raise IntegrityError("Catalog inventory scope mismatch")
    for name in ("metadata_region", "snapshot", "resource_version", "resource_hash"):
        value = origin.get(name)
        if value is None and name in ("resource_version", "resource_hash"):
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
            raise IntegrityError("Invalid catalog source field")
    checked_hash(origin.get("catalog_sha256"))
    if origin.get("probe") is not None:
        checked_hash(origin["probe"])


def _check_provenance(asset):
    if (asset.keys() != {"key", "converter", "profile", "identity", "inputs", "files"} or not asset["inputs"]
            or not isinstance(asset["profile"], str) or not re.fullmatch(r"[A-Za-z0-9_.+-]{1,128}", asset["profile"])):
        raise IntegrityError("Invalid catalog asset provenance")
    checked_hash(asset["identity"])
    for entry in asset["inputs"]:
        if not isinstance(entry, dict) or entry.keys() != {"id", "plain_sha256", "download_sha256"}:
            raise IntegrityError("Invalid catalog asset input")
        for value in entry.values():
            checked_hash(value)
    for name, ref in asset["files"].items():
        if not _safe_key(name) or ref.keys() != {"sha256", "bytes", "media_type"}:
            raise IntegrityError("Invalid catalog asset file")


class AssetPublication(Snapshot):
    collection = "assets"
    format = "moenotes.assets/1"
    current = "published/assets/current.json"

    def validate(self, languages, verify, changed, *, require_audit=False):
        for language, scope in languages.items():
            origin = scope["source"]
            if language not in SOURCES or (origin["region"], origin["locale"]) != SOURCES[language]:
                raise IntegrityError("Asset catalog scope mismatch")
            expected = {key: group["converter"] for group in scope["groups"] for key in group["keys"]}
            if (sum(len(g["keys"]) for g in scope["groups"]) != len(expected) or expected.keys() != scope["entries"].keys()
                    or (not expected and "inventory" not in scope)):
                raise IntegrityError("Incomplete selection")
            audited = False
            if require_audit or "inventory" in scope:
                check_inventory(scope.get("inventory"), len(expected), expected=expected, require_audit=require_audit)
                audited = "types" in scope["inventory"]
            if audited:
                _check_origin(origin, *SOURCES[language])
                if (scope.keys() != {"source", "groups", "entries", "inventory"}
                        or any(g.keys() != {"converter", "prefix", "keys"} or g["prefix"] != "*" or not g["keys"]
                               for g in scope["groups"])):
                    raise IntegrityError("Invalid catalog publication fields")
            for key, asset in scope["entries"].items():
                if asset["key"] != key or asset["converter"] != expected[key] or not asset["files"]:
                    raise IntegrityError("Mismatched asset binding")
                if audited:
                    _check_provenance(asset)
                for name, ref in asset["files"].items():
                    check_output(asset["converter"], name, ref)
                if verify:
                    self.verify(asset)


class AssetUpdater(Pipeline):
    def __init__(self, store, groups, *, verify=False):
        super().__init__(AssetPublication(store), verify)
        self.groups = groups
        self.metrics.clear()
        self.metrics.update(asset_hits=0, assets=0)
        self.assets = {asset["identity"]: asset for scope in self.pub.languages.values() for asset in scope["entries"].values()}

    def extract(self, source, item, converter, *, audit=False):
        if item.get("error"):
            raise IntegrityError("Unsupported asset in selection")
        identity = checked_hash(item["identity"])
        asset = self.cached("asset", identity, self.assets)
        if asset:
            if (asset["key"], asset["converter"], asset["profile"]) != (item["key"], converter, item["profile"]):
                raise IntegrityError("Asset checkpoint does not match the request")
            check_inputs(item, asset)
            return asset
        result = source.extract(item["key"])
        inputs = check_inputs(item, result)
        files = {}
        for output in result["files"]:
            name = output["name"]
            if name in files:
                raise IntegrityError("Duplicate output name")
            check_output(converter, name, output)
            files[name] = self.pub.blob(check_file(output), output["media_type"])
        if not files:
            raise IntegrityError("Empty asset export")
        asset = dict(key=item["key"], identity=identity, converter=converter, profile=item["profile"], inputs=inputs, files=files)
        if audit:
            _check_provenance(asset)
        self.metrics["assets"] += 1
        self.assets[identity] = self.pub.checkpoint("asset", identity, asset)
        return asset

    def language(self, source, language, previous):
        region, locale = SOURCES[language]
        prior = {(g["converter"], g["prefix"]): g for g in previous.get("groups", [])}
        origin, groups, entries = None, [], {}
        for group in self.groups:
            old = prior.get((group["converter"], group["prefix"]))
            known = old["probe"] if old and old["keys"] == group["keys"] else None
            emit("plan.start", pipeline="assets", language=None, region=region, locale=locale,
                 stage="assets", converter=group["converter"], prefix=group["prefix"], total=len(group["keys"]))
            try:
                plan = source.plan_assets(region, locale, **group, known=known)
                if plan.get("unchanged"):
                    if not known or plan["metadata_region"] != previous["source"]["metadata_region"]:
                        raise IntegrityError("No matching prior asset plan")
                    current, probe = previous["source"], known
                    entries.update({key: previous["entries"][key] for key in group["keys"]})
                    self.metrics["asset_hits"] += len(group["keys"])
                    emit("plan.unchanged", pipeline="assets", region=region, locale=locale,
                         converter=group["converter"], prefix=group["prefix"], total=len(group["keys"]))
                else:
                    current = plan["source"].copy()
                    probe = current.pop("probe", None)
                    checked_hash(current["catalog_sha256"])
                    if (current["region"], current["locale"]) != (region, locale):
                        raise IntegrityError("Unexpected asset catalog")
                    if sorted(item["key"] for item in plan["items"]) != group["keys"]:
                        raise IntegrityError("Unexpected asset selection")
                    total = len(plan["items"])
                    emit("plan.ready", pipeline="assets", region=region, locale=locale, stage="assets",
                         converter=group["converter"], prefix=group["prefix"], total=total)
                    for index, item in enumerate(plan["items"], 1):
                        try:
                            entries[item["key"]] = self.extract(source, item, group["converter"])
                        except SourceError as error:
                            emit("item.failed", pipeline="assets", region=region, locale=locale,
                                 stage="extract", converter=group["converter"], key=item["key"],
                                 error_type=type(error).__name__)
                            raise IntegrityError("Asset extraction failed before publication") from error
                        except Exception as error:
                            emit("item.failed", pipeline="assets", region=region, locale=locale,
                                 stage="extract", converter=group["converter"], key=item["key"],
                                 error_type=type(error).__name__)
                            raise
                        if index % 100 == 0 or index == total:
                            emit("progress", pipeline="assets", region=region, locale=locale, stage="extract",
                                 converter=group["converter"], current=index, total=total)
            except SourceError as error:
                emit("plan.failed", pipeline="assets", region=region, locale=locale, stage="assets",
                     converter=group["converter"], prefix=group["prefix"], error_type=type(error).__name__)
                raise IntegrityError("Asset selection failed before publication") from error
            if origin is not None and current != origin:
                raise IntegrityError("Asset groups came from different catalogs")
            self.planned.add(current["metadata_region"])
            origin = current
            groups.append(dict(group, probe=probe))
        return dict(source=origin, groups=groups, entries=entries)


class CatalogAssetUpdater(AssetUpdater):
    """Publish every generally exportable key from each selected catalog."""

    def __init__(self, store, *, verify=False):
        super().__init__(store, [], verify=verify)
        self.metrics.update(catalog_keys=0, catalog_assets=0, catalog_delegated_jackets=0,
                           catalog_delegated_scores=0, catalog_skipped=0)

    def record_inventory(self, inventory):
        self.metrics["catalog_keys"] += inventory["catalog_keys"]
        self.metrics["catalog_assets"] += inventory["assets"]
        self.metrics["catalog_delegated_jackets"] += inventory["delegated"]["jackets"]
        self.metrics["catalog_delegated_scores"] += inventory["delegated"]["scores"]
        self.metrics["catalog_skipped"] += sum(inventory["skipped"].values())
        for reason, count in inventory["skipped"].items():
            self.metrics[f"catalog_skip_{reason}"] += count

    @staticmethod
    def check_plan(plan):
        if not isinstance(plan.get("groups"), list):
            raise IntegrityError("Missing catalog asset groups")
        expected, converters = {}, set()
        for group in plan["groups"]:
            converter, items = group.get("converter"), group.get("items")
            if (converter not in FORMATS or converter in converters or not isinstance(items, list) or not items):
                raise IntegrityError("Invalid catalog asset group")
            converters.add(converter)
            for item in items:
                key = item.get("key")
                if not isinstance(key, str) or key in expected or item.get("converter") != converter or item.get("error"):
                    raise IntegrityError("Invalid or duplicate catalog asset")
                expected[key] = converter
        inventory = plan.get("inventory")
        check_inventory(inventory, len(expected), expected=expected, require_audit=True)
        if type(plan.get("catalog_keys")) is not int or plan["catalog_keys"] != inventory["catalog_keys"]:
            raise IntegrityError("Catalog key count mismatch")

    def language(self, source, language, previous):
        region, locale = SOURCES[language]
        context = dict(pipeline="assets", language=language, region=region, locale=locale)
        # A legacy summary cannot prove which keys were delegated or omitted. Force a fresh
        # inventory while retaining any matching conversion checkpoints from that publication.
        known = None
        if _AUDIT.issubset(previous.get("inventory", {})) and not previous.get("failures"):
            known = previous["source"].get("probe")
            if known is not None:
                checked_hash(known)
        emit("plan.start", **context, stage="catalog.inventory")
        try:
            plan = source.plan_catalog(region, locale, known)
        except SourceError as error:
            # Pipeline.prepare otherwise retains this language and publishes the others.
            emit("plan.failed", **context, stage="catalog.inventory", error_type=type(error).__name__)
            raise IntegrityError("Full catalog planning failed before publication") from error
        if plan.get("unchanged"):
            if not known or previous["source"]["metadata_region"] != plan.get("metadata_region"):
                raise IntegrityError("Missing or mismatched prior catalog inventory")
            self.pub.validate({language: previous}, verify=False, changed=False, require_audit=True)
            inventory = previous["inventory"]
            self.metrics["asset_hits"] += inventory["assets"]
            self.record_inventory(inventory)
            self.planned.add(plan["metadata_region"])
            emit("stage.done", **context, stage="catalog.inventory", count=inventory["assets"],
                 total=inventory["catalog_keys"], cached=inventory["assets"], skipped=sum(inventory["skipped"].values()))
            return previous

        origin = plan.get("source")
        _check_origin(origin, region, locale)
        self.check_plan(plan)
        inventory = plan["inventory"]
        groups, entries, unsupported = [], {}, []
        emit("plan.ready", **context, stage="catalog.inventory", total=inventory["catalog_keys"])
        for group in plan["groups"]:
            converter, items, keys = group["converter"], group["items"], []
            for index, item in enumerate(items, 1):
                key = item["key"]
                try:
                    entries[key] = self.extract(source, item, converter, audit=True)
                    keys.append(key)
                except SourceError as error:
                    # This exact error type is the worker's explicit non-exportable signal
                    # (e.g. an empty atlas). InvalidDataException and all other errors are fatal.
                    if error.args != ("UnsupportedInputException",):
                        emit("item.failed", **context, stage="extract", converter=converter, key=key,
                             error_type=type(error).__name__)
                        raise IntegrityError("Full catalog extraction failed before publication") from error
                    unsupported.append(key)
                    emit("item.skipped", **context, stage="extract", converter=converter, key=key, reason="unsupported_input")
                except Exception as error:
                    emit("item.failed", **context, stage="extract", converter=converter, key=key,
                         error_type=type(error).__name__)
                    raise
                if index % 100 == 0 or index == len(items):
                    emit("progress", **context, stage="extract", converter=converter, current=index, total=len(items))
            if keys:
                groups.append(dict(converter=converter, prefix="*", keys=keys))

        if unsupported:
            skipped = dict(inventory["skipped_keys"], unsupported_input=sorted(unsupported))
            inventory = dict(inventory, assets=len(entries), converters={g["converter"]: len(g["keys"]) for g in groups},
                             skipped_keys=skipped, skipped={reason: len(keys) for reason, keys in skipped.items()})
        self.record_inventory(inventory)
        emit("stage.done", **context, stage="catalog.inventory", count=inventory["assets"], total=inventory["catalog_keys"],
             skipped=sum(inventory["skipped"].values()))
        self.planned.add(origin["metadata_region"])
        return dict(source=origin, groups=groups, entries=entries, inventory=inventory)
