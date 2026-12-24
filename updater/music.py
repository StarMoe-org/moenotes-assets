"""Offline nnnotes converters. No catalog, Unity or network calls here."""
import json
from importlib.metadata import version

from nnnotes import deckdata, musicdata

from .bgm import music_sounds
from .publication import IntegrityError, checked_hash, digest, encode


LENGTH_FIELDS = ("lengthMs", "samples", "sampleRate", "durationMs")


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


def check_document(data, origin, snapshot, facts, deck=None, lengths=None):
    doc = json.loads(data)
    provenance = doc["provenance"]
    catalog = provenance["catalog"]
    if (doc["format"] != musicdata.FORMAT or provenance["region"] != origin["region"]
            or provenance["master"]["version"] != snapshot.version
            or provenance["master"]["tables"] != {t: {"sha256": sha} for t, sha in snapshot.shas.items()}
            or catalog["sha256"] != origin["catalog_sha256"]
            or catalog["resourceVersion"] != origin["resource_version"]
            or catalog.get("resourceHash") != origin.get("resource_hash")):
        raise MusicError("Unexpected music document provenance")
    if provenance["deck"] != (deck.info() if deck else None):
        raise MusicError("Unexpected deck model")
    if deck:
        if (doc["deck"]["gekisouAptitude"] is not None) != deck.aptitude:
            raise MusicError("Unexpected aptitude mode")
    elif doc["deck"] is not None:
        raise MusicError("Unexpected deck statistics")
    rows = sorted(snapshot.tables["MasterLiveMusic"], key=lambda row: row["_id"])
    if len(doc["songs"]) != len(rows):
        raise MusicError("Incomplete song list")
    sounds = music_sounds(snapshot.tables) if lengths is not None else None
    for row, song in zip(rows, doc["songs"], strict=True):
        expected = []
        for d in musicdata.DIFFICULTIES:
            sid = row.get(f"_{d}ID")
            if not sid:
                continue
            stats = song["charts"][len(expected)]["deck"] if deck else None
            if deck and (not isinstance(stats, dict) or not set(musicdata.DECK_CHART_KEYS) <= stats.keys()
                         or not deck.aptitude and stats["gekisouAptitude"] is not None):
                raise MusicError("Incomplete deck statistics")
            expected.append({"difficulty": d, **facts[sid], "deck": stats})
        if lengths is not None:
            sheet, cue = sounds[row["_musicSoundID"]]
            expected_bgm = dict(soundId=row["_musicSoundID"], cueSheet=sheet, cue=cue, length=lengths[sheet][cue])
            if song["bgm"] != expected_bgm:
                raise MusicError("Unexpected BGM binding or length")
        if song["id"] != row["_id"] or song["charts"] != expected:
            raise MusicError("Music document does not match its charts")


def attach_deck(doc, snapshot, deck, stats):
    tables = snapshot.tables
    charts = [c for song in doc["songs"] for c in song["charts"]]
    if (stats["format"] != musicdata.DECK_STATS_FORMAT or
            [c["scoreId"] for c in stats["charts"]] != sorted({c["scoreId"] for c in charts})):
        raise MusicError("Deck statistics do not match the requested charts")
    by_id = {c["scoreId"]: c for c in stats["charts"]}
    aptitude = musicdata.Aptitude(tables, doc["gekisouCatalog"])
    header = aptitude.check_header(stats.get("gekisouAptitude"), stats["kinds"], stats["model"])
    if (header is not None) != deck.aptitude:
        raise MusicError("Unexpected aptitude mode")
    plain = header["plainKind"] if header is not None else None
    for song in doc["songs"]:
        bonuses = musicdata.rank_bonus_percents(tables["MasterLiveGekisouRankingScoreBonus"], song["gekisouMissions"])
        for chart in song["charts"]:
            chart["deck"] = musicdata.chart_deck(song, chart, by_id[chart["scoreId"]], len(stats["kinds"]),
                                                 bonuses, deck.seeds, aptitude, plain)
    doc["deck"] = dict(model=stats["model"], kinds=stats["kinds"], gekisouAptitude=header)
    doc["provenance"]["deck"] = deck.info()
    doc["provenance"]["master"]["tables"] = {t: {"sha256": sha} for t, sha in snapshot.shas.items()}


class MusicEncoder:
    def __init__(self, deck=None, *, bgm=False, replay=None):
        self.deck = deck
        self.bgm = bgm
        if replay and not (deck and bgm):
            raise MusicError("Replay requires deck statistics and real BGM lengths")
        self.replay = replay
        versions = {name: version(name) for name in ("nnnotes", "numpy")}
        if versions["nnnotes"] != "0.2.7":
            raise RuntimeError("Install updater/requirements.txt")
        self.recipe = {"stage": "nnnotes.musicdata.chart_facts/1", **versions}
        self.document_recipe = {"stage": "nnnotes.musicdata.build/1", "format": musicdata.FORMAT,
                                "facts": self.recipe, "bgm": {"fields": list(LENGTH_FIELDS)} if bgm else False,
                                "deck": False, "full": False}
        if deck:
            self.document_recipe["deck"] = dict(model=deck.info(), seeds=deck.seeds, aptitude=deck.aptitude)
            if replay:
                self.document_recipe["replay"] = replay.recipe

    def task(self, row, key, sha):
        return dict(recipe=self.recipe, key=key, input=checked_hash(sha), row=digest(encode(row)))

    def facts(self, row, key, raw):
        return canonical(musicdata.chart_facts(row, key, raw))

    def measure(self, origin, snapshot, records):
        provenance = dict(region=origin["region"], master=dict(source=snapshot.source, version=snapshot.version),
                          exporter=dict(name="nnnotes", version=self.recipe["nnnotes"], chartFormat=deckdata.CHART_FORMAT))
        return self.deck.stats(deckdata.build(snapshot.tables, records, provenance))

    def build(self, origin, snapshot, facts, measurements=None, lengths=None):
        # nnnotes.build doesn't accept precomputed facts. Let it build all non-chart fields,
        # then reattach the original master rows and ordered difficulties without reparsing scores.
        tables = snapshot.tables
        songs = {song["_id"]: song for song in tables["MasterLiveMusic"]}
        columns = {f"_{d}ID" for d in musicdata.DIFFICULTIES}
        metadata_rows = [{k: v for k, v in song.items() if k not in columns} for song in songs.values()]

        def cue_length(sheet, cue):
            # Published checkpoints sort keys, while nnnotes preserves the original ACB field order.
            length = lengths[sheet][cue]
            return {field: length[field] for field in LENGTH_FIELDS}

        bgm = cue_length if self.bgm else None
        doc = musicdata.build({**tables, "MasterLiveMusic": metadata_rows}, snapshot.shas, None, bgm,
                              **metadata(origin, snapshot))
        for song in doc["songs"]:
            row = songs[song["id"]]
            song["master"]["MasterLiveMusic"] = row
            for difficulty in musicdata.DIFFICULTIES:
                sid = row.get(f"_{difficulty}ID")
                if sid:
                    song["charts"].append({"difficulty": difficulty, **facts[sid], "deck": None})
        if self.deck:
            attach_deck(doc, snapshot, self.deck, measurements)
        return canonical(doc)


def decode_facts(record, data, sid):
    facts = json.loads(data)
    if facts["scoreId"] != sid or facts["asset"] != {"key": record["key"], "sha256": record["input"]}:
        raise IntegrityError("Facts are not bound to their chart")
    return facts
