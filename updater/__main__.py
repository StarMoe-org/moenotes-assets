import argparse
import hashlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

from nnnotes import musicdata

from .assets import AssetUpdater, CatalogAssetUpdater, selection
from .diagnostics import summarize_suppression
from .jackets import JacketEncoder
from .master import MasterData, MasterError
from .music import MusicEncoder
from .pipeline import ConflictDuringBuild, SOURCES, Updater, run_pipelines
from . import production_player
from .production_player import build as build_player
from .publication import IntegrityError
from .replay import Replay
from .scores import ScoreUpdater
from .source import open_source
from .storage import LocalStore, S3Store


class PlayerPlanSource:
    """Pin a fresh worker's catalog scopes on first actual player or story request."""
    def __init__(self, source, snapshots):
        self.source = source
        self.expected = {(r, loc): (version, snapshot) for r, loc, version, snapshot in snapshots}
        self.planned = {}

    def _pin(self):
        if set(self.expected) != set(SOURCES.values()):
            raise IntegrityError("Player requires all five stored catalog snapshots")
        for language, scope in SOURCES.items():
            if language in self.planned:
                continue
            # No known probe: we need the full snapshot identity, not an unchanged flag.
            origin = self.source.plan_scores(*scope).get("source", {})
            actual = origin.get("resource_version"), origin.get("snapshot")
            region = origin.get("metadata_region")
            if ((origin.get("region"), origin.get("locale")) != scope or not region
                    or actual != self.expected[scope]):
                raise ConflictDuringBuild(f"Player catalog changed before assembly: {language}")
            self.planned[language] = region
        print(f"[player] catalog_plans={len(self.planned)} snapshots=verified", file=sys.stderr, flush=True)

    def build_player(self, **kwargs):
        self._pin()
        return self.source.build_player(**kwargs)

    def build_stories(self, **kwargs):
        self._pin()
        return self.source.build_stories(**kwargs)

    def finish(self):
        report = self.source.finish()
        stable = set(report["stable"])
        for language, region in self.planned.items():
            if region not in stable:
                raise ConflictDuringBuild(f"Player catalog changed during assembly: {language}")
        return report


def main():
    parser = argparse.ArgumentParser(description="Build shared assets and nnnotes music data in isolation.")
    parser.add_argument("--scope", choices=("jackets", "scores", "all", "assets"), default="jackets",
                        help="all includes jackets, scores, supported general catalog assets and the player by default")
    parser.add_argument("--skip-stories", action="store_true",
                        help="Defer story assets and skip player story production (scope all)")
    parser.add_argument("--player-only", action="store_true", help="Assemble from completed local language publications without rerunning extraction")
    parser.add_argument("--skip-player", action="store_true",
                        help="Build and verify selected language data without staging the multi-region player (scope all)")
    parser.add_argument("--force-player", action="store_true",
                        help="Force a full player rebuild even when its inputs are unchanged")
    parser.add_argument("--story-ids", help="Comma/space separated MasterAdv ids to build exactly (incremental story mode)")
    parser.add_argument("--story-batch-limit", help="Build at most N missing stories per run (0 or empty: all missing)")
    parser.add_argument("--asset", nargs=3, action="append", metavar=("CONVERTER", "PREFIX", "KEY"),
                        help="Repeat to select desired keys for --scope assets (image/text/audio/video/cri)")
    parser.add_argument("--master-root", help="MasterData sync HTTPS root or local mirror with index.json (scores/all)")
    parser.add_argument("--replay", action="store_true", help="Build replay and deck data (implies --deck --bgm)")
    parser.add_argument("--replay-engine", type=Path, help="Matching WASM replay package for --replay")
    parser.add_argument("--recommend-engine", type=Path, help="Matching WASM recommendation package for --replay-engine")
    parser.add_argument("--companions-source", type=Path, action="append",
                        help="Repeatable independently verified local companion closure merged into the player's companions")
    parser.add_argument("--bgm", action="store_true", help="Read actual BGM lengths from cue sheets (scores/all)")
    parser.add_argument("--deck", action="store_true", help="Measure chart expectations and replay seeds (scores/all)")
    parser.add_argument("--gekisou-aptitude", action="store_true", help="Also measure Gekisou aptitude with --deck")
    parser.add_argument("--stats-cache", type=Path, help="Local ournotes-sim cache directory for --deck")
    parser.add_argument("--offline", action="store_true", help="Retry music from an existing local score snapshot and local master mirror")
    parser.add_argument("--config", type=Path, help="C# TOML with version_url and regions")
    parser.add_argument("--assembly", type=Path, default=Path("CSharp/bin/Release/net10.0/MoenotesAssets.dll"))
    parser.add_argument("--language", action="append", choices=SOURCES, help="Repeat to select languages; default all five")
    parser.add_argument("--allow-tw-ja", action="store_true", help="Offer marked TW candidates for missing native JP jackets")
    parser.add_argument("--verify", action="store_true", help="Read and hash reused blobs too")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--store", type=Path, help="Separate local publication directory")
    target.add_argument("--s3-bucket", help="Isolated test bucket, uses the SDK environment")
    parser.add_argument("--prefix", help="Required with --s3-bucket, under pilot/")
    args = parser.parse_args()
    if args.replay:
        args.deck = args.bgm = True
    if args.replay_engine and not args.replay:
        parser.error("--replay-engine needs --replay")
    if args.recommend_engine and not args.replay_engine:
        parser.error("--recommend-engine needs --replay-engine")
    if (args.scope == "assets") != bool(args.asset):
        parser.error("--scope assets requires --asset and vice versa")
    if args.scope != "all" and (args.skip_stories or args.skip_player):
        parser.error("--skip-stories and --skip-player need --scope all")
    if args.companions_source and (args.scope != "all" or args.skip_player):
        parser.error("--companions-source needs a player build (--scope all without --skip-player)")
    story_mode = args.story_ids is not None or args.story_batch_limit is not None
    if story_mode and (args.scope != "all" or args.skip_player):
        parser.error("--story-ids and --story-batch-limit need a player build (--scope all without --skip-player)")
    story_ids = None
    story_batch_limit = None
    if args.story_ids is not None:
        try:
            story_ids = [int(token) for token in re.split(r"[,\s]+", args.story_ids.strip()) if token]
        except ValueError:
            parser.error("--story-ids must contain positive integer ids")
        if not story_ids or any(value <= 0 for value in story_ids):
            parser.error("--story-ids must contain positive integer ids")
        story_ids = sorted(set(story_ids))
    if args.story_batch_limit is not None:
        text = args.story_batch_limit.strip()
        try:
            story_batch_limit = 0 if text == "" else int(text)
        except ValueError:
            parser.error("--story-batch-limit must be a nonnegative integer")
        if story_batch_limit < 0:
            parser.error("--story-batch-limit must be a nonnegative integer")
    if args.player_only and (args.scope != "all" or args.skip_player or args.language or args.verify):
        parser.error("--player-only requires --scope all and complete stored publications")
    if args.scope == "all" and not args.skip_player:
        if args.language and set(args.language) != SOURCES.keys():
            parser.error("Player build requires all five languages; use --skip-player for a language-only build")
        if args.store is None:
            parser.error("Player build requires a local --store")
    if args.asset:
        try:
            selected = selection(args.asset)
        except ValueError as error:
            parser.error(str(error))
    if args.scope in ("scores", "all") and not args.master_root:
        parser.error("--scope scores/all needs --master-root")
    if args.bgm and args.scope not in ("scores", "all"):
        parser.error("--bgm needs --scope scores/all")
    if args.deck and args.scope not in ("scores", "all"):
        parser.error("--deck needs --scope scores/all")
    if not args.deck and (args.gekisou_aptitude or args.stats_cache):
        parser.error("--gekisou-aptitude and --stats-cache need --deck")
    if args.offline and (args.scope != "scores" or not args.store or "://" in args.master_root):
        parser.error("--offline needs --scope scores, --store and a local --master-root")
    if not args.offline and (not args.config or not args.config.is_file() or not args.assembly.is_file()):
        parser.error("TOML or assembly missing; build CSharp in Release mode first")
    if args.store is not None:
        if args.prefix is not None:
            parser.error("--prefix needs --s3-bucket")
        store = LocalStore(args.store)
    else:
        if not args.prefix or not args.prefix.startswith("pilot/"):
            parser.error("--s3-bucket needs a pilot/ subdirectory")
        import boto3
        store = S3Store(boto3.client("s3"), args.s3_bucket, args.prefix)
    started = time.monotonic()
    pipelines = []
    if not args.player_only:
        if args.scope == "assets":
            pipelines.append(AssetUpdater(store, selected, verify=args.verify))
        if args.scope in ("jackets", "all"):
            pipelines.append(Updater(store, JacketEncoder(), verify=args.verify, allow_tw_ja=args.allow_tw_ja))
        if args.scope == "all":
            pipelines.append(CatalogAssetUpdater(store, verify=args.verify, skip_stories=args.skip_stories))
        if args.scope in ("scores", "all"):
            deck = musicdata.Deck(aptitude=args.gekisou_aptitude, cache=args.stats_cache) if args.deck else None
            replay = Replay(deck, args.replay_engine, args.recommend_engine) if args.replay else None
            encoder = MusicEncoder(deck, bgm=args.bgm, replay=replay)
            scores = ScoreUpdater(store, MasterData(args.master_root, deck=args.deck), encoder, verify=args.verify)
            pipelines.append(scores)
    if args.offline:
        report = scores.replay(args.language)
    else:
        after_prepare = None
        if args.scope == "all" and not args.skip_player:
            apk_data = os.environ.get("MOENOTES_PLAYER_APK_DATA")
            if not apk_data or not Path(apk_data).is_dir():
                parser.error("--scope all requires verified MOENOTES_PLAYER_APK_DATA")
            master_root = os.environ.get("MOENOTES_PLAYER_MASTER_ROOT")
            if not master_root or not Path(master_root).is_dir():
                parser.error("--scope all requires verified MOENOTES_PLAYER_MASTER_ROOT")
            player_source = os.environ.get("MOENOTES_PLAYER_SOURCE")
            player_commit = os.environ.get("MOENOTES_PLAYER_COMMIT")
            if not player_source or not Path(player_source).is_dir() or not player_commit:
                parser.error("--scope all requires pinned MOENOTES_PLAYER_SOURCE and MOENOTES_PLAYER_COMMIT")
            assembly_sha256 = hashlib.sha256(args.assembly.read_bytes()).hexdigest()
            force_player = args.force_player or os.environ.get("MOENOTES_FORCE_PLAYER_REBUILD", "").strip().lower() in ("1", "true", "yes")
            def after_prepare(source):
                prepared_scores = None if args.player_only else getattr(scores, "prepared", None)
                snapshots = player_snapshots if args.player_only else None
                if isinstance(prepared_scores, dict):
                    try:
                        snapshots = production_player.catalog_snapshots_from_languages(prepared_scores)
                    except production_player.PlayerBuildError:
                        snapshots = None
                player = build_player(source, store, apk_data, player_source, player_commit,
                                      skip_stories=args.skip_stories,
                                      extra_companions=args.companions_source or (),
                                      force_rebuild=force_player, assembly_sha256=assembly_sha256,
                                      master_root=master_root, catalog_snapshots=snapshots,
                                      story_ids=story_ids, story_batch_limit=story_batch_limit)
                return dict(player_revision=player["revision"], companions_revision=player["companions_revision"],
                            player_reused=player.get("player_reused", False),
                            player_charts=player["charts"], player_models=player["models"], player_apk_data=player["apk_data"],
                            player_stories=player["stories"], player_story_models=player["story_models"],
                            player_story_ids=player.get("story_ids", []),
                            player_story_deferred=player.get("story_deferred", []))
        player_snapshots = production_player.catalog_snapshots_from_store(store) if args.player_only else None
        with open_source(args.assembly, args.config) as source:
            if args.player_only:
                source = PlayerPlanSource(source, player_snapshots)
            report = run_pipelines(source, args.language or SOURCES, pipelines, after_prepare=after_prepare)
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    print(json.dumps(report, sort_keys=True))
    return 1 if report["failures"] else 0


def failure_exit_code(error):
    return 75 if isinstance(error, (MasterError, ConflictDuringBuild)) else 2


def failure_message(error):
    if isinstance(error, (IntegrityError, MasterError, ConflictDuringBuild)):
        detail = " ".join(str(error).split())[:512]
        return f"Updater aborted ({type(error).__name__}): {detail}"
    return f"Updater aborted ({type(error).__name__}); verify the current revision before retrying."


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as error:
        if not isinstance(error, (IntegrityError, MasterError, ConflictDuringBuild)):
            traceback.print_exc(file=sys.stderr)
        print(failure_message(error), file=sys.stderr)
        exit_code = failure_exit_code(error)
    finally:
        summarize_suppression()
    sys.exit(exit_code)
