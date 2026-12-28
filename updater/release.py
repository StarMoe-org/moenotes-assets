"""Promote verified music and media snapshots, or restore a previous publication root."""
import argparse
import json
import sys
from pathlib import Path

from . import companions, demand, player_site
from .assets import AssetPublication
from .music_site import CATALOG, validation_summary, verified_music
from .publication import (ROOT, ROOT_FORMAT, IntegrityError, Publication, checked_hash, digest, encode,
                          root_collections, root_pointer, version_key)
from .scores import ScorePublication
from .storage import Conflict, LocalStore


class CompanionPublication:
    """Pinned-only adapter for snapshots staged by updater.companions."""

    collection = "companions"

    def __init__(self, store, *, revision=None, verify_blobs=True):
        self.store = store
        self.revision = checked_hash(revision) if revision is not None else None
        self.files = {}
        self.metadata = {}
        self.verify_blobs = verify_blobs
        if self.revision is not None:
            if verify_blobs:
                self.files, self.metadata = companions.restore(store, self.revision)
            else:
                self.files, self.metadata = companions.restore(store, self.revision, verify_blobs=False)


COLLECTIONS = (Publication, ScorePublication, AssetPublication, CompanionPublication)


def validate(jackets, scores, assets=None, companions=None, *, verify_blobs=True):
    languages = scores.languages.keys()
    if not languages or languages != jackets.languages.keys():
        raise IntegrityError("Expected matching, nonempty jacket and score languages")
    for language in languages:
        if not verify_blobs and demand.enabled(scores.store):
            validation_summary(scores, jackets, language)
        else:
            verified_music(scores, jackets, language, verify_blobs=verify_blobs)
    validate_assets(scores, assets, verify_blobs=verify_blobs)
    if companions is not None and companions.revision is None:
        raise IntegrityError("Missing pinned companion revision")


def validate_assets(scores, assets, *, verify_blobs=True):
    languages = scores.languages.keys()
    if assets is not None:
        if not assets.languages or not assets.languages.keys() <= languages:
            raise IntegrityError("Missing music source for assets")
        for language, scope in assets.languages.items():
            source = scores.languages[language]["source"]
            if any(scope["source"].get(k) != source.get(k) for k in CATALOG):
                raise IntegrityError("Mismatched asset and music catalogs")
        assets.validate(assets.languages, verify=verify_blobs, changed=False)


def validate_companion_transition(previous, current):
    old_ui = set(previous.metadata.get("game_ui", {}))
    new_ui = set(current.metadata.get("game_ui", {}))
    old_counts = previous.metadata.get("counts", {})
    new_counts = current.metadata.get("counts", {})
    if (not old_ui <= new_ui
            or any(old_counts.get(family) and not new_counts.get(family)
                   for family in ("recognition", "story_site", "songs", "slidepuzzle"))):
        raise IntegrityError("Missing previously published companion family or region")


def publish(store, rollback=None, *, player=None, player_revision=None, companions_revision=None, verify_blobs=True):
    if player is not None and player_revision is not None:
        raise ValueError("Specify either a player directory or a staged player revision")
    if rollback is not None and (player is not None or player_revision is not None or companions_revision is not None):
        raise ValueError("Rollback always uses collections stored in the root")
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
        elif player_revision is not None:
            player_revision = checked_hash(player_revision)
            _, counts = player_site.restore(store, player_revision, verify_blobs=verify_blobs)
            if prior.get("player"):
                old_counts = player_site.restore(store, prior["player"], verify_blobs=verify_blobs)[1]
                for kind in ("charts", "models", "apk_data"):
                    if old_counts.get(kind) and not counts.get(kind):
                        raise IntegrityError(f"Missing previously published player {kind}")
            refs["player"] = player_revision
        if companions_revision is not None:
            companion = CompanionPublication(store, revision=companions_revision, verify_blobs=verify_blobs)
            if prior.get("companions"):
                validate_companion_transition(
                    CompanionPublication(store, revision=prior["companions"], verify_blobs=verify_blobs), companion)
            refs["companions"] = companion.revision
            pubs["companions"] = companion
        elif prior.get("companions"):
            companion = CompanionPublication(store, revision=prior["companions"], verify_blobs=verify_blobs)
            refs["companions"] = companion.revision
            pubs["companions"] = companion
        if not prior.keys() <= refs.keys():
            raise IntegrityError("Missing previously published collection")
        data = encode(dict(format=ROOT_FORMAT, collections=refs))
        revision = digest(data)
    else:
        if not before:
            raise IntegrityError("No active root to roll back")
        revision = checked_hash(rollback)
        refs = root_collections(store, revision)
        pubs = {cls.collection: (cls(store, revision=refs[cls.collection], verify_blobs=verify_blobs)
                                 if cls is CompanionPublication else cls(store, revision=refs[cls.collection]))
                for cls in COLLECTIONS if cls.collection in refs}

    validate(**pubs, verify_blobs=verify_blobs)
    if "player" in refs:
        player_site.restore(store, refs["player"], verify_blobs=verify_blobs)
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
            current = getattr(pub, "current", None)
            if current is None:
                continue
            pointer = store.read(current)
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
    mode.add_argument("--player-revision", help="Pin a previously staged immutable player revision")
    parser.add_argument("--companions-revision", help="Pin a previously staged companion snapshot")
    parser.add_argument("--no-verify-blobs", action="store_true",
                        help="Skip hashing remote-only media blobs (for metadata-only runners publishing via publish-delta)")
    args = parser.parse_args()
    if not args.store.is_dir():
        parser.error("Expected an existing publication store")
    try:
        print(json.dumps(publish(LocalStore(args.store), args.rollback, player=args.player,
                                 player_revision=args.player_revision,
                                 companions_revision=args.companions_revision,
                                 verify_blobs=not args.no_verify_blobs), sort_keys=True))
    except Exception as error:
        print(f"Release aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
