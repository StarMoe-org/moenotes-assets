import gzip
import io
import json
import time
import zlib

from nnnotes import deckdata

from . import demand
from .bgm import CueSheets, validate_bgm
from .diagnostics import debug_fail_fast_limit, emit
from .master import MasterError
from .music import bindings, check_document, decode_facts
from .music_compact import (
    COMPACT_RECIPE,
    build_music_facts,
    build_music_master,
    build_music_metrics,
    compute_range_judged,
    validate_music_facts,
    validate_music_master,
    validate_music_metrics,
)
from .pipeline import SOURCES, Pipeline, check_file, check_inputs, publish_results
from .publication import IntegrityError, Snapshot, checked_hash, digest, encode, object_key
from .replay import validate_files
from .source import SourceError


PREFIX = "Live/MusicScore/"
JSON = "application/json"
GZIP = "application/gzip"
SUS = "text/plain; charset=utf-8"
EXTENSIONS = {JSON: ".json", SUS: ".sus"}
CONVERSION_ERRORS = (ValueError, TypeError, KeyError, IndexError, ArithmeticError, zlib.error)


def score_file(key, files):
    if len(files) != 1:
        raise IntegrityError("Expected a single decoded score")
    name, ref = next(iter(files.items()))
    suffix = EXTENSIONS.get(ref["media_type"])
    if not suffix or name != key.rsplit("/", 1)[-1] + suffix:
        raise IntegrityError("Unexpected score name or media type")
    return ref


def check_score(data, media_type):
    if not data or len(data) > 64 << 20:
        raise IntegrityError("Invalid decoded score size")
    try:
        text = data.decode("utf-8")
        if media_type == SUS:
            if not text.startswith("#TITLE "):
                raise IntegrityError("Missing SUS title header")
        elif not isinstance(json.loads(text), dict):
            raise IntegrityError("Expected a JSON score object")
    except (ValueError, RecursionError) as error:
        raise IntegrityError("Invalid score text") from error


def check_pair(raw, decoded):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            if stream.read(len(decoded) + 1) != decoded:
                raise IntegrityError("Score does not match the original TextAsset")
    except (OSError, EOFError, zlib.error) as error:
        raise IntegrityError("Invalid score compression") from error


def original(asset):
    return asset.get("raw") or next(iter(asset["files"].values()))


def validated_facts(pub, records):
    facts = {}
    missing = {}
    for sid, record in records.items():
        previous = demand.receipt(pub.store, "facts", [sid, record])
        if previous is not None:
            facts[sid] = previous
        else:
            missing[sid] = record
    demand.require_refs(pub, (record["file"] for record in missing.values()), "score-facts-validation")
    for sid, record in missing.items():
        fact = decode_facts(record, pub.load(record["file"]), int(sid))
        facts[sid] = fact
        demand.remember(pub.store, "facts", [sid, record], fact)
    return facts


def document_task(scope):
    origin = scope["source"]
    catalog = {field: origin.get(field) for field in ("region", "client_version", "resource_version",
                                                     "resource_hash", "catalog_sha256")}
    inputs = {sid: [rec["identity"], rec["file"]["sha256"]] for sid, rec in scope["facts"].items()}
    task = dict(recipe=scope["recipe"], catalog=catalog, master=scope["master"], charts=digest(encode(inputs)))
    if scope["recipe"]["bgm"]:
        task["bgm"] = digest(encode(scope["bgm"]["lengths"]))
    return task


def _replay_sha(record):
    """Return the replay manifest digest bound by a prior document record, when available."""
    if not isinstance(record, dict):
        return None
    candidates = []
    replay_files = record.get("replay_files")
    if isinstance(replay_files, dict):
        manifest = replay_files.get("manifest.json")
        if isinstance(manifest, dict):
            candidates.append(manifest.get("sha256"))
    summary = record.get("summary")
    if isinstance(summary, dict) and isinstance(summary.get("replay"), dict):
        candidates.append(summary["replay"].get("sha256"))
    for value in candidates:
        try:
            return checked_hash(value)
        except IntegrityError:
            continue
    return None


class ScorePublication(Snapshot):
    collection = "scores"
    format = "moenotes.scores/1"
    current = "published/scores/current.json"

    def verify(self, record):
        super().verify(record)
        if "replay" in record.get("recipe", {}):
            doc = json.loads(self.load(record["file"]))
            files = {name: self.load(ref) for name, ref in record["replay_files"].items()}
            provenance = validate_files(files, doc["replay"], doc["songs"])
            if dict(doc["provenance"], replay=provenance["replay"]) != provenance:
                raise IntegrityError("Replay and music provenance differ")

    def validate(self, languages, verify, changed):
        pairs = set()
        for language, scope in languages.items():
            origin = scope["source"]
            if (origin["region"], origin["locale"]) != SOURCES[language]:
                raise IntegrityError("Inconsistent score scope")
            for key, entry in scope["entries"].items():
                asset = entry["asset"]
                file = score_file(key, asset["files"])
                if "raw" in asset and asset["raw"]["media_type"] != GZIP:
                    raise IntegrityError("Invalid score input")
                if "retained_from" in entry and key not in scope["failures"]:
                    raise IntegrityError("Unmarked stale score")
                if verify or (changed and "retained_from" in entry):
                    if asset["identity"] not in pairs:
                        decoded = self.load(file)
                        check_score(decoded, file["media_type"])
                        if "raw" in asset:
                            check_pair(self.load(asset["raw"]), decoded)
                        pairs.add(asset["identity"])
            for sid, fact in scope["facts"].items():
                entry = scope["entries"].get(fact["key"])
                if not entry or "retained_from" in entry or original(entry["asset"])["sha256"] != fact["input"]:
                    raise IntegrityError("Stats reference a different score")
                if verify and object_key(fact["file"]) not in self.verified:
                    decode_facts(fact, self.load(fact["file"]), int(sid))
            if scope["recipe"]["bgm"]:
                validate_bgm(self, scope["bgm"], verify)
            if "document" in scope:
                doc = scope["document"]
                if not scope["facts"] or doc["identity"] != digest(encode(document_task(scope))):
                    raise IntegrityError("Music document inputs differ")
                if verify:
                    self.verify(doc)
            if "compact" in scope:
                compact = scope["compact"]
                if not isinstance(compact, dict) or compact.get("recipe") != COMPACT_RECIPE:
                    raise IntegrityError("Invalid compact music recipe")
                for field, validator in (("metrics", validate_music_metrics), ("facts", validate_music_facts),
                                         ("master", validate_music_master)):
                    ref = compact.get(field)
                    if (not isinstance(ref, dict) or ref.get("media_type") != JSON
                            or type(ref.get("bytes")) is not int or ref["bytes"] <= 0):
                        raise IntegrityError("Invalid compact blob reference")
                    checked_hash(ref.get("sha256"))
                    if verify:
                        validator(self.load(ref))
            if "previous_document" in scope and (verify or changed):
                self.verify(scope["previous_document"])


class ScoreUpdater(Pipeline):
    def __init__(self, store, master, encoder, *, verify=False):
        super().__init__(ScorePublication(store), verify)
        self.master = master
        self.encoder = encoder
        self.metrics.clear()
        self.metrics.update(score_hits=0, facts_hits=0, document_hits=0, conversions=0, documents=0)
        self.metrics.update(deck_runs=0, deck_hits=0)
        self.cues = CueSheets(self) if encoder.bgm else None
        if self.cues:
            self.metrics.update(acb_hits=0, bgm_reads=0)
        self.measurements = {}
        self.records = {}
        self.compacts = {}
        self.assets = {}
        self.facts = {}
        self.documents = {}
        self.converted = {}
        for scope in self.pub.languages.values():
            for entry in scope["entries"].values():
                asset = entry["asset"]
                self.assets[asset["identity"]] = asset
            for fact in scope["facts"].values():
                self.facts[fact["identity"]] = fact
            for field in ("document", "previous_document"):
                if field in scope:
                    doc = scope[field]
                    self.documents[doc["identity"]] = doc

    def extract(self, source, item):
        identity = checked_hash(item["identity"])
        asset = self.cached("score", identity, self.assets)
        if asset:
            return asset
        result = source.extract(item["key"])
        inputs = check_inputs(item, result)
        if len(result["files"]) != 1:
            raise IntegrityError("Unexpected score file count")
        file = result["files"][0]
        score_file(item["key"], {file["name"]: file})
        data = check_file(file)
        check_score(data, file["media_type"])
        raw = result.get("raw")
        if raw:
            if raw["media_type"] != GZIP:
                raise IntegrityError("Expected a gzip TextAsset")
            check_pair(check_file(raw), data)
        record = dict(identity=identity, profile=item["profile"], inputs=inputs,
                      files={file["name"]: self.pub.blob(data, file["media_type"])})
        if raw:
            record["raw"] = self.pub.blob(raw["data"], GZIP)
        self.assets[identity] = self.pub.checkpoint("score", identity, record)
        return record

    def language(self, source, language, previous):
        region, locale = SOURCES[language]
        prior = previous.get("entries", {})
        retry_base = any(f["stage"] == "extract" for f in previous.get("failures", {}).values())
        known = previous.get("source", {}).get("probe") if not retry_base else None
        emit("plan.start", pipeline="scores", language=language, region=region, locale=locale, stage="scores")
        plan = source.plan_scores(region, locale, known)
        entries, failures = {}, {}
        if plan.get("unchanged"):
            if not known or previous["source"]["metadata_region"] != plan["metadata_region"]:
                raise IntegrityError("Missing or mismatched prior score plan")
            origin = previous["source"].copy()
            entries = prior
            self.metrics["score_hits"] += len(entries)
            emit("plan.unchanged", pipeline="scores", language=language, region=region, locale=locale,
                 stage="scores", total=len(entries))
        else:
            origin = plan["source"].copy()
            if (origin["region"], origin["locale"]) != (region, locale):
                raise IntegrityError("Score catalog scope mismatch")
            checked_hash(origin["catalog_sha256"])
            keys = [i["key"] for i in plan["items"]]
            if not keys or len(keys) != len(set(keys)) or not all(k.startswith(PREFIX) for k in keys):
                raise IntegrityError("Invalid score inventory")
            total = len(plan["items"])
            emit("plan.ready", pipeline="scores", language=language, region=region, locale=locale,
                 stage="scores", total=total)
            for index, item in enumerate(plan["items"], 1):
                key = item["key"]
                try:
                    if item.get("error"):
                        raise SourceError(item["error"])
                    entries[key] = {"asset": self.extract(source, item)}
                except SourceError as error:
                    failures[key] = dict(stage="extract", error=str(error))
                    emit("item.failed", pipeline="scores", language=language, region=region, locale=locale,
                         stage="score.extract", key=key, error_type=type(error).__name__)
                    if key in prior:
                        old = prior[key]
                        entries[key] = dict(asset=old["asset"], retained_from=old.get("retained_from", previous["source"]))
                    failure_limit = debug_fail_fast_limit()
                    if failure_limit is not None and sum(failure.get("stage") == "extract" for failure in failures.values()) >= failure_limit:
                        emit("diagnostic.fail-fast", pipeline="scores", language=language, region=region,
                             locale=locale, stage="score.extract", count=failure_limit, total=total,
                             reason="sample limit reached; publication skipped")
                        raise IntegrityError(f"Diagnostic fail-fast after {failure_limit} score source failures") from error
                except Exception as error:
                    emit("item.failed", pipeline="scores", language=language, region=region, locale=locale,
                         stage="score.extract", key=key, error_type=type(error).__name__)
                    raise
                if index % 25 == 0 or index == total:
                    emit("progress", pipeline="scores", language=language, region=region, locale=locale,
                         stage="score.extract", current=index, total=total, failures=len(failures))
        self.planned.add(origin["metadata_region"])
        origin.update(master_version=plan.get("master_version"), client_version=plan.get("client_version"))
        return self.derive(language, previous, origin, entries, failures, source=source)

    def fact(self, row, key, asset):
        ref = original(asset)
        task = self.encoder.task(row, key, ref["sha256"])
        identity = digest(encode(task))
        cached = self.cached("facts", identity, self.facts)
        if cached:
            return cached
        demand.require_refs(self.pub, [ref], "score-reconvert-new-input")
        raw = self.pub.load(ref)
        self.metrics["conversions"] += 1
        data = self.encoder.facts(row, key, raw)
        self.converted[identity] = decode_facts(task, data, row["_id"])
        record = dict(task, identity=identity, file=self.pub.blob(data, JSON))
        self.facts[identity] = self.pub.checkpoint("facts", identity, record)
        return record

    def _restore_runtime(self, scope, facts):
        # A deck run consumes every current chart. Recover matching parsed records from
        # the previous replay deck only if an actual full model/replay build needs them.
        wanted = {}
        for sid, item in facts.items():
            asset = item["asset"]
            key = asset["key"]
            identity = sid, key, asset["sha256"]
            ref = original(scope["entries"][key]["asset"])
            if identity not in self.records and not (self.pub.store._root / object_key(ref)).is_file():
                wanted[identity] = ref
        for prior_language, prior in self.pub.languages.items():
            if not wanted or prior.get("recipe", {}).get("facts") != scope["recipe"].get("facts"):
                continue
            prior_document = prior.get("document") if isinstance(prior.get("document"), dict) else {}
            prior_replay_files = prior_document.get("replay_files")
            deck = (prior_replay_files.get("deck-data.json")
                    if isinstance(prior_replay_files, dict) else None)
            matched = {identity for identity in wanted if prior.get("facts", {}).get(str(identity[0]), {}).get("input") == identity[2]}
            if not deck or len(matched) < 2:
                continue
            replay_sha = _replay_sha(prior_document)
            public_urls = ({object_key(deck): f"music/{prior_language}/replay/{replay_sha}/deck-data.json"}
                           if replay_sha else None)
            demand.require_refs(self.pub, [deck], "score-model-rebuild-runtime-records",
                                public_urls=public_urls)
            for chart in json.loads(self.pub.load(deck))["charts"]:
                asset = chart["asset"]
                identity = chart["scoreId"], asset["key"], asset["sha256"]
                if identity in matched:
                    self.records[identity] = chart
                    wanted.pop(identity, None)
        demand.require_refs(self.pub, wanted.values(), "score-model-rebuild-unavailable-records")

    def runtime(self, scope, facts):
        records = []
        total = len(facts)
        if demand.enabled(self.pub.store):
            self._restore_runtime(scope, facts)
        for index, sid in enumerate(sorted(facts), 1):
            asset = facts[sid]["asset"]
            key = asset["key"]
            identity = sid, key, asset["sha256"]
            if identity not in self.records:
                raw = self.pub.load(original(scope["entries"][key]["asset"]))
                try:
                    self.records[identity] = deckdata.chart_record(sid, key, raw)
                except Exception as error:
                    emit("item.failed", pipeline="scores", region=scope["source"]["region"],
                         locale=scope["source"]["locale"], stage="deck.chart_record", key=key,
                         error_type=type(error).__name__)
                    raise
            records.append(self.records[identity])
            if index % 25 == 0 or index == total:
                emit("progress", pipeline="scores", region=scope["source"]["region"],
                     locale=scope["source"]["locale"], stage="deck.chart_record", current=index, total=total)
        return records

    def measure(self, task, scope, snapshot, facts):
        # Catalog hashes and locale differ even when all model inputs are identical.
        recipe = dict(task["recipe"], bgm=False)
        recipe.pop("replay", None)
        identity = digest(encode(dict(recipe=recipe, master=task["master"], charts=task["charts"])))
        cached = self.cached("deck", identity, self.measurements)
        if cached:
            emit("stage.cache-hit", pipeline="scores", region=scope["source"]["region"],
                 locale=scope["source"]["locale"], stage="deck")
            demand.require_refs(self.pub, [cached["file"]], "score-deck-result")
            data = self.pub.load(cached["file"])
            return json.loads(data, parse_float=deckdata._Num), None
        started = time.monotonic()
        emit("stage.start", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="deck")
        self.metrics["deck_runs"] += 1
        try:
            records = self.runtime(scope, facts)
            result = self.encoder.measure(scope["source"], snapshot, records)
        except Exception as error:
            emit("stage.failed", pipeline="scores", region=scope["source"]["region"],
                 locale=scope["source"]["locale"], stage="deck", error_type=type(error).__name__,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            raise
        emit("stage.done", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="deck", count=len(records),
             elapsed_ms=int((time.monotonic() - started) * 1000))
        return result, identity

    def document(self, scope, snapshot):
        task = document_task(scope)
        identity = digest(encode(task))
        cached = self.cached("document", identity, self.documents)
        if cached:
            emit("stage.cache-hit", pipeline="scores", region=scope["source"]["region"],
                 locale=scope["source"]["locale"], stage="document")
            return cached
        emit("stage.start", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="document")
        facts = {}
        pending = {sid: record for sid, record in scope["facts"].items() if record["identity"] not in self.converted}
        restored = validated_facts(self.pub, pending)
        for sid, record in scope["facts"].items():
            key = record["identity"]
            if key not in self.converted:
                self.converted[key] = restored[sid]
            facts[int(sid)] = self.converted[key]
        stats = pending = None
        if self.encoder.deck:
            stats, pending = self.measure(task, scope, snapshot, facts)
        lengths = scope.get("bgm", {}).get("lengths")
        started = time.monotonic()
        emit("stage.start", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="music.document")
        data = self.encoder.build(scope["source"], snapshot, facts, stats, lengths)
        check_document(data, scope["source"], snapshot, facts, self.encoder.deck, lengths)
        emit("stage.done", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="music.document", count=len(facts),
             elapsed_ms=int((time.monotonic() - started) * 1000))
        if pending:
            ref = self.pub.blob(deckdata.encode(stats), JSON)
            self.measurements[pending] = self.pub.checkpoint("deck", pending, dict(identity=pending, file=ref))
        if self.encoder.replay:
            started = time.monotonic()
            emit("stage.start", pipeline="scores", region=scope["source"]["region"],
                 locale=scope["source"]["locale"], stage="replay.bundle")
            records = self.runtime(scope, facts)
            try:
                data, files = self.encoder.replay.build(self.pub, data, snapshot, records)
            except Exception as error:
                emit("stage.failed", pipeline="scores", region=scope["source"]["region"],
                     locale=scope["source"]["locale"], stage="replay.bundle", error_type=type(error).__name__,
                     elapsed_ms=int((time.monotonic() - started) * 1000))
                raise
            emit("stage.done", pipeline="scores", region=scope["source"]["region"],
                 locale=scope["source"]["locale"], stage="replay.bundle", count=len(files),
                 elapsed_ms=int((time.monotonic() - started) * 1000))
        self.metrics["documents"] += 1
        doc = json.loads(data)
        record = dict(task, identity=identity, file=self.pub.blob(data, JSON),
                      summary=dict(provenance=doc["provenance"], replay=doc.get("replay"),
                                   songs=len(doc["songs"]),
                                   jackets=sorted({song["jacket"] for song in doc["songs"]})))
        if self.encoder.replay:
            record["replay_files"] = files
        if self.encoder.deck and lengths is not None:
            record["compact"] = self.compact_refs(data, scope, facts)
        self.documents[identity] = self.pub.checkpoint("document", identity, record)
        emit("stage.done", pipeline="scores", region=scope["source"]["region"],
             locale=scope["source"]["locale"], stage="document")
        return record

    def compact_refs(self, data, scope, facts):
        """Build the three compact store blobs from the verified full document and cached chart records."""
        sha = digest(data)
        cached = self.compacts.get(sha)
        if cached is not None:
            return cached
        doc = json.loads(data)
        records = self.runtime(scope, facts)
        deck_ranges = {c["scoreId"]: ((c.get("deck") or {}).get("ranges") or [])
                       for song in doc["songs"] for c in song["charts"]}
        range_judged = compute_range_judged(records, deck_ranges)
        compact = {
            "recipe": COMPACT_RECIPE,
            "metrics": self.pub.blob(build_music_metrics(doc, range_judged), JSON),
            "facts": self.pub.blob(build_music_facts(doc, range_judged), JSON),
            "master": self.pub.blob(build_music_master(doc), JSON),
        }
        self.compacts[sha] = compact
        return compact

    def derive(self, language, previous, origin, entries, failures, *, source=None, offline=False):
        scope = dict(source=origin, entries=entries, facts={}, failures=failures, recipe=self.encoder.document_recipe)
        try:
            emit("stage.start", pipeline="scores", language=language, region=origin["region"],
                 locale=origin["locale"], stage="master.verify")
            scope["master"] = self.master.describe(origin)
            emit("stage.done", pipeline="scores", language=language, region=origin["region"],
                 locale=origin["locale"], stage="master.verify")
            if offline and "document" in previous:
                old = previous["master"]
                current = scope["master"]
                if old != dict(current, files=old["files"]) or not old["files"].items() <= current["files"].items():
                    raise MasterError("Offline mirror differs from the published music snapshot")
            if self.cues:
                emit("stage.start", pipeline="scores", language=language, region=origin["region"],
                     locale=origin["locale"], stage="bgm")
                try:
                    scope["bgm"] = self.cues.prepare(source, origin, previous, scope["master"])
                except SourceError as error:
                    emit("stage.failed", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="bgm", error_type=type(error).__name__)
                    raise IntegrityError("BGM source failed before publication") from error
                except Exception as error:
                    emit("stage.failed", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="bgm", error_type=type(error).__name__)
                    raise
                emit("stage.done", pipeline="scores", language=language, region=origin["region"],
                     locale=origin["locale"], stage="bgm", count=len(scope["bgm"]["sheets"]))
            if (not failures and not previous.get("failures") and "document" in previous
                    and all(scope.get(k) == previous.get(k) for k in ("source", "master", "recipe", "entries", "bgm"))):
                self.metrics["facts_hits"] += len(previous["facts"])
                self.metrics["document_hits"] += 1
                return previous
            emit("stage.start", pipeline="scores", language=language, region=origin["region"],
                 locale=origin["locale"], stage="master.load")
            snapshot = self.master.load(origin)
            rows = bindings(snapshot.tables)
            emit("stage.done", pipeline="scores", language=language, region=origin["region"],
                 locale=origin["locale"], stage="master.load", count=len(rows))
        except (MasterError, KeyError, ValueError, TypeError) as error:
            emit("stage.failed", pipeline="scores", language=language, region=origin["region"],
                 locale=origin["locale"], stage="master", error_type=type(error).__name__)
            if offline or self.encoder.deck or self.cues:
                raise
            failures["$master"] = dict(stage="master", error=type(error).__name__)
        else:
            total = len(rows)
            emit("stage.start", pipeline="scores", language=language, region=origin["region"], locale=origin["locale"],
                 stage="facts", total=total)
            for index, (sid, row) in enumerate(rows.items(), 1):
                key = f"score:{sid}"
                try:
                    key = deckdata.chart_key(row["_musicScoreTextFileName"])
                    if key not in entries or "retained_from" in entries[key]:
                        failures.setdefault(key, dict(stage="facts", error="MissingScore"))
                    elif score_file(key, entries[key]["asset"]["files"])["media_type"] != JSON:
                        failures[key] = dict(stage="facts", error="UnsupportedScoreFormat")
                    else:
                        scope["facts"][str(sid)] = self.fact(row, key, entries[key]["asset"])
                except CONVERSION_ERRORS as error:
                    failures[key] = dict(stage="facts", error=type(error).__name__)
                    emit("item.failed", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="facts", key=key, error_type=type(error).__name__)
                if index % 25 == 0 or index == total:
                    emit("progress", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="facts", current=index, total=total,
                         failures=len(failures))
            if len(scope["facts"]) == len(rows):
                try:
                    emit("stage.start", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="document")
                    scope["document"] = self.document(scope, snapshot)
                    if "compact" in scope["document"]:
                        scope["compact"] = scope["document"]["compact"]
                    emit("stage.done", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage="document")
                except CONVERSION_ERRORS as error:
                    stage = "Deck" if self.encoder.deck else "Replay" if self.encoder.replay else "Music"
                    emit("stage.failed", pipeline="scores", language=language, region=origin["region"],
                         locale=origin["locale"], stage=stage.lower(), error_type=type(error).__name__)
                    if self.encoder.deck or self.cues:
                        raise IntegrityError(f"{stage} conversion failed before publication") from error
                    failures["$document"] = dict(stage="document", error=type(error).__name__)
        if "document" not in scope:
            if self.encoder.deck or self.cues:
                raise IntegrityError("Deck and BGM modes require all referenced charts")
            held = previous.get("document") or previous.get("previous_document")
            if held:
                scope["previous_document"] = held
        self.failures.extend(dict(language=language, key=k, **v) for k, v in failures.items())
        return scope

    def verify_source(self):
        self.master.verify()

    def replay(self, languages=None):
        result = self.pub.languages.copy()
        selected = dict.fromkeys(languages or result)
        if not selected or not selected.keys() <= result.keys():
            raise IntegrityError("Offline replay needs an existing score snapshot")
        for language in selected:
            scope = result[language]
            failures = {k: v for k, v in scope["failures"].items() if v["stage"] == "extract"}
            self.metrics["score_hits"] += len(scope["entries"])
            result[language] = self.derive(language, scope, scope["source"], scope["entries"], failures, offline=True)
        report = publish_results([(self, result)])[self.pub.collection]
        return dict(downloads=0, download_bytes=0, extractions=0, **report)
