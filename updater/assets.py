from collections import defaultdict
from pathlib import PurePosixPath

from .diagnostics import emit
from .pipeline import SOURCES, Pipeline, check_file, check_inputs
from .publication import IntegrityError, Snapshot, checked_hash
from .source import SourceError


FORMATS = {
    "image": {".png": "image/png", ".webp": "image/webp"},
    "text": {".json": "application/json", ".txt": "text/plain; charset=utf-8", ".sus": "text/plain; charset=utf-8"},
    "audio": {".m4a": "audio/mp4"},
    "video": {".mp4": "video/mp4"},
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


class AssetPublication(Snapshot):
    collection = "assets"
    format = "moenotes.assets/1"
    current = "published/assets/current.json"

    def validate(self, languages, verify, changed):
        for language, scope in languages.items():
            origin = scope["source"]
            if (origin["region"], origin["locale"]) != SOURCES[language]:
                raise IntegrityError("Asset catalog scope mismatch")
            expected = {key: group["converter"] for group in scope["groups"] for key in group["keys"]}
            if not expected or expected.keys() != scope["entries"].keys():
                raise IntegrityError("Incomplete selection")
            for key, asset in scope["entries"].items():
                if asset["key"] != key or asset["converter"] != expected[key] or not asset["files"]:
                    raise IntegrityError("Mismatched asset binding")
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

    def extract(self, source, item, converter):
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
