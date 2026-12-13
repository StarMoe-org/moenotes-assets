import json
from pathlib import Path

from nnnotes import deckdata, replaydata

from .publication import IntegrityError, digest


TYPES = {".json": "application/json", ".wasm": "application/wasm", ".js": "text/javascript"}
ENGINES = (("engine", "replay", "engine"), ("recommendEngine", "recommend", "recommend"))


def reference(files, count):
    sha = digest(files["manifest.json"])
    return dict(format=replaydata.FORMAT, manifestUrl=f"replay/{sha}/manifest.json", sha256=sha, charts=count)


def validate_files(files, pointer, songs):
    def require(condition):
        if not condition:
            raise IntegrityError("Replay bundle does not match its inputs")

    seen = {"manifest.json"}

    def resource(ref, path):
        data = files.get(path)
        require(data and ref["url"] == path and ref["bytes"] == len(data) and ref["sha256"] == digest(data))
        seen.add(path)
        return data

    expected = {}
    for song in songs:
        ms = song["bgm"]["length"]["lengthMs"]
        require(type(ms) is int and ms > 0)
        for chart in song["charts"]:
            sid = chart["scoreId"]
            require(type(sid) is int and sid > 0 and sid not in expected)
            expected[sid] = ms, chart["asset"]
    require(expected and "manifest.json" in files and pointer == reference(files, len(expected)))
    manifest = json.loads(files["manifest.json"])
    require(manifest["format"] == replaydata.FORMAT and manifest["deckData"]["format"] == deckdata.DECK_FORMAT)
    deck = json.loads(resource(manifest["deckData"], "deck-data.json"))
    require(deck["format"] == deckdata.DECK_FORMAT and deck["master"])
    provenance = deck["provenance"]
    require(provenance["replay"]["musicLengthsMs"] == {str(k): v[0] for k, v in expected.items()})
    labels = json.loads(resource(manifest["snapLabels"], "snap-labels.json"))
    require(labels["format"] == manifest["snapLabels"]["format"] == replaydata.LABEL_FORMAT
            and labels["region"] == provenance["region"] and labels["masterVersion"] == provenance["master"]["version"])
    for table in replaydata.LABEL_TABLES:
        require(labels["tables"][table]["sha256"] == provenance["master"]["tables"][table]["sha256"])
    require(len(manifest["charts"]) == len(expected) and [r["scoreId"] for r in deck["charts"]] == sorted(expected))
    for ref, record in zip(manifest["charts"], deck["charts"], strict=True):
        sid = record["scoreId"]
        ms, asset = expected[sid]
        chart = json.loads(resource(ref, f"charts/{sid}.json"))
        require(ref["scoreId"] == chart["scoreId"] == sid and chart["format"] == replaydata.CHART_FORMAT
                and ref["musicLengthMs"] == chart["musicLengthMs"] == ms and chart["chart"] == record
                and record["asset"] == asset and ref["assetSha256"] == asset["sha256"]
                and ref["noteCount"] == len(record["notes"]["id"]))
    for field, module, prefix in ENGINES:
        engine = manifest.get(field)
        if engine is None:
            continue
        require(manifest["engine"] and engine["model"] == provenance["deck"])
        build = json.loads(resource(engine["build"], f"{prefix}/build-info.json"))
        require(build["kind"] == "wasm" and build["module"] == module and build["commit"] == engine["model"]["commit"])
        for kind, suffix in (("js", ".js"), ("wasm", "_bg.wasm")):
            name = f"ournotes_{module}_wasm{suffix}"
            resource(engine[kind], f"{prefix}/{name}")
            require(build["files"][f"web/{name}"] == engine[kind]["sha256"])
    require(seen == files.keys())
    return provenance


class Replay:
    def __init__(self, deck, engine=None, recommend=None):
        self.engine, self.recommend = engine, recommend
        files = {}
        for source, (_, module, prefix) in zip((engine, recommend), ENGINES, strict=True):
            if source is not None:
                replaydata._package(files, source, deck.info(), module, prefix)
        self.recipe = dict(stage="nnnotes.replaydata.bundle/2", engines={k: digest(v) for k, v in files.items()})

    def build(self, pub, data, snapshot, records):
        doc = json.loads(data, parse_float=deckdata._Num)
        labels = replaydata.labels(snapshot.tables, snapshot.shas, doc["provenance"])
        full = dict(doc, master=deckdata.master_subset(snapshot.tables), charts=records)
        files, manifest = replaydata.bundle(full, self.engine, self.recommend, label_source=labels)
        if any(digest(files[name]) != sha for name, sha in self.recipe["engines"].items()):
            raise IntegrityError("Engine package changed during build")
        doc["replay"] = reference(files, len(manifest["charts"]))
        validate_files(files, doc["replay"], doc["songs"])
        refs = {name: pub.blob(raw, TYPES[Path(name).suffix]) for name, raw in files.items()}
        return deckdata.encode(doc), refs
