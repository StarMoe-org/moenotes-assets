"""Export one immutable asset and music site from the active publication root."""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path, PurePosixPath

from . import companions, player_site
from .assets import check_output, is_story_text_table_key
from .music_site import MARKER, immutable, outputs, site_music_bundle
from .pipeline import SOURCES
from .publication import ROOT, IntegrityError, digest, encode, object_key, root_collections, root_pointer
from .release import COLLECTIONS, validate_assets
from .storage import Conflict, LocalStore, _validate_key


FORMAT = "moenotes.site/1"
RELEASED_STORIES_FORMAT = "moenotes.released-stories/1"
RELEASED_STORY_REGIONS = ("tw", "jp", "en", "kr")
_RELEASED_ASSET_RE = re.compile(r"[A-Za-z0-9_]+")
LINKS_FILE = "links.json"
LINKS_FORMAT = "moenotes.site-links/1"
LOCALES = [locale for region, locale in SOURCES.values()]

# v2 browser catalog: keep every shard's compact JSON at or below this raw byte budget.
BROWSER_V2_SHARD_BYTES = 512 * 1024
BROWSER_V2_MEDIA_TYPES = {
    ".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".json": "application/json", ".m4a": "audio/mp4", ".mp4": "video/mp4", ".webm": "video/webm",
    ".flac": "audio/flac", ".txt": "text/plain; charset=utf-8", ".sus": "text/plain; charset=utf-8",
    ".glsl": "text/plain; charset=utf-8", ".acb": "application/x-cri-acb",
    ".bin": "application/octet-stream", ".wasm": "application/wasm",
}
_BROWSER_V2_SHARD_OVERHEAD = len(encode(dict(
    format="moenotes.browser-shard/2", types=[], dependencies=[], entries=[])))


def _browser_bucket_id(index):
    return f"{index:02d}"


def _browser_v2_file(name, ref, full_path, canonical_path):
    media = ref["media_type"]
    extra_media = None if BROWSER_V2_MEDIA_TYPES.get(PurePosixPath(name).suffix.lower()) == media else media
    extra_path = full_path if full_path != canonical_path else None
    if extra_media is None and extra_path is None:
        return [name, ref["bytes"]], ref["sha256"]
    if extra_path is None:
        return [name, ref["bytes"], extra_media], ref["sha256"]
    return [name, ref["bytes"], extra_media, extra_path], ref["sha256"]


def _new_browser_bucket():
    return dict(types=[], type_map={}, deps=[], dep_map={}, rows=[], shas=[],
                size=_BROWSER_V2_SHARD_OVERHEAD)


def _plan_browser_entry(bucket, key, resource_type, deps, files):
    """Pure size/row calculation for placing one entry into a bucket candidate."""
    types, type_map, dep_table, dep_map = (bucket["types"], bucket["type_map"], bucket["deps"], bucket["dep_map"])
    type_idx = type_map.get(resource_type, len(types))
    type_delta = 0 if resource_type in type_map else len(encode(resource_type)) + (1 if types else 0)
    dep_idxs, new_deps, overlay = [], [], {}
    for dep in deps:
        if dep in dep_map:
            dep_idxs.append(dep_map[dep])
        elif dep in overlay:
            dep_idxs.append(overlay[dep])
        else:
            overlay[dep] = len(dep_table) + len(new_deps)
            dep_idxs.append(overlay[dep])
            new_deps.append(dep)
    dep_delta = (sum(len(encode(dep)) for dep in new_deps)
                 + (len(new_deps) if dep_table else max(0, len(new_deps) - 1)))
    row = [key, type_idx, dep_idxs, files]
    delta = len(encode(row)) + (1 if bucket["rows"] else 0) + type_delta + dep_delta
    return dict(type_idx=type_idx, row=row, delta=delta, new_type=resource_type if resource_type not in type_map else None,
                new_deps=new_deps)


def _commit_browser_entry(bucket, plan, shas):
    if plan["new_type"] is not None:
        bucket["type_map"][plan["new_type"]] = plan["type_idx"]
        bucket["types"].append(plan["new_type"])
    for dep in plan["new_deps"]:
        bucket["dep_map"][dep] = len(bucket["deps"])
        bucket["deps"].append(dep)
    bucket["rows"].append(plan["row"])
    bucket["shas"].append(shas)
    bucket["size"] += plan["delta"]


def _browser_v2_documents(language, region, locale, snapshot, entries, prefix):
    """Build tree, keys, bounded shards and lazy sha indexes alongside the v1 catalog."""
    canonical_prefix = f"{prefix}{locale}/"
    buckets, entry_buckets, current = [], [], None
    for entry in entries:
        files, shas = [], []
        for item in entry["files"]:
            row_file, sha = _browser_v2_file(item["name"], item, item["path"],
                                            f"{canonical_prefix}{entry['key']}/{item['name']}")
            files.append(row_file)
            shas.append(sha)
        plan = _plan_browser_entry(current, entry["key"], entry["type"], entry["dependencies"], files) if current else None
        if current is None or (current["rows"] and current["size"] + plan["delta"] > BROWSER_V2_SHARD_BYTES):
            if current is not None:
                buckets.append(current)
            current = _new_browser_bucket()
            plan = _plan_browser_entry(current, entry["key"], entry["type"], entry["dependencies"], files)
        _commit_browser_entry(current, plan, shas)
        entry_buckets.append(len(buckets))
    if current is not None:
        buckets.append(current)

    bucket_ids = [_browser_bucket_id(i) for i in range(len(buckets))]
    tree_dirs, dep_buckets = {}, defaultdict(set)
    total_files, declared_bytes = 0, 0
    for index, entry in enumerate(entries):
        b_idx = entry_buckets[index]
        for dep in entry["dependencies"]:
            dep_buckets[dep].add(b_idx)
        for item in entry["files"]:
            rel_dir = f"{entry['key']}/{item['name']}".rsplit("/", 1)[0]
            total_files += 1
            declared_bytes += item["bytes"]
            if rel_dir not in tree_dirs:
                tree_dirs[rel_dir] = [0, 0, set()]
            tree_dirs[rel_dir][0] += 1
            tree_dirs[rel_dir][2].add(b_idx)
            cursor = rel_dir
            while True:
                if cursor not in tree_dirs:
                    tree_dirs[cursor] = [0, 0, set()]
                tree_dirs[cursor][1] += 1
                if not cursor:
                    break
                cursor = cursor.rpartition("/")[0]
    if "" not in tree_dirs:
        tree_dirs[""] = [0, 0, set()]

    all_deps = sorted(dep_buckets)
    stats = dict(bundles=len(all_deps), assets=total_files, files=total_files, declared_bytes=declared_bytes)
    dirs_rows = [[d, direct, total, [_browser_bucket_id(i) for i in sorted(shards)]]
                 for d, (direct, total, shards) in sorted(tree_dirs.items())]
    base = f"browser/{language}"
    tree_doc = dict(format="moenotes.browser-tree/2", region=region, language=language, locale=locale,
                    snapshot=snapshot, stats=stats, dirs=dirs_rows)
    keys_doc = dict(format="moenotes.browser-keys/2",
                    entries=[[entry["key"], entry_buckets[i]] for i, entry in enumerate(entries)],
                    bundles={dep: sorted(dep_buckets[dep]) for dep in all_deps})

    documents = {f"{base}/tree.json": encode(tree_doc), f"{base}/keys.json": encode(keys_doc)}
    shards_paths, shas_paths = {}, {}
    for i, bucket in enumerate(buckets):
        bid = bucket_ids[i]
        shard_path, sha_path = f"{base}/shards/{bid}.json", f"{base}/sha/{bid}.json"
        shard_doc = dict(format="moenotes.browser-shard/2", types=bucket["types"],
                         dependencies=bucket["deps"], entries=bucket["rows"])
        encoded = encode(shard_doc)
        if len(encoded) != bucket["size"] or (len(encoded) > BROWSER_V2_SHARD_BYTES and len(bucket["rows"]) > 1):
            raise IntegrityError("Browser shard size mismatch")
        documents[shard_path] = encoded
        documents[sha_path] = encode(bucket["shas"])
        shards_paths[bid] = shard_path
        shas_paths[bid] = sha_path
    catalog_v2 = dict(format="moenotes.browser-catalog/2", tree=f"{base}/tree.json", keys=f"{base}/keys.json",
                      shards=shards_paths, shas=shas_paths)
    return catalog_v2, documents


def _validate_released_stories(doc):
    if not isinstance(doc, dict) or doc.get("format") != RELEASED_STORIES_FORMAT:
        raise IntegrityError("Invalid released stories whitelist format")
    by_region = doc.get("byRegion")
    if not isinstance(by_region, dict) or not set(RELEASED_STORY_REGIONS).issubset(by_region):
        raise IntegrityError("Released stories whitelist is missing required regions")
    for entry in by_region.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("assets"), list):
            raise IntegrityError("Invalid released stories region entry")
        if any(not isinstance(asset, str) or not _RELEASED_ASSET_RE.fullmatch(asset) for asset in entry["assets"]):
            raise IntegrityError("Invalid released story asset name")
    return doc


def load_released_stories(path):
    try:
        doc = json.loads(Path(path).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise IntegrityError("Cannot read released stories whitelist") from error
    return _validate_released_stories(doc)


def _story_table_filter(released_stories, include_story_tables=False):
    if include_story_tables and released_stories is not None:
        raise ValueError("include_story_tables and released_stories are mutually exclusive")
    if released_stories is None:
        return None
    _validate_released_stories(released_stories)
    return {region: set(entry["assets"]) for region, entry in released_stories["byRegion"].items()}


def _story_table_allowed(key, region, allowed_by_region, include_story_tables=False):
    if not is_story_text_table_key(key):
        return True
    if include_story_tables:
        return True
    if allowed_by_region is None or region not in allowed_by_region:
        return False
    asset = key.rsplit("/", 1)[-1].rsplit("-", 1)[0]
    return asset in allowed_by_region[region]


def routes(publications, *, released_stories=None, include_story_tables=False):
    files = {}
    spellings = {}
    shared = {}
    allowed_tables = _story_table_filter(released_stories, include_story_tables)

    def add(path, ref):
        _validate_key(path)
        if spellings.setdefault(path.casefold(), path) != path or files.setdefault(path, ref) != ref:
            raise IntegrityError(f"Conflicting release path: {path}")

    for pub in publications:
        if pub.collection == "companions":
            for name, sha in pub.files.items():
                add(name, {"sha256": sha, "_companions": True})
            continue
        for language, scope in pub.languages.items():
            region, locale = SOURCES[language]
            prefix = "" if region == "tw" else region + "/"
            for key, entry in scope["entries"].items():
                if not _story_table_allowed(key, region, allowed_tables, include_story_tables):
                    continue
                if pub.collection == "assets":
                    asset, converter = entry, entry["converter"]
                else:
                    asset = entry["asset"]
                    converter = "image" if pub.collection == "jackets" else "text"
                for name, ref in asset["files"].items():
                    check_output(converter, name, ref)
                    suffix = f"/{key}/{name}"
                    add(prefix + locale + suffix, ref)
                    if converter == "image":
                        add(language + suffix, ref)
                    if converter in ("audio", "video", "cri") or key.startswith("Image/Jacket/"):
                        shared.setdefault((region, suffix), {})[locale] = ref

    # The UI can request a clip or jacket in another UI language, within the same catalog region.
    # MusicScore routes are canonical (zh-Hans / jp/ja direct paths) and never fan out across locales.
    for (region, suffix), choices in shared.items():
        if region == "jp":
            continue
        prefix = "" if region == "tw" else region + "/"
        default = next(choices[locale] for locale in LOCALES if locale in choices)
        for locale in LOCALES:
            add(prefix + locale + suffix, choices.get(locale, default))
        # The chart sheet always requests TW jacket PNGs through the default UI locale.
        if region == "tw" and suffix.startswith("/Image/Jacket/") and suffix.endswith(".png"):
            add("zh-cn" + suffix, choices.get("zh-Hans", default))
    return files


def browser_documents(publications, *, released_stories=None, include_story_tables=False):
    """Build immutable source and catalog indexes for the static browser client."""
    allowed_tables = _story_table_filter(released_stories, include_story_tables)
    by_collection = {publication.collection: publication for publication in publications}
    languages = sorted(by_collection["scores"].languages)
    sources, documents = [], {}
    for language in languages:
        region, locale = SOURCES[language]
        prefix = "" if region == "tw" else region + "/"
        source = by_collection["scores"].languages[language]["source"]
        resource_version, snapshot = source.get("resource_version"), source.get("snapshot")
        if not isinstance(resource_version, str) or not isinstance(snapshot, str) or not snapshot:
            raise IntegrityError("Catalog source is missing browser version identity")
        entries = []
        for collection in ("jackets", "scores", "assets"):
            publication = by_collection.get(collection)
            selected = publication.languages.get(language) if publication is not None else None
            if selected is None:
                continue
            types = selected.get("inventory", {}).get("types", {})
            for stored_key, record in selected["entries"].items():
                if collection == "assets":
                    key, asset = record.get("key"), record
                    resource_type = types.get(key, record.get("converter"))
                else:
                    key, asset = stored_key, record["asset"]
                    resource_type = "image" if collection == "jackets" else "text"
                if not isinstance(key, str) or not isinstance(resource_type, str) or not isinstance(asset.get("files"), dict):
                    raise IntegrityError("Invalid browser catalog asset record")
                if not _story_table_allowed(key, region, allowed_tables, include_story_tables):
                    continue
                inputs = asset.get("inputs", [])
                if not isinstance(inputs, list):
                    raise IntegrityError("Invalid browser catalog dependencies")
                dependencies = sorted({item["id"] for item in inputs
                                       if isinstance(item, dict) and isinstance(item.get("id"), str)})
                files = []
                for name, ref in sorted(asset["files"].items()):
                    path = f"{prefix}{locale}/{key}/{name}"
                    _validate_key(path)
                    files.append(dict(name=name, path=path, bytes=ref["bytes"], sha256=ref["sha256"],
                                      media_type=ref["media_type"]))
                entries.append(dict(key=key, type=resource_type, dependencies=dependencies, files=files))
        entries.sort(key=lambda item: item["key"])
        path = f"browser/{language}.json"
        documents[path] = encode(dict(format="moenotes.browser-catalog/1", entries=entries))
        catalog_v2, v2_documents = _browser_v2_documents(language, region, locale, snapshot, entries, prefix)
        documents.update(v2_documents)
        sources.append(dict(region=region, locale=locale, language=language, resource_version=resource_version,
                            snapshot=snapshot, path=path, catalogV2=catalog_v2))
    documents["browser/index.json"] = encode(dict(format="moenotes.browser/1", sources=sources))
    return documents


def asset_release_manifest(scores):
    """Build the `AssetReleaseManifest` document (`versions/current_version.json`) for published regions."""
    regions = {}
    for language, (region, locale) in SOURCES.items():
        scope = scores.languages.get(language)
        if scope is None:
            continue
        source = scope["source"]
        resource_version, snapshot = source.get("resource_version"), source.get("snapshot")
        if not isinstance(resource_version, str) or not isinstance(snapshot, str) or not snapshot:
            raise IntegrityError("Catalog source is missing release version identity")
        entry = regions.setdefault(region, {
            "resource_version": resource_version,
            "locales": {},
        })
        master_version = source.get("master_version")
        if isinstance(master_version, str) and master_version and "master_version" not in entry:
            entry["master_version"] = master_version
        metadata_region = source.get("metadata_region")
        if isinstance(metadata_region, str) and metadata_region and "metadata_region" not in entry:
            entry["metadata_region"] = metadata_region
        entry["locales"][locale] = {"snapshot": snapshot}
    return {"regions": regions, "pending": {}}


def publish(store, output, *, player=None, link_manifest=False, omit_index_hashes=False, released_stories=None,
            music_site_mode="dual", include_story_tables=False):
    _story_table_filter(released_stories, include_story_tables)
    if music_site_mode not in ("dual", "compact-only", "legacy"):
        raise ValueError(f"Unknown music_site_mode: {music_site_mode}")
    if not store.is_dir() or store.resolve().is_relative_to(output.resolve()) or output.resolve().is_relative_to(store.resolve()):
        raise ValueError("Expected an existing store and an independent output directory")
    if player is not None and (player.resolve().is_relative_to(output.resolve()) or output.resolve().is_relative_to(player.resolve())):
        raise ValueError("Expected independent player input and output directories")
    source, site = LocalStore(store), LocalStore(output)
    previous = site.read(MARKER)
    old = json.loads(previous[0]) if previous else {}
    if previous and old.get("format") != FORMAT:
        raise IntegrityError("Output already contains a different site")
    prior_player = old.get("player", {})
    initial = source.read(ROOT)
    root, generation = root_pointer(initial)
    if not root:
        raise IntegrityError("Missing publication root")
    refs = root_collections(source, root)
    pinned = refs.get("player")
    if pinned and player is not None:
        raise IntegrityError("Cannot override the player pinned in the publication root")
    if not pinned and player is None and prior_player:
        raise IntegrityError("Missing previously included player site")
    verify_blobs = not link_manifest
    pubs = {cls.collection: (cls(source, revision=refs[cls.collection], verify_blobs=verify_blobs)
                             if cls.collection == "companions" else cls(source, revision=refs[cls.collection]))
            for cls in COLLECTIONS if cls.collection in refs}
    scores, jackets = pubs["scores"], pubs["jackets"]
    if not scores.languages or scores.languages.keys() != jackets.languages.keys():
        raise IntegrityError("Expected matching music languages")
    validate_assets(scores, pubs.get("assets"), verify_blobs=verify_blobs)
    paths = routes(pubs.values(), released_stories=released_stories, include_story_tables=include_story_tables)
    music = {}
    servers = {}
    data = {}
    for language, (region, _) in SOURCES.items():
        if language not in scores.languages:
            continue
        music[language] = f"music/{language}"
        servers.setdefault(region, music[language])
        if music_site_mode in ("dual", "compact-only"):
            bundle = site_music_bundle(scores, jackets, language, root, verify_blobs=verify_blobs,
                                       include_legacy_music_data=(music_site_mode != "compact-only"))
            for name, ref in bundle["links"].items():
                if name in paths and paths[name] != ref:
                    raise IntegrityError(f"Conflicting release path: {name}")
                paths[name] = ref
            data.update(bundle["data"])
        else:
            _, files = outputs(scores, jackets, language, root, verify_blobs=verify_blobs)
            data.update({f"{music[language]}/{name}": value for name, value in files.items()})
    data.update(browser_documents(pubs.values(), released_stories=released_stories,
                                  include_story_tables=include_story_tables))
    data["versions/current_version.json"] = encode(asset_release_manifest(scores))
    hashes = {name: ref["sha256"] for name, ref in paths.items()}
    hashes.update({name: digest(value) for name, value in data.items()})
    player_files = {}
    extra = {}
    if pinned or player is not None:
        player_files, counts = (player_site.restore(source, pinned, verify_blobs=verify_blobs)
                               if pinned else player_site.verify(player))
        for kind in ("charts", "models", "apk_data"):
            if prior_player.get(kind) and not counts.get(kind):
                raise IntegrityError(f"Missing previously included player {kind}")
        hashes.update({f"chart-site/{name}": sha for name, sha in player_files.items()})
        extra["player"] = dict(path="chart-site", **counts)
        if pinned:
            extra["player"]["revision"] = pinned
    companion = pubs.get("companions")
    if companion is not None:
        extra["companions"] = dict(companion.metadata, revision=companion.revision)
    if omit_index_hashes:
        # Slim root index: keep site routing metadata, pointers, and a single cryptographic digest over all
        # path hashes so `versions/<digest(index)>` stays sensitive to every file change without a 49 MB JSON map.
        index = encode(dict(format=FORMAT, root=root, generation=generation, music=music, servers=servers,
                            assets=len(paths), counts=dict(files=len(hashes)),
                            files_sha256=digest(encode(hashes)), **extra))
    else:
        index = encode(dict(format=FORMAT, root=root, music=music, servers=servers, files=hashes, **extra))
    # Transport prefix only for link manifests; the live publisher strips siteRoot.
    directory = f"versions/{digest(index)}"
    links = {}
    for name, ref in paths.items():
        target_rel = f"{directory}/{name}"
        if link_manifest:
            links[target_rel] = companions.blob_key(ref["sha256"]) if ref.get("_companions") else object_key(ref)
        else:
            if ref.get("_companions"):
                value = companions.load(source, ref["sha256"])
                if digest(value) != ref["sha256"]:
                    raise IntegrityError(f"Companion object changed during export: {name}")
            else:
                value = scores.load(ref)
            immutable(site, target_rel, value)
    for name, value in data.items():
        immutable(site, f"{directory}/{name}", value)
    for name, sha in player_files.items():
        target_rel = f"{directory}/chart-site/{name}"
        if link_manifest and pinned:
            links[target_rel] = player_site.blob_key(sha)
        else:
            value = player_site.load(source, sha) if pinned else player_site.read_file(player, name)
            if digest(value) != sha:
                raise Conflict(f"Player file changed during export: {name}")
            immutable(site, target_rel, value)
    immutable(site, f"{directory}/index.json", index)
    if link_manifest:
        site.write(LINKS_FILE, encode(dict(format=LINKS_FORMAT, links=links)),
                   site.read(LINKS_FILE)[1] if site.read(LINKS_FILE) else None)
    marker = dict(format=FORMAT, root=root, generation=generation, siteRoot=directory, music=music,
                  servers=servers, assets=len(paths), files=len(hashes), **extra)
    if source.read(ROOT) != initial:
        raise Conflict("Root changed during export")
    encoded = encode(marker)
    changed = not previous or previous[0] != encoded
    if changed:
        site.write(MARKER, encoded, previous[1] if previous else None)
    elif site.read(MARKER) != previous:
        raise Conflict("Site changed during export")
    return dict(marker, published=changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--player", type=Path, help="Include an existing local format 2 chart/model site")
    parser.add_argument("--link-manifest", action="store_true",
                        help="Emit links.json referencing store/ blobs instead of copying large blobs into output")
    parser.add_argument("--omit-site-index-hashes", action="store_true",
                        help="Omit the bulky per-path files hash table from versions/<hash>/index.json")
    parser.add_argument("--released-stories", type=Path,
                        help="Whitelist of released story script assets (moenotes.released-stories/1)")
    parser.add_argument("--include-story-tables", action="store_true",
                        help="Publish all Story TextAsset tables unfiltered (mutually exclusive with --released-stories)")
    parser.add_argument("--music-site-mode", choices=("dual", "compact-only", "legacy"), default="dual",
                        help="dual: CAS-linked music contracts + legacy music-data + 9-file replay links (default); "
                             "compact-only: omit legacy music-data site links; legacy: old outputs() data copy")
    parser.add_argument("--omit-legacy-music-data", action="store_true",
                        help="Alias for --music-site-mode compact-only")
    args = parser.parse_args()
    if args.omit_legacy_music_data:
        args.music_site_mode = "compact-only"
    try:
        released = load_released_stories(args.released_stories) if args.released_stories is not None else None
        print(json.dumps(publish(args.store, args.output, player=args.player, link_manifest=args.link_manifest,
                                 omit_index_hashes=args.omit_site_index_hashes, released_stories=released,
                                 music_site_mode=args.music_site_mode,
                                 include_story_tables=args.include_story_tables),
                         sort_keys=True))
    except Exception as error:
        print(f"Site export aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
