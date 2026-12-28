"""Independent incremental story pool producer (Milestone M7).

Bypasses `updater.companions` (128 GiB / 2M file budget) and `updater.site` (whole-site hardlink tree).
Tracks `(advId, region, clientVersion, resourceSnapshot, playbackMode)` fingerprints in
`story-pool/internal/producer-state.json` and shares the SHA-256 verification / atomic pool writer in
`updater.story_pool`.

CLI:
  python -B -m updater.story_pool_producer --pool-dir /srv/pool --region tw --specs specs.json
  python -B -m updater.story_pool_producer --pool-dir /srv/pool --from-release --regions tw,jp --sync-meta
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import traceback
from typing import Any, Callable, Iterable, Iterator

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.story_pool import (  # noqa: E402
    ASSET_PATH_RE,
    STORY_MANIFEST_FORMAT,
    StoryPoolError,
    StoryPoolIngester,
    atomic_write_json,
    build_pool_push_rsync_commands,
    iter_descriptor_blobs,
    sanitize_files,
    sync_public_story_meta,
    validate_region,
    verify_overlay_closure,
)
from updater.story_assembly import (  # noqa: E402
    build_adv_field_map,
    extract_story_media_map_from_pool,
    write_adv_field_map,
)
from updater.story_pack import (  # noqa: E402
    pack_stories_incremental,
    prune_loose_packed_assets,
    read_pool_blob_or_cdn,
)

__all__ = [
    "produce_story_pool", "main", "read_pool_blob_or_cdn", "pack_stories_incremental",
]

DEFAULT_PUBLIC_POOL_BASE = "https://storage-next.bdon.moe/moenotes-assets/pool/story-pool/"

# C# AssetService.PlayerScopes: plan only scopes matching selected story regions by default.
PLAYER_CATALOG_SCOPES = (
    ("tw", "zh-Hant"), ("tw", "zh-Hans"), ("en", "en"), ("kr", "ko"), ("jp", "ja"),
)

LOGGER = logging.getLogger("updater.story_pool_producer")
PRODUCER_STATE_FORMAT = "moenotes.story-pool-producer-state/1"

# builder(spec, work_dir) -> built site source root (local dir or HTTP base URL) or None (use work_dir itself).
StoryBuilder = Callable[[dict[str, Any], Path], str | Path | None]


def story_fingerprint(spec: dict[str, Any], default_region: str | None = None) -> list[Any]:
    adv_id = spec.get("advId")
    region = spec.get("region", default_region)
    playback_mode = 1 if spec.get("playbackMode", 0) == 1 else 0
    return [adv_id, region, spec.get("clientVersion"), spec.get("resourceSnapshot"), playback_mode]


def default_story_builder(spec: dict[str, Any], work_dir: Path) -> str | Path:
    """Default adapter: runs an external build command (e.g. nnnotes story/storyhost) or ingests a pre-built site.

    - `siteDir`: pre-built local story site directory (returned directly; blobs stream from it with SHA checks).
    - `sourceRoot`: URL or local directory of an already built story site to ingest from.
    - `command`: argv list (with `{work_dir}` / `{advId}` placeholders) that writes a site into `work_dir` (or
      `{work_dir}/site` when `outputSubdir` defaults to `site`).
    """
    if isinstance(spec.get("siteDir"), str) and spec["siteDir"].strip():
        return spec["siteDir"]
    if isinstance(spec.get("sourceRoot"), str) and spec["sourceRoot"].strip():
        return spec["sourceRoot"]
    command = spec.get("command")
    if isinstance(command, list) and all(isinstance(part, str) for part in command) and command:
        argv = [part.format(work_dir=str(work_dir), advId=str(spec["advId"])) for part in command]
        subprocess.run(argv, cwd=str(work_dir), check=True, timeout=float(spec.get("buildTimeout", 1800)))
        output_subdir = spec.get("outputSubdir", "site")
        candidate = work_dir / output_subdir
        return candidate if candidate.is_dir() else work_dir
    raise StoryPoolError("candidate spec must provide siteDir, sourceRoot or command for the default builder")


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_state(ingester: StoryPoolIngester) -> dict[str, Any]:
    doc = _read_json(ingester.internal_dir / "producer-state.json")
    if isinstance(doc, dict) and isinstance(doc.get("stories"), dict):
        return doc["stories"]
    return {}


def _write_state(ingester: StoryPoolIngester, stories_state: dict[str, Any]) -> None:
    atomic_write_json(
        ingester.internal_dir / "producer-state.json",
        {"format": PRODUCER_STATE_FORMAT, "stories": stories_state},
    )


def _manifest_and_ready_ok(
    ingester: StoryPoolIngester,
    region: str,
    adv_id: int,
    playback_mode: int,
    ready_ids: set[int],
) -> bool:
    """Check local thin manifest + pool-ready membership + referenced blob presence before skipping."""
    if adv_id not in ready_ids:
        return False
    manifest_path = ingester.internal_dir / "manifests" / region / f"{adv_id}.json"
    thin = _read_json(manifest_path)
    if not isinstance(thin, dict) or thin.get("format") != STORY_MANIFEST_FORMAT or thin.get("advId") != adv_id:
        return False
    try:
        files = sanitize_files(thin.get("files"))
        languages = {lang: {"files": sanitize_files(g.get("files"))} for lang, g in (thin.get("languages") or {}).items()}
    except StoryPoolError:
        return False
    try:
        verify_overlay_closure(playback_mode, files, languages, thin.get("host"))
    except StoryPoolError:
        return False
    for files_map in [files, *(group["files"] for group in languages.values())]:
        for descriptor in files_map.values():
            for asset, _, _ in iter_descriptor_blobs(descriptor):
                if not ASSET_PATH_RE.fullmatch(asset) or not (ingester.story_pool_dir / asset).is_file():
                    return False
    return True


def produce_story_pool(
    specs: Iterable[dict[str, Any]],
    pool_dir: str | Path,
    region: str | None = None,
    *,
    builder: StoryBuilder | None = None,
    ingester: StoryPoolIngester | None = None,
    extract_media_maps: bool = False,
    publish_public_meta: bool = True,
    adv_field_map: dict[str, Any] | None = None,
    pack_stories: bool = True,
    public_pool_base: str | None = None,
    prune_packed_scope: str | None = None,
) -> dict[str, Any]:
    """Incrementally build/ingest changed story specs into the shared content-addressed pool.

    Unchanged fingerprints whose thin manifest and pool-ready row still verify are skipped. A failed build or
    verification never touches an existing ready manifest, pool-ready row, or stored fingerprint.
    """
    default_region = validate_region(region) if region is not None else None
    pool = ingester if ingester is not None else StoryPoolIngester(pool_dir)
    do_build = builder if builder is not None else default_story_builder

    stories_state = _load_state(pool)
    ready_cache: dict[str, set[int]] = {}

    def ready_ids_for(reg: str) -> set[int]:
        if reg not in ready_cache:
            ready_doc = pool.read_pool_ready(reg)
            ids: set[int] = set()
            if ready_doc:
                for row in ready_doc.get("stories", []):
                    if isinstance(row, dict) and type(row.get("advId")) is int:
                        ids.add(row["advId"])
            ready_cache[reg] = ids
        return ready_cache[reg]

    spec_list = list(specs)
    attempted = len(spec_list)
    skipped = 0
    rebuilt = 0
    failures: list[dict[str, Any]] = []
    pack_targets: list[tuple[str, int]] = []
    pack_summary: dict[str, Any] = {"storiesUpdated": 0, "uniquePacksReferenced": 0}
    prune_summary: dict[str, Any] | None = None

    for spec in spec_list:
        if not isinstance(spec, dict):
            failures.append({"advId": None, "error": "story spec must be an object"})
            continue
        adv_id = spec.get("advId")
        spec_region = spec.get("region", default_region)
        if type(adv_id) is not int or adv_id <= 0 or not isinstance(spec_region, str):
            failures.append({"advId": adv_id if type(adv_id) is int else None, "error": "spec needs positive advId and region"})
            continue
        playback_mode = 1 if spec.get("playbackMode", 0) == 1 else 0

        try:
            validate_region(spec_region)
            fingerprint = story_fingerprint(spec, default_region)
            prior = stories_state.get(str(adv_id))
            if (
                isinstance(prior, dict)
                and prior.get("fingerprint") == fingerprint
                and _manifest_and_ready_ok(pool, spec_region, adv_id, playback_mode, ready_ids_for(spec_region))
            ):
                skipped += 1
                continue

            with tempfile.TemporaryDirectory(prefix=f"story-pool-{spec_region}-{adv_id}-") as temp_dir:
                work_dir = Path(temp_dir)
                built_root = do_build(spec, work_dir)
                source_root = built_root if built_root is not None else work_dir
                # Verification + thin manifest atomic write happen inside ingest_story after full closure checks.
                result = pool.ingest_story(
                    source_root, spec_region, adv_id, index_entry=spec, manifest=None, commit=True
                )

            pool.update_pool_ready(spec_region, {adv_id: result["readyEntry"]})
            ready_ids_for(spec_region).add(adv_id)
            stories_state[str(adv_id)] = {"fingerprint": fingerprint, "region": spec_region}
            _write_state(pool, stories_state)
            rebuilt += 1
            if extract_media_maps:
                try:
                    extract_story_media_map_from_pool(
                        pool_dir, spec_region, adv_id, adv_field_map=adv_field_map,
                        publish_public_meta=publish_public_meta,
                    )
                    pack_targets.append((spec_region, adv_id))
                except Exception as map_error:  # Stage 1 thin manifest remains playable if Stage 2 extraction fails.
                    LOGGER.warning("media-map extraction skipped for advId=%s region=%s: %s", adv_id, spec_region, map_error)
        except Exception as error:  # Fail closed: keep prior ready stories, manifests and state untouched.
            LOGGER.warning("story pool producer failed for advId=%s region=%s: %s", adv_id, spec_region, error)
            failures.append({"advId": adv_id, "error": str(error)[:500]})

    # Optional Scheme Q incremental packs: strictly additive, fault-isolated so a pack failure
    # never fails story ingestion (media-maps without 'packs' simply use loose CAS files).
    if pack_stories and pack_targets:
        try:
            cdn_base = (
                public_pool_base
                or os.environ.get("MOENOTES_PUBLIC_POOL_BASE")
                or DEFAULT_PUBLIC_POOL_BASE
            )
            pack_summary = pack_stories_incremental(
                pool_dir, pack_targets,
                public_pool_base=cdn_base,
                publish_public_meta=publish_public_meta,
            )
            if (
                prune_packed_scope
                and pack_summary.get("storiesUpdated", 0) > 0
                and not pack_summary.get("storyErrors")
            ):
                prune_summary = prune_loose_packed_assets(
                    pool_dir,
                    scope=prune_packed_scope,
                    keep_audio=True,
                    verify_packs=True,
                    apply=True,
                    allow_unpacked_stories=False,
                    allow_remote_pack_manifests=True,
                )
        except Exception as pack_error:
            LOGGER.warning("story pre-packing skipped (loose CAS fallback intact): %s", pack_error)

    if publish_public_meta:
        if adv_field_map is not None:
            write_adv_field_map(pool_dir, adv_field_map, publish_public_meta=True)
        sync_public_story_meta(pool_dir)

    out_summary: dict[str, Any] = {
        "region": default_region,
        "attempted": attempted,
        "skipped": skipped,
        "rebuilt": rebuilt,
        "ready": attempted - len(failures) - skipped,
        "failed": len(failures),
        "blobsWritten": pool.blobs_written,
        "blobsSkipped": pool.blobs_skipped,
        "failures": failures,
        "storyPacks": pack_summary,
    }
    if prune_summary is not None:
        out_summary["prunedLoose"] = prune_summary
    return out_summary


def parse_regions(value: str | Iterable[str]) -> list[str]:
    raw = value.split(",") if isinstance(value, str) else list(value)
    regions: list[str] = []
    for item in raw:
        for token in str(item).split(","):
            token = token.strip()
            if token:
                regions.append(validate_region(token))
    if not regions:
        raise StoryPoolError("at least one region is required")
    return list(dict.fromkeys(regions))


@contextmanager
def _player_env(master_root: Path, apk_data: Path) -> Iterator[None]:
    keys = ("MOENOTES_PLAYER_MASTER_ROOT", "MOENOTES_PLAYER_APK_DATA")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["MOENOTES_PLAYER_MASTER_ROOT"] = str(master_root)
    os.environ["MOENOTES_PLAYER_APK_DATA"] = str(apk_data)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _master_snapshot_label(master_root: Path, region: str) -> str:
    try:
        doc = json.loads((master_root / "current_version.json").read_text(encoding="utf-8"))
        entry = doc.get("regions", {}).get(region)
        if isinstance(entry, dict) and isinstance(entry.get("version"), (str, int)):
            return str(entry["version"])
        if isinstance(entry, dict) and isinstance(entry.get("data_version"), str):
            return entry["data_version"]
    except (OSError, ValueError):
        pass
    return "unknown"


def _ready_adv_ids(pool: StoryPoolIngester, region: str) -> set[int]:
    doc = pool.read_pool_ready(region)
    ids: set[int] = set()
    for row in (doc or {}).get("stories", []):
        if isinstance(row, dict) and type(row.get("advId")) is int and row["advId"] > 0:
            ids.add(row["advId"])
    return ids


@contextmanager
def release_story_specs(
    pool_dir: str | Path,
    regions: Iterable[str],
    *,
    max_stories: int,
    master_root: str | Path,
    apk_data: str | Path,
    assembly: str | Path,
    config: str | Path,
    source_opener: Callable[..., Any] | None = None,
    story_failures: list[dict[str, Any]] | None = None,
    skip_tw_covered_jp: bool = True,
) -> Iterator[list[dict[str, Any]]]:
    """Build candidate C# story sites (`stories_only=True`) and keep the C# source temp dir alive while yielding specs.

    C# story builds isolate per-episode failures (`isolate_story_errors=True`); isolated failures reported by C#
    are appended to `story_failures` when a list is supplied so `main()` can report exit 1 after sync/push.

    For `max_stories > 0`:
    - When `skip_tw_covered_jp` is true (the default, matching `nnnotes/story-site.yml` and moenotes'
      `mergeStorySiteEntries`), advIds already ready in `tw` are skipped for `jp` too. So for `["jp"]` runs (even when
      `max_stories == 0`) `tw`-ready IDs are added to `story_skip_ids`, and for `["tw", "jp"]` batches with
      `max_stories > 0` every `tw`-ready episode is already complete in both regions and skipped up front.
    - When `skip_tw_covered_jp` is false, only advIds already ready in EVERY requested region are skipped
      (intersection, not union), so an episode ready in `tw` but missing in `jp` is never skipped during backfill.
    """
    if type(max_stories) is not int or max_stories < 0:
        raise StoryPoolError("max_stories must be a non-negative integer")
    selected_regions = parse_regions(regions)
    master_path, apk_path = Path(master_root).resolve(), Path(apk_data).resolve()
    if not master_path.is_dir() or not apk_path.is_dir():
        raise StoryPoolError("master_root and apk_data must be existing directories")

    pool = StoryPoolIngester(pool_dir, publish_public_meta=False)
    tw_ready_ids: set[int] = set()
    if skip_tw_covered_jp and "jp" in selected_regions:
        tw_ready_ids = _ready_adv_ids(pool, "tw")

    skip_ids: set[int] = set()
    if max_stories > 0:
        if skip_tw_covered_jp and "tw" in selected_regions and "jp" in selected_regions:
            skip_ids |= tw_ready_ids
        else:
            per_region = [_ready_adv_ids(pool, reg) for reg in selected_regions]
            if per_region:
                skip_ids |= set.intersection(*per_region)
    if selected_regions == ["jp"] and tw_ready_ids:
        skip_ids |= tw_ready_ids

    if source_opener is None:
        from updater.source import open_source

        source_opener = open_source

    with _player_env(master_path, apk_path):
        with source_opener(assembly, config) as source:
            selected_scope_set = set(selected_regions)
            for scope_region, locale in PLAYER_CATALOG_SCOPES:
                if scope_region in selected_scope_set:
                    source.plan_catalog(scope_region, locale, skip_stories=False)
            result = source.build_stories(
                story_skip_ids=sorted(skip_ids) if skip_ids else None,
                story_batch_limit=max_stories,
                story_regions=selected_regions,
                isolate_story_errors=True,
            )
            if story_failures is not None and isinstance(result, dict):
                for item in result.get("story_failures") or []:
                    if isinstance(item, dict):
                        story_failures.append(dict(item))

            specs: list[dict[str, Any]] = []
            raw_path = result.get("path") if isinstance(result, dict) else None
            if isinstance(raw_path, str) and raw_path and Path(raw_path).is_dir():
                site_root = Path(raw_path).resolve()
                for reg in selected_regions:
                    reg_root = site_root / "jp" if reg == "jp" else site_root
                    index_path = reg_root / "stories.json"
                    if not index_path.is_file():
                        continue
                    index = json.loads(index_path.read_text(encoding="utf-8"))
                    rows = index.get("stories") if isinstance(index, dict) else None
                    if not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        adv_id = None
                        if isinstance(row.get("id"), str) and row["id"].isdigit():
                            adv_id = int(row["id"])
                        elif type(row.get("advId")) is int:
                            adv_id = row["advId"]
                        elif isinstance(row.get("manifest"), str) and row["manifest"].rsplit("/", 1)[-1].endswith(".json"):
                            stem = row["manifest"].rsplit("/", 1)[-1][:-5]
                            adv_id = int(stem) if stem.isdigit() else None
                        if not adv_id or adv_id <= 0:
                            continue
                        if skip_tw_covered_jp and reg == "jp" and adv_id in tw_ready_ids:
                            continue
                        specs.append({
                            "advId": adv_id,
                            "region": reg,
                            "clientVersion": _master_snapshot_label(master_path, reg),
                            "resourceSnapshot": _master_snapshot_label(master_path, reg),
                            "playbackMode": 1 if row.get("playbackMode") == 1 else 0,
                            "asset": row.get("asset") if isinstance(row.get("asset"), str) else "",
                            "title": row.get("title") if isinstance(row.get("title"), str) else None,
                            "siteDir": str(reg_root),
                        })
            yield specs


def build_release_story_specs(
    pool_dir: str | Path,
    regions: Iterable[str],
    *,
    max_stories: int,
    master_root: str | Path,
    apk_data: str | Path,
    assembly: str | Path,
    config: str | Path,
    source_opener: Callable[..., Any] | None = None,
    skip_tw_covered_jp: bool = True,
) -> list[dict[str, Any]]:
    """Build candidate C# story sites (`stories_only=True`) and return producer specs for ingestion."""
    with release_story_specs(
        pool_dir, regions, max_stories=max_stories, master_root=master_root,
        apk_data=apk_data, assembly=assembly, config=config, source_opener=source_opener,
        skip_tw_covered_jp=skip_tw_covered_jp,
    ) as specs:
        return specs


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Incremental Story atomic pool producer (M7).")
    parser.add_argument("--pool-dir", required=True, help="Pool root directory containing story-pool/")
    parser.add_argument("--region", help="Default region for candidate specs without their own region")
    parser.add_argument("--specs", help="Path to JSON list of candidate story specs (or '-' for stdin)")
    parser.add_argument("--from-release", action="store_true",
                        help="Build candidate story sites directly with C# asset-source before ingesting")
    parser.add_argument("--regions", default="tw,jp", help="Comma-separated regions for --from-release (default: tw,jp)")
    parser.add_argument("--max-stories", type=int, default=50, help="Max new stories per region batch (0 = all)")
    parser.add_argument("--include-tw-covered-jp", dest="skip_tw_covered_jp", action="store_false", default=True,
                        help="Also build/ingest JP episodes that are already ready in tw (disabled by default)")
    parser.add_argument("--master-root", type=Path, help="MasterData mirror root for --from-release")
    parser.add_argument("--apk-data", type=Path, help="Verified APK data directory for --from-release")
    parser.add_argument("--assembly", type=Path, default=Path("CSharp/bin/Release/net10.0/MoenotesAssets.dll"))
    parser.add_argument("--config", type=Path, help="C# runner TOML config for --from-release")
    parser.add_argument("--adv-story-cs", type=Path, help="CSharp/AdvStory.cs path to export adv-field-map.json")
    parser.add_argument("--extract-media-maps", action="store_true",
                        help="Extract Stage 2 media maps for rebuilt stories from verified pool blobs")
    parser.add_argument("--sync-meta", action="store_true",
                        help="Run sync-meta into story-pool/meta/ after producing")
    parser.add_argument("--build-command", help="Optional default build command template ({work_dir}, {advId})")
    parser.add_argument("--no-pack-stories", dest="pack_stories", action="store_false", default=True,
                        help="Disable additive MNPK/1 pre-packing of newly extracted story media maps")
    parser.add_argument("--public-pool-base", default=None,
                        help="Public pool base URL used to fetch SHA-verified shared blobs missing locally")
    parser.add_argument("--prune-packed-scope", choices=("l2d", "non-audio"), default=None,
                        help="After verified packing, prune local loose non-audio assets covered by local packs before push")
    parser.add_argument("--push", action="store_true", help="Push changed pool files via pool-push rsync afterwards")
    parser.add_argument("--host", help="Remote static assets server host for --push")
    parser.add_argument("--user", default="moenotes-assets-deploy")
    parser.add_argument("--identity")
    parser.add_argument("--known-hosts")
    parser.add_argument("--ssh-port", type=int, default=22)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Exit 0 on full success, 1 on isolated per-story failures only, 2 on fatal errors."""
    try:
        args = _build_arg_parser().parse_args(argv)
        field_map = None
        if args.adv_story_cs:
            field_map = build_adv_field_map(args.adv_story_cs)
            write_adv_field_map(args.pool_dir, field_map)

        builder_override = None
        if args.build_command:
            template = args.build_command

            def default_builder(spec: dict[str, Any], work_dir: Path) -> str | Path:
                enriched = dict(spec)
                enriched["command"] = shlex.split(template.format(work_dir=str(work_dir), advId=str(spec["advId"])))
                return default_story_builder(enriched, work_dir)

            builder_override = default_builder

        if args.from_release:
            if not (args.master_root and args.apk_data and args.config):
                raise StoryPoolError("--from-release requires --master-root, --apk-data and --config")
            regions = parse_regions(args.regions)
            build_failures: list[dict[str, Any]] = []
            with release_story_specs(
                args.pool_dir, regions, max_stories=args.max_stories,
                master_root=args.master_root, apk_data=args.apk_data,
                assembly=args.assembly, config=args.config,
                story_failures=build_failures,
                skip_tw_covered_jp=args.skip_tw_covered_jp,
            ) as specs:
                summary = produce_story_pool(
                    specs, args.pool_dir, args.region, builder=builder_override,
                    extract_media_maps=args.extract_media_maps, adv_field_map=field_map,
                    pack_stories=args.pack_stories,
                    public_pool_base=(args.public_pool_base or os.environ.get("MOENOTES_PUBLIC_POOL_BASE") or DEFAULT_PUBLIC_POOL_BASE),
                    prune_packed_scope=args.prune_packed_scope,
                )
            if build_failures:
                for item in build_failures:
                    row = dict(item)
                    if "advId" not in row and type(row.get("id")) is int:
                        row["advId"] = row["id"]
                    summary["failures"].append(row)
                summary["failed"] = len(summary["failures"])
        else:
            if not args.specs:
                raise StoryPoolError("either --specs or --from-release is required")
            raw = sys.stdin.read() if args.specs == "-" else Path(args.specs).read_text(encoding="utf-8")
            parsed = json.loads(raw)
            specs = parsed.get("stories") if isinstance(parsed, dict) else parsed
            if not isinstance(specs, list):
                raise StoryPoolError("--specs must decode to a JSON list of story specs")
            summary = produce_story_pool(
                specs, args.pool_dir, args.region, builder=builder_override,
                extract_media_maps=args.extract_media_maps, adv_field_map=field_map,
                pack_stories=args.pack_stories,
                public_pool_base=(args.public_pool_base or os.environ.get("MOENOTES_PUBLIC_POOL_BASE") or DEFAULT_PUBLIC_POOL_BASE),
                prune_packed_scope=args.prune_packed_scope,
            )
        if args.sync_meta:
            sync_meta_summary = sync_public_story_meta(args.pool_dir, adv_story_cs=args.adv_story_cs)
            summary["syncMeta"] = sync_meta_summary
        if args.push:
            if not args.host:
                raise StoryPoolError("--host is required with --push")
            for command in build_pool_push_rsync_commands(
                args.pool_dir,
                host=args.host,
                user=args.user,
                identity=args.identity,
                known_hosts=args.known_hosts,
                port=args.ssh_port,
            ):
                if Path(command[-2]).is_dir():
                    subprocess.run(command, check=True)
        print(json.dumps(summary, ensure_ascii=False))
        return 0 if summary["failed"] == 0 else 1
    except Exception:
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
