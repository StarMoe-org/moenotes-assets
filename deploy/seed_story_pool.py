#!/usr/bin/python3
"""SHA-256 self-verifying migration of legacy story sites into the independent atomic story pool (M7).

Reads `<source_root>/stories.json` (`ournotes.stories/1`) and every `stories/<advId>.json`
(`ournotes.story-manifest/2`), collects the runtime descriptor closure (common files, all committed
language groups, referenced `models/<id>.json` files and 2/3/4-tuple `parts`), strips dead/bloat files
(`sources/*`, `resources/*`, `story/<id>.json`), verifies every blob's SHA-256 / size / stored wire length,
and writes thin manifests plus `pool-ready-<region>.json` under `story-pool/internal/` and mirrors browser-readable
copies under `story-pool/meta/` (enabled by default).

Example:
  python -B -m deploy.seed_story_pool --source https://storage.bdon.moe/moenotes \
      --pool-dir /srv/pool --region tw --workers 4
  python -B -m deploy.seed_story_pool --source https://storage.bdon.moe/moenotes/jp \
      --pool-dir /srv/pool --region jp
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import subprocess
import sys
import traceback
from typing import Any

if __package__ in (None, ""):  # Support direct `python -B deploy/seed_story_pool.py ...`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.story_pool import (  # noqa: E402
    DEFAULT_POOL_PORT,
    DEFAULT_POOL_USER,
    STORIES_INDEX_FORMAT,
    StoryPoolError,
    StoryPoolIngester,
    atomic_write_json,
    build_pool_push_rsync_cmd,
    build_pool_push_rsync_commands,
    sync_public_story_meta,
    validate_region,
)


def seed_story_pool(
    source_root: str | Path,
    pool_dir: str | Path,
    region: str,
    *,
    workers: int = 4,
    ingester: StoryPoolIngester | None = None,
    publish_public_meta: bool = True,
    adv_story_cs: str | Path | None = None,
) -> dict[str, Any]:
    """Migrate a legacy story site into `<pool_dir>/story-pool` and return the JSON summary report."""
    validate_region(region)
    pool = ingester if ingester is not None else StoryPoolIngester(pool_dir)
    raw_index = pool.get_source_bytes(source_root, "stories.json")
    try:
        index = json.loads(raw_index.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise StoryPoolError(f"invalid stories.json from {source_root}: {error}") from error
    if not isinstance(index, dict) or index.get("format") != STORIES_INDEX_FORMAT or not isinstance(index.get("stories"), list):
        raise StoryPoolError(f"{source_root}/stories.json is not {STORIES_INDEX_FORMAT}")

    entries: list[Any] = index["stories"]
    attempted = len(entries)
    ready_rows: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    def _attempt(item: Any) -> tuple[int | None, dict[str, Any] | None, str | None]:
        adv_id = item.get("advId") if isinstance(item, dict) else None
        if type(adv_id) is not int or adv_id <= 0:
            return (adv_id if type(adv_id) is int else None, None, "index entry has an invalid advId")
        try:
            # commit=False: main thread writes thin manifest + ready index only after whole story verified.
            result = pool.ingest_story(source_root, region, adv_id, index_entry=item, commit=False)
            return adv_id, result, None
        except Exception as error:  # Isolate per-story failures; one bad story never aborts the seed batch.
            return adv_id, None, str(error)[:500]

    worker_count = max(1, int(workers))
    results: list[tuple[int, dict[str, Any] | None, str | None]] = []
    if worker_count == 1:
        for item in entries:
            results.append(_attempt(item))
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(_attempt, item) for item in entries]
            for future in as_completed(futures):
                results.append(future.result())

    ordered = sorted(results, key=lambda row: (row[0] if row[0] is not None else -1))
    for adv_id, result, error in ordered:
        if result is not None and adv_id is not None:
            atomic_write_json(pool.internal_dir / "manifests" / region / f"{adv_id}.json", result["thinManifest"])
            if publish_public_meta and pool.publish_public_meta:
                atomic_write_json(pool.meta_dir / "manifests" / region / f"{adv_id}.json", result["thinManifest"])
            ready_rows.append(result["readyEntry"])
        else:
            failures.append({"advId": adv_id, "error": error or "unknown story seed failure"})

    ready_rows.sort(key=lambda row: row["advId"])
    # Rebuild pool-ready for this region from verified closures only (atomic rename).
    pool.update_pool_ready(region, {row["advId"]: row for row in ready_rows}, replace=True)
    if publish_public_meta:
        sync_public_story_meta(pool_dir, adv_story_cs=adv_story_cs, regions=[region])

    return {
        "region": region,
        "attempted": attempted,
        "ready": len(ready_rows),
        "failed": len(failures),
        "blobsWritten": pool.blobs_written,
        "blobsSkipped": pool.blobs_skipped,
        "failures": failures,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Seed the independent content-addressed story pool from a legacy site.")
    parser.add_argument("--source", required=True, help="Legacy story site root URL or local directory")
    parser.add_argument("--pool-dir", required=True, help="Local pool root (containing story-pool/)")
    parser.add_argument("--region", required=True, help="Pool region key (e.g. tw or jp)")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent story fetch workers (default: 4)")
    parser.add_argument("--publish-meta", action=argparse.BooleanOptionalAction, default=True,
                        help="Write browser-readable metadata under story-pool/meta/ (default: enabled)")
    parser.add_argument("--adv-story-cs", type=Path, help="Optional CSharp/AdvStory.cs to emit meta/adv-field-map.json")
    parser.add_argument("--push", action="store_true", help="rsync-push the pool via the pool-push SSH gate afterwards")
    parser.add_argument("--host", help="Remote static assets server host for --push")
    parser.add_argument("--user", default=DEFAULT_POOL_USER, help="Restricted deploy SSH user")
    parser.add_argument("--identity", help="Pinned SSH private key path")
    parser.add_argument("--known-hosts", help="Pinned known_hosts file path")
    parser.add_argument("--ssh-port", type=int, default=DEFAULT_POOL_PORT)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Exit 0 on full success, 1 on isolated per-story failures only, 2 on fatal errors."""
    try:
        args = _build_arg_parser().parse_args(argv)
        summary = seed_story_pool(
            args.source, args.pool_dir, args.region, workers=args.workers,
            publish_public_meta=args.publish_meta, adv_story_cs=args.adv_story_cs,
        )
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
