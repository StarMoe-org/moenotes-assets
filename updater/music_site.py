"""Publish a local music site. Serve the immutable siteRoot named by the outer build.json."""
import argparse
import gzip
import io
import json
import os
import re
import sys
from pathlib import Path

import brotli
from nnnotes import musicdata
from PIL import Image

from . import demand
from .master import REGIONS
from .music import decode_facts
from .music_compact import COMPACT_RECIPE, VALIDATORS
from .pipeline import SOURCES
from .publication import ROOT, IntegrityError, Publication, checked_hash, digest, encode, object_key, root_collections, root_pointer
from .replay import TYPES
from .scores import ScorePublication, document_task, validated_facts
from .storage import Conflict, LocalStore, _validate_key


FILE = "music-data.json"
MARKER = "build.json"
CATALOG = ("region", "locale", "metadata_region", "catalog_sha256", "resource_version", "resource_hash", "snapshot")
_COVER_PIL_VERIFIED: set[str] = set()
_BUNDLE_CACHE: dict = {}
BUNDLE_CACHE_MAX = 64


def selected(pub, language):
    scope = pub.languages.get(language)
    if not scope or scope["failures"] or "previous_document" in scope:
        raise IntegrityError(f"Missing or incomplete {pub.collection} snapshot for {language}")
    for key, entry in scope["entries"].items():
        if ("retained_from" in entry or "previous_music" in entry or entry.get("fallback")
                or pub.collection == "jackets" and entry["source"] != scope["source"]):
            raise IntegrityError(f"Stale or fallback entry: {key}")
    return scope


def check_source(language, scores, jackets):
    origin = scores["source"]
    master = scores["master"]
    checked_hash(origin["catalog_sha256"])
    if origin["region"] == "jp" and not re.fullmatch("[0-9a-fA-F]{32}", origin.get("resource_hash") or ""):
        raise IntegrityError("Missing or invalid JP resource hash")
    if ((origin["region"], origin["locale"]) != SOURCES[language]
            or origin["metadata_region"] != REGIONS[origin["region"]] or not origin["resource_version"]
            or any(origin.get(k) != jackets["source"].get(k) for k in CATALOG)
            or any(origin.get(k) != master.get(k) for k in ("region", "metadata_region", "resource_version", "resource_hash"))
            or master["version"] != origin["master_version"]):
        raise IntegrityError("Mismatched score, jacket or master source")
    record = scores.get("document")
    if (not record or not record.get("replay_files") or record["file"]["media_type"] != "application/json"
            or not scores["recipe"]["bgm"] or not scores["recipe"]["deck"] or not scores["recipe"].get("replay")
            or not document_task(scores).items() <= record.items()):
        raise IntegrityError("Expected a current music document with deck, BGM and replay")


def check_music(pub, scope, doc, *, validated=None):
    source = scope["source"]
    p = doc["provenance"]
    catalog = p["catalog"]
    if (doc["format"] != musicdata.FORMAT or not doc["songs"] or not doc["deck"]
            or p["deck"] != scope["recipe"]["deck"]["model"] or p["region"] != source["region"]
            or p["client"]["versionName"] != source["client_version"]
            or p["master"]["version"] != source["master_version"]
            or catalog["sha256"] != source["catalog_sha256"] or catalog["resourceVersion"] != source["resource_version"]
            or catalog.get("resourceHash") != source.get("resource_hash")):
        raise IntegrityError("Music document differs from the score snapshot")
    ids = [song["id"] for song in doc["songs"]]
    if ids != sorted(set(ids)):
        raise IntegrityError("Expected unique ordered song IDs")
    for field, table in (("bandIds", "bands"), ("vocalCharacterIds", "characters"), ("bestMusicTagIds", "tags")):
        known = {item["id"] for item in doc[table]}
        if any(set(song[field]) - known for song in doc["songs"]):
            raise IntegrityError(f"Unknown song reference: {field}")
    seen = set()
    for song in doc["songs"]:
        row = song["master"]["MasterLiveMusic"]
        bgm = song["bgm"]
        sheet = bgm["cueSheet"]
        if (song["id"] != row["_id"] or song["jacket"] != row["_jacketAssetName"]
                or bgm["soundId"] != row["_musicSoundID"] or sheet not in scope["bgm"]["sheets"]
                or bgm["length"] != scope["bgm"]["lengths"][sheet][bgm["cue"]]):
            raise IntegrityError(f"Invalid song binding: {song['id']}")
        expected = [(d, row[f"_{d}ID"]) for d in musicdata.DIFFICULTIES if row.get(f"_{d}ID")]
        if not expected or expected != [(c["difficulty"], c["scoreId"]) for c in song["charts"]]:
            raise IntegrityError(f"Invalid song charts: {song['id']}")
        for chart in song["charts"]:
            sid = str(chart["scoreId"])
            record = scope["facts"][sid]
            facts = validated[sid] if validated is not None else decode_facts(record, pub.load(record["file"]), int(sid))
            if (sid in seen or not set(musicdata.DECK_CHART_KEYS) <= chart["deck"].keys()
                    or chart != dict(facts, difficulty=chart["difficulty"], deck=chart["deck"])):
                raise IntegrityError(f"Invalid music chart: {sid}")
            seen.add(sid)
    if seen != scope["facts"].keys():
        raise IntegrityError("Music document does not cover the published charts")


def replay_files(pub, record, doc):
    # ScorePublication.validate already checked the manifest, provenance and every runtime binding.
    prefix = f"replay/{checked_hash(doc['replay']['sha256'])}/"
    refs = record["replay_files"]
    engines = {}
    for name, ref in refs.items():
        _validate_key(name)
        if TYPES.get(Path(name).suffix) != ref["media_type"]:
            raise IntegrityError(f"Invalid replay media type: {name}")
        if name.startswith(("engine/", "recommend/")):
            engines[name] = ref["sha256"]
    if engines != record["recipe"]["replay"]["engines"]:
        raise IntegrityError("Replay engine package differs from the published recipe")
    return {prefix + name: pub.load(ref) for name, ref in refs.items()}


def covers(pub, scope, songs):
    files = {}
    for name in sorted({song["jacket"] for song in songs}):
        if not re.fullmatch(r"[\w-][\w.-]*", name):
            raise IntegrityError("Invalid jacket name")
        entry = scope["entries"].get("Image/Jacket/" + name)
        if not entry or "music" not in entry or entry["music"]["file"]["media_type"] != "image/webp":
            raise IntegrityError(f"Missing music thumbnail: {name}")
        ref = entry["music"]["file"]
        data = pub.load(ref)
        if ref["sha256"] not in _COVER_PIL_VERIFIED:
            with Image.open(io.BytesIO(data), formats=["WEBP"]) as image:
                image.load()
            if len(_COVER_PIL_VERIFIED) > 4096:
                _COVER_PIL_VERIFIED.clear()
            _COVER_PIL_VERIFIED.add(ref["sha256"])
        files[f"jackets/{name}.webp"] = data
    if len({name.casefold() for name in files}) != len(files):
        raise IntegrityError("Conflicting jacket names")
    return files


def _record_summary(record):
    """Return the lightweight document summary embedded in a current record, if any."""
    summary = record.get("summary")
    if summary is None:
        return None
    if not isinstance(summary, dict):
        raise IntegrityError("Invalid music document summary")
    provenance, replay = summary.get("provenance"), summary.get("replay")
    songs, jackets = summary.get("songs"), summary.get("jackets")
    if (not isinstance(provenance, dict) or not isinstance(replay, dict)
            or type(songs) is not int or songs <= 0
            or not isinstance(jackets, list) or not jackets
            or any(not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]*", name) for name in jackets)):
        raise IntegrityError("Invalid music document summary")
    try:
        checked_hash(replay.get("sha256"))
    except IntegrityError:
        raise IntegrityError("Invalid music document summary") from None
    return summary


def validation_summary(scores, jackets, language):
    """Validate only dependencies without a successful receipt; return a small site projection.

    The language-level proof excludes release numbers and unconsumed display fields. Changes
    to a single image, replay binding or fact do not invalidate unrelated content checks.
    """
    scope, images = selected(scores, language), selected(jackets, language)
    check_source(language, scope, images)
    for pub, current in ((scores, scope), (jackets, images)):
        pub.validate({language: current}, verify=False, changed=False)
    record = scope["document"]
    runtime_refs = _runtime_refs(record)
    source = scope["source"]
    deps = [language, record["file"], record["identity"], scope["recipe"],
            {key: source.get(key) for key in (*CATALOG, "client_version", "master_version")},
            scope["bgm"]["lengths"], sorted(scope["bgm"]["sheets"]), scope["facts"]]
    store = scores.store
    force = os.environ.get("MOENOTES_FORCE_VALIDATION") == "1"
    sparse = demand.enabled(store)
    summary = None if force else _record_summary(record)
    if summary is None:
        summary = demand.receipt(store, "document", deps)
    if summary is None:
        demand.require_refs(scores, [record["file"]], "music-document-validation",
                            public_urls={object_key(record["file"]): f"music/{language}/music-data.json"})
        raw = scores.load(record["file"])
        doc = json.loads(raw)
        facts = validated_facts(scores, scope["facts"])
        check_music(scores, scope, doc, validated=facts)
        summary = dict(provenance=doc["provenance"], replay=doc["replay"],
                       songs=len(doc["songs"]), jackets=sorted({song["jacket"] for song in doc["songs"]}))
        demand.remember(store, "document", deps, summary)
    manifest = record["replay_files"].get("manifest.json")
    if isinstance(manifest, dict) and manifest.get("sha256") != summary["replay"]["sha256"]:
        raise IntegrityError("Music document replay differs from its replay bundle")
    names = summary["jackets"]
    if len(set(name.casefold() for name in names)) != len(names):
        raise IntegrityError("Conflicting jacket names")
    trust_media = sparse and not force
    pending = {}
    for name in names:
        entry = images["entries"].get("Image/Jacket/" + name)
        music = entry.get("music") if isinstance(entry, dict) else None
        ref = music.get("file") if isinstance(music, dict) else None
        if (not re.fullmatch(r"[\w-][\w.-]*", name) or not isinstance(ref, dict)
                or ref.get("media_type") != "image/webp"):
            raise IntegrityError(f"Missing music thumbnail: {name}")
        try:
            checked_hash(ref.get("sha256"))
        except IntegrityError:
            raise IntegrityError(f"Invalid music thumbnail: {name}") from None
        if type(ref.get("bytes")) is not int or ref["bytes"] <= 0:
            raise IntegrityError(f"Invalid music thumbnail: {name}")
        if not trust_media and demand.receipt(store, "cover", ref) is not True:
            pending[name] = ref
    if not trust_media:
        demand.require_refs(jackets, pending.values(), "music-cover-validation")
        if pending:
            covers(jackets, images, [{"jacket": name} for name in pending])
            for ref in pending.values():
                demand.remember(store, "cover", ref, True)
    # Media types and engine/package names were checked above even on a content hit.
    if not trust_media:
        replay = [ref for ref in record["replay_files"].values()
                  if demand.receipt(store, "replay", ref) is not True]
        replay_sha = checked_hash(summary["replay"]["sha256"])
        prefix = f"music/{language}/replay/{replay_sha}/"
        public_urls = {object_key(ref): prefix + name
                       for name, ref in record["replay_files"].items() if name in runtime_refs}
        demand.require_refs(scores, replay, "music-replay-validation", public_urls=public_urls)
        for ref in replay:
            scores.load(ref)
            demand.remember(store, "replay", ref, True)
    return summary


def verified_music(scores, jackets, language, *, verify_blobs=True):
    scope = selected(scores, language)
    images = selected(jackets, language)
    check_source(language, scope, images)
    for pub, selected_scope in ((scores, scope), (jackets, images)):
        pub.validate({language: selected_scope}, verify=verify_blobs, changed=False)
    record = scope["document"]
    raw = scores.load(record["file"])
    doc = json.loads(raw)
    check_music(scores, scope, doc)
    files = covers(jackets, images, doc["songs"])
    return scope, raw, doc, files, replay_files(scores, record, doc)


def outputs(scores, jackets, language, root_revision=None, *, verify_blobs=True):
    scope, raw, doc, files, runtime = verified_music(scores, jackets, language, verify_blobs=verify_blobs)
    p = doc["provenance"]
    version = re.sub(r"[^A-Za-z0-9._-]", "_", p["master"]["version"])
    sha = digest(raw)
    marker = dict(format="moenotes.music-data-build/1", file=FILE, sha256=sha, bytes=len(raw),
                  archive=f"archive/{version}/{sha}.json", replay=doc["replay"], songs=len(doc["songs"]),
                  charts=len(scope["facts"]), jackets=len(files),
                  inputs=dict(language=language, scores=scores.revision, jackets=jackets.revision),
                  provenance=dict(region=p["region"], client=p["client"], masterVersion=p["master"]["version"],
                                  deckCommit=p["deck"]["commit"], exporterVersion=p["exporter"]["version"]))
    if root_revision is not None:
        marker["inputs"]["root"] = root_revision
    files.update(runtime)
    files[marker["archive"]] = raw
    files[FILE] = raw
    files[FILE + ".br"] = brotli.compress(raw, quality=9)
    if brotli.decompress(files[FILE + ".br"]) != raw:
        raise IntegrityError("Brotli round trip failed")
    files[MARKER] = encode(marker)
    for name, data in list(files.items()):
        if name.endswith((".json", ".js", ".wasm")):
            compressed = gzip.compress(data, compresslevel=6, mtime=0)
            if gzip.decompress(compressed) != data:
                raise IntegrityError(f"Gzip round trip failed: {name}")
            files[name + ".gz"] = compressed
    return marker, files


def _runtime_refs(record):
    """Validate replay recipe binding and return runtime replay refs (no charts/*.json, no .gz/.br)."""
    refs = record["replay_files"]
    if not isinstance(refs, dict) or not refs:
        raise IntegrityError("Missing replay bundle")
    if len({name.casefold() for name in refs}) != len(refs):
        raise IntegrityError("Conflicting replay names")
    engines = {}
    for name, ref in refs.items():
        _validate_key(name)
        if not isinstance(ref, dict) or TYPES.get(Path(name).suffix) != ref.get("media_type"):
            raise IntegrityError(f"Invalid replay media type: {name}")
        try:
            checked_hash(ref.get("sha256"))
        except IntegrityError:
            raise IntegrityError(f"Invalid replay reference: {name}") from None
        if type(ref.get("bytes")) is not int or ref["bytes"] <= 0:
            raise IntegrityError(f"Invalid replay reference: {name}")
        if name.startswith(("engine/", "recommend/")):
            engines[name] = ref["sha256"]
    if engines != record["recipe"]["replay"]["engines"]:
        raise IntegrityError("Replay engine package differs from the published recipe")
    return {name: ref for name, ref in refs.items()
            if not name.startswith("charts/") and not name.endswith((".gz", ".br"))}


def site_music_bundle(scores, jackets, language, root_revision, *, verify_blobs=False,
                      include_legacy_music_data=True):
    """CAS-linked music bundle for ``updater.site`` (no physical copies of replay/music-data/jackets).

    Returns ``{"links": {relative_path: store_blob_ref}, "data": {music/<lang>/build.json: bytes}, "marker": ...}``.
    All ``links`` point straight at existing content-addressed store blobs so ``site.py`` can emit them as
    hard links via ``links.json`` (or copy them through in full-copy mode).  ``build.json`` stays tiny and
    carries relative pointers to the shared compact contracts when the score scope published them.
    """
    cache_key = (scores.revision, jackets.revision, language, root_revision, bool(verify_blobs),
                 bool(include_legacy_music_data))
    lazy = not verify_blobs and demand.enabled(scores.store)
    cached = None if lazy else _BUNDLE_CACHE.get(cache_key)
    if cached is not None:
        return dict(links=dict(cached["links"]), data=dict(cached["data"]), marker=json.loads(json.dumps(cached["marker"])))

    scope = selected(scores, language)
    images = selected(jackets, language)
    check_source(language, scope, images)
    for pub, selected_scope in ((scores, scope), (jackets, images)):
        pub.validate({language: selected_scope}, verify=verify_blobs, changed=False)
    record = scope["document"]
    if lazy:
        doc = validation_summary(scores, jackets, language)
        song_count, jacket_count = doc["songs"], len(doc["jackets"])
    else:
        raw = scores.load(record["file"])
        doc = json.loads(raw)
        check_music(scores, scope, doc)
        jacket_files = covers(jackets, images, doc["songs"])
        song_count, jacket_count = len(doc["songs"]), len(jacket_files)

    prefix = f"replay/{checked_hash(doc['replay']['sha256'])}/"
    links = {}
    for name, ref in _runtime_refs(record).items():
        links[f"music/{language}/{prefix}{name}"] = ref
    if include_legacy_music_data:
        links[f"music/{language}/{FILE}"] = record["file"]

    pointers = {}
    compact = scope.get("compact")
    if compact is not None and compact.get("recipe") == COMPACT_RECIPE:
        for field in ("metrics", "facts", "master"):
            ref = compact[field]
            if verify_blobs:
                VALIDATORS[field](scores.load(ref))
            shared = f"music/shared/music-{field}-{ref['sha256']}.json"
            links[shared] = ref
            pointers[field] = dict(file=f"../shared/music-{field}-{ref['sha256']}.json",
                                   sha256=ref["sha256"], bytes=ref["bytes"])

    p = doc["provenance"]
    marker = dict(format="moenotes.music-data-build/1", file=FILE, sha256=record["file"]["sha256"], bytes=record["file"]["bytes"],
                  replay=doc["replay"], songs=song_count, charts=len(scope["facts"]),
                  jackets=jacket_count,
                  inputs=dict(language=language, scores=scores.revision, jackets=jackets.revision),
                  provenance=dict(region=p["region"], client=p["client"], masterVersion=p["master"]["version"],
                                  deckCommit=p["deck"]["commit"], exporterVersion=p["exporter"]["version"]),
                  **pointers)
    if root_revision is not None:
        marker["inputs"]["root"] = root_revision
    data = {f"music/{language}/{MARKER}": encode(marker)}
    if len(_BUNDLE_CACHE) >= BUNDLE_CACHE_MAX:
        _BUNDLE_CACHE.clear()
    _BUNDLE_CACHE[cache_key] = dict(links=dict(links), data=dict(data), marker=marker)
    return dict(links=links, data=data, marker=json.loads(json.dumps(marker)))


def immutable(site, key, data):
    existing = site.read(key)
    if existing is None:
        try:
            site.write(key, data)
        except Conflict:
            pass
        existing = site.read(key)
    if not existing or existing[0] != data:
        raise IntegrityError(f"Missing or damaged site file: {key}")


def publish(store, language, output, *, require_root=False):
    if not store.is_dir() or store.resolve().is_relative_to(output.resolve()) or output.resolve().is_relative_to(store.resolve()):
        raise ValueError("Expected an existing store and an independent output directory")
    source, site = LocalStore(store), LocalStore(output)
    previous = site.read(MARKER)
    if previous:
        old = json.loads(previous[0])
        if not old.get("siteRoot") or old.get("format") != "moenotes.music-data-build/1":
            raise IntegrityError("Output already contains a different site")
    initial_root = source.read(ROOT)
    root_revision, _ = root_pointer(initial_root)
    if root_revision:
        refs = root_collections(source, root_revision)
        scores = ScorePublication(source, revision=refs["scores"])
        jackets = Publication(source, revision=refs["jackets"])
    else:
        if require_root or (previous and "root" in json.loads(previous[0]).get("inputs", {})):
            raise IntegrityError("Missing publication root")
        scores, jackets = ScorePublication(source), Publication(source)
    marker, files = outputs(scores, jackets, language, root_revision)
    revision = digest(encode({name: digest(data) for name, data in files.items()}))
    root = f"versions/{revision}"
    # The nested marker makes this directory a standalone nnnotes site.
    build = files.pop(MARKER)
    for name, data in files.items():
        immutable(site, f"{root}/{name}", data)
    immutable(site, f"{root}/{MARKER}", build)
    pointer = dict(marker, siteRoot=root, file=f"{root}/{FILE}", archive=f"{root}/{marker['archive']}",
                   replay=dict(marker["replay"], manifestUrl=f"{root}/{marker['replay']['manifestUrl']}"))
    if not initial_root:
        for pub in (scores, jackets):
            current = pub.read(pub.current)
            if not current or current[1] != pub.etag:
                raise IntegrityError(f"{pub.collection} changed while publishing")
    if source.read(ROOT) != initial_root:
        raise IntegrityError("Root changed while publishing")
    data = encode(pointer)
    changed = not previous or previous[0] != data
    if changed:
        site.write(MARKER, data, previous[1] if previous else None)
    return dict(pointer, published=changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--language", required=True, choices=SOURCES)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--require-root", action="store_true", help="Reject stores without a publication root")
    args = parser.parse_args()
    try:
        report = publish(args.store, args.language, args.output, require_root=args.require_root)
        print(json.dumps(report, sort_keys=True))
    except Exception as error:
        print(f"Music site aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
