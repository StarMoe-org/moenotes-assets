"""Promote verified music and media snapshots, or restore a previous publication root."""
import argparse
import json
import sys
from pathlib import Path

from . import player_site
from .assets import AssetPublication
from .music_site import CATALOG, verified_music
from .publication import (ROOT, ROOT_FORMAT, IntegrityError, Publication, checked_hash, digest, encode,
                          root_collections, root_pointer, version_key)
from .scores import ScorePublication
from .storage import Conflict, LocalStore


COLLECTIONS = (Publication, ScorePublication, AssetPublication)


def validate(jackets, scores, assets=None):
    languages = scores.languages.keys()
    if not languages or languages != jackets.languages.keys():
        raise IntegrityError("Expected matching, nonempty jacket and score languages")
    for language in languages:
        verified_music(scores, jackets, language)
    validate_assets(scores, assets)


def validate_assets(scores, assets):
    languages = scores.languages.keys()
    if assets is not None:
        if not assets.languages or not assets.languages.keys() <= languages:
            raise IntegrityError("Missing music source for assets")
        for language, scope in assets.languages.items():
            source = scores.languages[language]["source"]
            if any(scope["source"].get(k) != source.get(k) for k in CATALOG):
                raise IntegrityError("Mismatched asset and music catalogs")
        assets.validate(assets.languages, verify=True, changed=False)


def publish(store, rollback=None, *, player=None):
    if rollback is not None and player is not None:
        raise ValueError("Rollback always uses the player stored in the root")
    before = store.read(ROOT)
    previous, generation = root_pointer(before)
    if rollback is None:
        candidates = [cls(store) for cls in COLLECTIONS]
        pubs = {pub.collection: pub for pub in candidates if pub.revision is not None}
        if not {"jackets", "scores"} <= pubs.keys():
            raise IntegrityError("Missing jacket or score publication")
        prior = root_collections(store, previous) if previous else {}
        refs = {name: pub.revision for name, pub in pubs.items()}
        if player is not None:
            refs["player"] = player_site.stage(store, player, prior.get("player"))
        if not prior.keys() <= refs.keys():
            raise IntegrityError("Missing previously published collection")
        data = encode(dict(format=ROOT_FORMAT, collections=refs))
        revision = digest(data)
    else:
        if not before:
            raise IntegrityError("No active root to roll back")
        revision = checked_hash(rollback)
        refs = root_collections(store, revision)
        pubs = {cls.collection: cls(store, revision=refs[cls.collection])
                for cls in COLLECTIONS if cls.collection in refs}

    validate(**pubs)
    if "player" in refs:
        player_site.restore(store, refs["player"])
    if rollback is None:
        if revision != previous:
            key = version_key(revision, "root")
            try:
                store.write(key, data)
            except Conflict:
                pass
            if root_collections(store, revision) != refs:
                raise IntegrityError("Staged root differs from candidates")
        for pub in candidates:
            pointer = store.read(pub.current)
            if (pointer[1] if pointer else None) != pub.etag:
                raise Conflict(f"{pub.collection} changed during verification")
    if revision != previous:
        # Increment even on rollback so an A -> B -> A switch invalidates stale writers.
        generation += 1
        store.write(ROOT, encode(dict(revision=revision, generation=generation)), before[1] if before else None)
    elif store.read(ROOT) != before:
        raise Conflict("Root changed during verification")
    return dict(revision=revision, previous=previous, generation=generation, published=revision != previous,
                collections=refs, languages=sorted(pubs["scores"].languages))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path, help="Existing isolated local store")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rollback", metavar="SHA256", help="Revalidate and activate an immutable root revision")
    mode.add_argument("--player", type=Path, help="Pin a local format 2 player site in the root")
    args = parser.parse_args()
    if not args.store.is_dir():
        parser.error("Expected an existing publication store")
    try:
        print(json.dumps(publish(LocalStore(args.store), args.rollback, player=args.player), sort_keys=True))
    except Exception as error:
        print(f"Release aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
