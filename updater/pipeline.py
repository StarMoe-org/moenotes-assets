from collections import Counter

from .publication import IntegrityError, Publication, checked_hash, digest, encode, music_input_id
from .source import SourceError


SOURCES = {
    "zh-cn": ("tw", "zh-Hans"), "zh-tw": ("tw", "zh-Hant"),
    "en-us": ("en", "en"), "ko-kr": ("kr", "ko"), "ja-jp": ("jp", "ja"),
}


def check_inputs(item, result):
    inputs = sorted(result["inputs"], key=lambda entry: entry["id"])
    if not inputs or [entry["id"] for entry in inputs] != sorted(item["dependencies"]):
        raise IntegrityError("Source dependencies changed during extraction")
    for entry in inputs:
        checked_hash(entry["plain_sha256"])
        checked_hash(entry["download_sha256"])
    return inputs


def check_file(file):
    data = file["data"]
    if not data or len(data) != file["bytes"] or digest(data) != file["sha256"]:
        raise IntegrityError("Worker output changed")
    return data


class Pipeline:
    def __init__(self, publication, verify):
        self.pub = publication
        self.verify = verify
        self.metrics = Counter(conversions=0, base_hits=0, music_hits=0)
        self.failures = []
        self.planned = set()

    def cached(self, stage, identity, records):
        record = records.get(identity)
        if record is None:
            record = self.pub.checkpoint(stage, identity)
            if record is None:
                return None
            records[identity] = record
        self.metrics[stage + "_hits"] += 1
        return record

    def prepare(self, source, languages):
        result = self.pub.languages.copy()
        for language in dict.fromkeys(languages):
            try:
                result[language] = self.language(source, language, result.get(language, {}))
            except SourceError as error:
                self.failures.append(dict(language=language, stage="catalog", error=str(error)))
        return result

    def verify_source(self):
        pass

    def activate(self, revision):
        self.pub.activate(revision)
        return dict(**self.metrics, **self.pub.metrics, revision=revision,
                    published=revision != self.pub.revision, failures=self.failures)

    def run(self, source, languages):
        return run_pipelines(source, languages, [self])


def publish_results(results):
    # Stage every immutable index before changing any of the independent pointers.
    staged = [(p, p.pub.stage(result, verify=p.verify)) for p, result in results]
    for pipeline, _ in staged:
        pipeline.verify_source()
    return {p.pub.collection: p.activate(revision) for p, revision in staged}


def run_pipelines(source, languages, pipelines):
    results = [(p, p.prepare(source, languages)) for p in pipelines]
    summary = source.finish()
    stable = set(summary.pop("stable"))
    if any(not p.planned.issubset(stable) for p in pipelines):
        raise ConflictDuringBuild("Source changed during conversion; run again")
    reports = publish_results(results)
    if len(reports) == 1:
        return {**summary, **next(iter(reports.values()))}
    return dict(summary, collections=reports, failures=[dict(collection=name, **f)
                for name, report in reports.items() for f in report["failures"]])


class Updater(Pipeline):
    def __init__(self, store, encoder, *, verify=False, allow_tw_ja=False):
        super().__init__(Publication(store), verify)
        self.encoder = encoder
        self.allow_tw_ja = allow_tw_ja
        self.base = {}
        self.music = {}
        for language in self.pub.languages.values():
            for entry in language["entries"].values():
                base = entry["asset"]
                if "music_decode_error" not in base:
                    self.base[base["identity"]] = base
                if entry.get("music"):
                    music = entry["music"]
                    self.music[music["identity"]] = music

    def extract(self, source, item):
        identity = checked_hash(item["identity"])
        if "dependencies" in item:
            identity = digest(encode([identity, self.encoder.decoder]))
        cached = self.cached("base", identity, self.base)
        if cached:
            return cached, None
        result = source.extract(item["key"])
        inputs = check_inputs(item, result)
        files = {}
        png = None
        for file in result["files"]:
            data = check_file(file)
            if file["media_type"] == "image/png" and file["sha256"] == result["texture"]:
                png = data
            files[file["name"]] = self.pub.blob(data, file["media_type"])
        if png is None or not any(ref["media_type"] == "image/webp" for ref in files.values()):
            raise IntegrityError("Incomplete base image")
        record = dict(identity=identity, profile=item["profile"], inputs=inputs, files=files, texture=result["texture"])
        if result.get("astc"):
            raw = result["astc"]
            check_file(raw)
            try:
                base_png = png
                png = self.encoder.music_input(base_png, raw)
            except (OSError, ValueError, RuntimeError) as error:
                # The raw texture is temporary. Retry its extraction next run, but keep the main image.
                record["music_decode_error"] = type(error).__name__
                self.base[identity] = record
                return record, None
            record["decoder"] = self.encoder.decoder
            if digest(png) != record["texture"]:
                record["music_texture"] = self.pub.store_texture(base_png, png)
        self.base[identity] = self.pub.checkpoint("base", identity, record)
        return record, png

    def derive(self, asset, png):
        task = {"input": music_input_id(asset), "recipe": self.encoder.recipe}
        identity = digest(encode(task))
        cached = self.cached("music", identity, self.music)
        if cached:
            return cached
        if png is None:
            png = self.pub.load_texture(asset)
        self.metrics["conversions"] += 1
        try:
            data = self.encoder.convert(png)
        except (OSError, ValueError, RuntimeError) as error:
            raise SourceError(type(error).__name__) from error
        record = dict(task, identity=identity, file=self.pub.blob(data, "image/webp"))
        self.music[identity] = self.pub.checkpoint("music", identity, record)
        return record

    def plan(self, source, region, locale, known=None):
        plan = source.plan(region, locale, known)
        if plan.get("unchanged"):
            if not known:
                raise IntegrityError("No prior plan to reuse")
            self.planned.add(plan["metadata_region"])
            return None
        origin = plan["source"]
        if (origin["region"], origin["locale"]) != (region, locale):
            raise IntegrityError("Catalog scope mismatch")
        self.planned.add(origin["metadata_region"])
        keys = [item["key"] for item in plan["items"]]
        if not keys or len(set(keys)) != len(keys) or not all(k.startswith("Image/Jacket/") for k in keys):
            raise IntegrityError("Invalid jacket inventory")
        return plan

    def language(self, source, language, previous):
        region, locale = SOURCES[language]
        prior = previous.get("entries", {})
        failures = {}
        entries = {}
        known = previous.get("source", {}).get("probe") if not previous.get("failures") else None
        if previous.get("decoder") != self.encoder.decoder:
            known = None
        plan = self.plan(source, region, locale, known)
        if plan is None:
            plan = {"source": previous["source"], "items": [
                {"key": key, "identity": row["asset"]["identity"]} for key, row in prior.items()
            ]}

        def produce(item, origin, fallback=False):
            key = item["key"]
            old = prior.get(key)
            try:
                if item.get("error"):
                    raise SourceError(item["error"])
                asset, png = self.extract(source, item)
            except SourceError as error:
                failures[key] = {"stage": "extract", "error": str(error)}
                if old and (not old["fallback"] or self.allow_tw_ja):
                    entries[key] = old
                return
            entry = dict(source=origin, fallback=fallback, asset=asset)
            if key.count("/") != 2:
                entries[key] = entry
                return
            try:
                if "music_decode_error" in asset:
                    raise SourceError(asset["music_decode_error"])
                entry["music"] = self.derive(asset, png)
            except SourceError as error:
                stage = "music_decode" if "music_decode_error" in asset else "music"
                failures[key] = {"stage": stage, "error": str(error)}
                # A retained thumbnail belongs to its original snapshot, not the new PNG.
                if old:
                    held = old.get("previous_music")
                    if "music" in old:
                        held = {field: old[field] for field in ("source", "fallback", "music")}
                    if held and (not held["fallback"] or self.allow_tw_ja):
                        entry["previous_music"] = held
            entries[key] = entry

        for item in plan["items"]:
            produce(item, plan["source"])
        # Only a failed native key may receive a candidate. Never import the whole TW catalog as JP.
        if language == "ja-jp" and self.allow_tw_ja:
            missing = {k for k in failures if k not in entries or entries[k]["fallback"]}
            if missing:
                try:
                    candidate = self.plan(source, "tw", "ja")
                except SourceError:
                    candidate = None
                if candidate:
                    for item in candidate["items"]:
                        if item["key"] in missing:
                            produce(item, candidate["source"], fallback=True)
        self.failures.extend(dict(language=language, key=k, **v) for k, v in failures.items())
        return dict(source=plan["source"], decoder=self.encoder.decoder, entries=entries, failures=failures)


class ConflictDuringBuild(RuntimeError):
    pass
