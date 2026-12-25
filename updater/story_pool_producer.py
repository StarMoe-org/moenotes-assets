"""Independent incremental story pool producer (Milestone M7).

Bypasses `updater.companions` (128 GiB / 2M file budget) and `updater.site` (whole-site hardlink tree).
Tracks `(advId, region, clientVersion, resourceSnapshot, playbackMode)` fingerprints in
`story-pool/internal/producer-state.json` and shares the SHA-256 verification / atomic pool writer in
`updater.story_pool`.

CLI:
  python -B -m updater.story_pool_producer --pool-dir /srv/pool --region tw --specs specs.json
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable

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
    validate_region,
    verify_overlay_closure,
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
        except Exception as error:  # Fail closed: keep prior ready stories, manifests and state untouched.
            LOGGER.warning("story pool producer failed for advId=%s region=%s: %s", adv_id, spec_region, error)
            failures.append({"advId": adv_id, "error": str(error)[:500]})

    return {
        "region": default_region,
        "attempted": attempted,
        "skipped": skipped,
        "rebuilt": rebuilt,
        "ready": attempted - len(failures) - skipped,
        "failed": len(failures),
        "blobsWritten": pool.blobs_written,
        "blobsSkipped": pool.blobs_skipped,
        "failures": failures,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Incremental Story atomic pool producer (M7).")
    parser.add_argument("--pool-dir", required=True, help="Pool root directory containing story-pool/")
    parser.add_argument("--region", help="Default region for candidate specs without their own region")
    parser.add_argument("--specs", required=True, help="Path to JSON list of candidate story specs (or '-' for stdin)")
    parser.add_argument("--build-command", help="Optional default build command template ({work_dir}, {advId})")
    parser.add_argument("--push", action="store_true", help="Push changed pool files via pool-push rsync afterwards")
    parser.add_argument("--host", help="Remote static assets server host for --push")
    parser.add_argument("--user", default="moenotes-assets-deploy")
    parser.add_argument("--identity")
    parser.add_argument("--known-hosts")
    parser.add_argument("--ssh-port", type=int, default=22)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    raw = sys.stdin.read() if args.specs == "-" else Path(args.specs).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    specs = parsed.get("stories") if isinstance(parsed, dict) else parsed
    if not isinstance(specs, list):
        raise SystemExit("--specs must decode to a JSON list of story specs")

    builder_override = None
    if args.build_command:
        template = args.build_command

        def default_builder(spec: dict[str, Any], work_dir: Path) -> str | Path:
            enriched = dict(spec)
            enriched["command"] = shlex.split(template.format(work_dir=str(work_dir), advId=str(spec["advId"])))
            return default_story_builder(enriched, work_dir)

        builder_override = default_builder

    summary = produce_story_pool(specs, args.pool_dir, args.region, builder=builder_override)
    if args.push:
        if not args.host:
            raise SystemExit("--host is required with --push")
        for command in build_pool_push_rsync_commands(
            args.pool_dir,
            host=args.host,
            user=args.user,
            identity=args.identity,
            known_hosts=args.known_hosts,
            port=args.ssh_port,
        ):
            subprocess.run(command, check=True)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
