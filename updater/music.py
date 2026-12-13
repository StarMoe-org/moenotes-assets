"""Offline nnnotes converters. No catalog, Unity or network calls here."""
import json
from importlib.metadata import version

from nnnotes import deckdata, musicdata

from .publication import IntegrityError, checked_hash, digest, encode


class MusicError(ValueError):
    pass


def bindings(tables):
    songs = tables["MasterLiveMusic"]
    rows = tables["MasterLiveMusicScore"]
    scores = {r["_id"]: r for r in rows}
    if not songs or len(scores) != len(rows) or len({m["_id"] for m in songs}) != len(songs):
        raise MusicError("Empty music or duplicate master ID")
    required = {}
    for song in songs:
        for difficulty in musicdata.DIFFICULTIES:
            sid = song.get(f"_{difficulty}ID")
            if sid:
                if type(sid) is not int or sid not in scores:
                    raise MusicError("Missing score row")
                required[sid] = scores[sid]
    if not required:
        raise MusicError("No charts in master data")
    return required


def canonical(value):
    # Same binary32 number formatting, field order and trailing LF as musicdata.export.
    return deckdata.encode(deckdata._value(value, "music data"))


def metadata(origin, snapshot):
    return dict(region=origin["region"], client={"versionName": origin.get("client_version")},
                catalog={"resourceVersion": origin["resource_version"], "sha256": origin["catalog_sha256"],
                         "resourceHash": origin.get("resource_hash")},
                master_source=snapshot.source, master_version=snapshot.version)


def check_document(data, origin, snapshot, facts):
    doc = json.loads(data)
    provenance = doc["provenance"]
    catalog = provenance["catalog"]
    if (doc["format"] != musicdata.FORMAT or provenance["region"] != origin["region"]
            or provenance["master"]["version"] != snapshot.version
            or catalog["sha256"] != origin["catalog_sha256"]
            or catalog["resourceVersion"] != origin["resource_version"]
            or catalog.get("resourceHash") != origin.get("resource_hash")):
        raise MusicError("Unexpected music document provenance")
    rows = sorted(snapshot.tables["MasterLiveMusic"], key=lambda row: row["_id"])
    if len(doc["songs"]) != len(rows):
        raise MusicError("Incomplete song list")
    for row, song in zip(rows, doc["songs"], strict=True):
        expected = [{"difficulty": d, **facts[row[f"_{d}ID"]], "deck": None}
                    for d in musicdata.DIFFICULTIES if row.get(f"_{d}ID")]
        if song["id"] != row["_id"] or song["charts"] != expected:
            raise MusicError("Music document does not match its charts")


class MusicEncoder:
    def __init__(self):
        versions = {name: version(name) for name in ("nnnotes", "numpy")}
        if versions["nnnotes"] != "0.2.7":
            raise RuntimeError("Install updater/requirements.txt")
        self.recipe = {"stage": "nnnotes.musicdata.chart_facts/1", **versions}
        self.document_recipe = {"stage": "nnnotes.musicdata.build/1", "format": musicdata.FORMAT,
                                "facts": self.recipe, "deck": False, "bgm": False, "full": False}

    def task(self, row, key, sha):
        return dict(recipe=self.recipe, key=key, input=checked_hash(sha), row=digest(encode(row)))

    def facts(self, row, key, raw):
        return canonical(musicdata.chart_facts(row, key, raw))

    def build(self, origin, snapshot, facts):
        # nnnotes.build doesn't accept precomputed facts. Let it build all non-chart fields,
        # then reattach the original master rows and ordered difficulties without reparsing scores.
        tables = snapshot.tables
        songs = {song["_id"]: song for song in tables["MasterLiveMusic"]}
        columns = {f"_{d}ID" for d in musicdata.DIFFICULTIES}
        metadata_rows = [{k: v for k, v in song.items() if k not in columns} for song in songs.values()]
        doc = musicdata.build({**tables, "MasterLiveMusic": metadata_rows}, snapshot.shas, None, None,
                              **metadata(origin, snapshot))
        for song in doc["songs"]:
            row = songs[song["id"]]
            song["master"]["MasterLiveMusic"] = row
            for difficulty in musicdata.DIFFICULTIES:
                sid = row.get(f"_{difficulty}ID")
                if sid:
                    song["charts"].append({"difficulty": difficulty, **facts[sid], "deck": None})
        return canonical(doc)


def decode_facts(record, data, sid):
    facts = json.loads(data)
    if facts["scoreId"] != sid or facts["asset"] != {"key": record["key"], "sha256": record["input"]}:
        raise IntegrityError("Facts are not bound to their chart")
    return facts
