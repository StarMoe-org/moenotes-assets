import time
from collections import Counter

from .diagnostics import debug_fail_fast_limit, emit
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
        self.prepared = None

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
            region, locale = SOURCES[language]
            started = time.monotonic()
            emit("language.start", pipeline=self.pub.collection, language=language, region=region, locale=locale)
            try:
                result[language] = self.language(source, language, result.get(language, {}))
            except SourceError as error:
                emit("language.failed", pipeline=self.pub.collection, language=language, region=region, locale=locale,
                     stage="source", error_type=type(error).__name__, elapsed_ms=int((time.monotonic() - started) * 1000))
                self.failures.append(dict(language=language, stage="catalog", error=str(error)))
            except Exception as error:
                emit("language.failed", pipeline=self.pub.collection, language=language, region=region, locale=locale,
                     stage="prepare", error_type=type(error).__name__, elapsed_ms=int((time.monotonic() - started) * 1000))
                raise
            else:
                emit("language.done", pipeline=self.pub.collection, language=language, region=region, locale=locale,
                     elapsed_ms=int((time.monotonic() - started) * 1000), failures=len(result[language].get("failures", {})))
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
    staged = []
    for pipeline, result in results:
        started = time.monotonic()
        emit("publication.stage.start", pipeline=pipeline.pub.collection)
        try:
            revision = pipeline.pub.stage(result, verify=pipeline.verify)
        except Exception as error:
            emit("publication.stage.failed", pipeline=pipeline.pub.collection, stage="validate",
                 error_type=type(error).__name__, elapsed_ms=int((time.monotonic() - started) * 1000))
            raise
        staged.append((pipeline, revision))
        emit("publication.stage.done", pipeline=pipeline.pub.collection, revision=revision,
             elapsed_ms=int((time.monotonic() - started) * 1000))
    for pipeline, _ in staged:
        emit("publication.source-verify.start", pipeline=pipeline.pub.collection)
        try:
            pipeline.verify_source()
        except Exception as error:
            emit("publication.source-verify.failed", pipeline=pipeline.pub.collection,
                 error_type=type(error).__name__)
            raise
        emit("publication.source-verify.done", pipeline=pipeline.pub.collection)
    reports = {}
    for pipeline, revision in staged:
        try:
            report = pipeline.activate(revision)
        except Exception as error:
            emit("publication.activate.failed", pipeline=pipeline.pub.collection, error_type=type(error).__name__)
            raise
        reports[pipeline.pub.collection] = report
        emit("publication.activate.done", pipeline=pipeline.pub.collection,
             status="published" if report["published"] else "unchanged", revision=revision)
    return reports


def run_pipelines(source, languages, pipelines, *, after_prepare=None):
    results = []
    for pipeline in pipelines:
        started = time.monotonic()
        emit("pipeline.start", pipeline=pipeline.pub.collection)
        try:
            result = pipeline.prepare(source, languages)
            pipeline.prepared = result
        except Exception as error:
            emit("pipeline.failed", pipeline=pipeline.pub.collection, stage="prepare",
                 error_type=type(error).__name__, elapsed_ms=int((time.monotonic() - started) * 1000))
            raise
        results.append((pipeline, result))
        emit("pipeline.prepared", pipeline=pipeline.pub.collection,
             elapsed_ms=int((time.monotonic() - started) * 1000))
    extra = after_prepare(source) if after_prepare is not None else {}
    started = time.monotonic()
    emit("source.finish.start")
    try:
        summary = source.finish()
    except Exception as error:
        emit("source.finish.failed", error_type=type(error).__name__,
             elapsed_ms=int((time.monotonic() - started) * 1000))
        raise
    stable = set(summary.pop("stable"))
    emit("source.finish.done", count=len(stable), elapsed_ms=int((time.monotonic() - started) * 1000))
    if any(not pipeline.planned.issubset(stable) for pipeline in pipelines):
        emit("source.changed-during-build", stage="verify", status="retry")
        raise ConflictDuringBuild("Source changed during conversion; run again")
    reports = publish_results(results)
    if len(reports) == 1:
        return {**summary, **next(iter(reports.values())), **(extra or {})}
    return dict(summary, collections=reports, failures=[dict(collection=name, **failure)
                for name, report in reports.items() for failure in report["failures"]], **(extra or {}))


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
        unchanged = plan is None
        if unchanged:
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
                emit("item.failed", pipeline="jackets", language=language, region=region, locale=locale,
                     stage="extract", key=key, error_type=type(error).__name__)
                if old and (not old["fallback"] or self.allow_tw_ja):
                    entries[key] = old
                failure_limit = debug_fail_fast_limit()
                if failure_limit is not None and sum(failure.get("stage") == "extract" for failure in failures.values()) >= failure_limit:
                    emit("diagnostic.fail-fast", pipeline="jackets", language=language, region=region,
                         locale=locale, stage="extract", count=failure_limit, total=total,
                         reason="sample limit reached; publication skipped")
                    raise IntegrityError(f"Diagnostic fail-fast after {failure_limit} jacket source failures") from error
                return
            except Exception as error:
                emit("item.failed", pipeline="jackets", language=language, region=region, locale=locale,
                     stage="extract", key=key, error_type=type(error).__name__)
                raise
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
                emit("item.failed", pipeline="jackets", language=language, region=region, locale=locale,
                     stage=stage, key=key, error_type=type(error).__name__)
                # A retained thumbnail belongs to its original snapshot, not the new PNG.
                if old:
                    held = old.get("previous_music")
                    if "music" in old:
                        held = {field: old[field] for field in ("source", "fallback", "music")}
                    if held and (not held["fallback"] or self.allow_tw_ja):
                        entry["previous_music"] = held
            except Exception as error:
                emit("item.failed", pipeline="jackets", language=language, region=region, locale=locale,
                     stage="music", key=key, error_type=type(error).__name__)
                raise
            entries[key] = entry

        total = len(plan["items"])
        emit("plan.ready", pipeline="jackets", language=language, region=region, locale=locale,
             stage="items", total=total, unchanged=unchanged)
        for index, item in enumerate(plan["items"], 1):
            produce(item, plan["source"])
            if index % 250 == 0 or index == total:
                emit("progress", pipeline="jackets", language=language, region=region, locale=locale,
                     stage="items", current=index, total=total, failures=len(failures))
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
