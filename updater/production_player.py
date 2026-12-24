"""Build and immutably stage the C# player, songs page and optional story closure."""
import json
import shutil
import tempfile
from pathlib import Path

from . import companions, player_site
from .publication import ROOT, root_collections, root_pointer
from .storage import LocalStore


class PlayerBuildError(RuntimeError):
    pass


def _asset_refs(entry, output):
    if not isinstance(entry, dict):
        raise PlayerBuildError("Story manifest file entry is invalid")
    if "asset" in entry and "parts" not in entry:
        output.add(entry["asset"])
    elif "parts" in entry and "asset" not in entry and isinstance(entry["parts"], list):
        for part in entry["parts"]:
            if not isinstance(part, list) or len(part) < 3:
                raise PlayerBuildError("Story manifest split entry is invalid")
            output.add(part[1])
    else:
        raise PlayerBuildError("Story manifest file entry has no asset form")


def _manifest_refs(root, relative, assets):
    document = json.loads((root / relative).read_bytes())
    files = document.get("files")
    if not isinstance(files, dict):
        raise PlayerBuildError(f"Story manifest has no files: {relative}")
    logical = {}
    for path, entry in files.items():
        logical[path] = entry
        _asset_refs(entry, assets)
    for group in (document.get("languages") or {}).values():
        if not isinstance(group, dict) or not isinstance(group.get("files"), dict):
            raise PlayerBuildError(f"Story language group is invalid: {relative}")
        for path, entry in group["files"].items():
            logical[path] = entry
            _asset_refs(entry, assets)
    # Runtime resource descriptors own additional content-addressed blobs not repeated in manifest.files.
    for path, entry in logical.items():
        if not path.startswith("resources/") or not isinstance(entry, dict):
            continue
        # Decode only whole JSON descriptors; split resources are intentionally rejected here because C# writes them whole.
        if "asset" in entry:
            blob = root / entry["asset"]
            try: descriptor = json.loads(blob.read_bytes())
            except (OSError, ValueError) as error: raise PlayerBuildError(f"Invalid resource descriptor: {path}") from error
            for artifact in descriptor.get("artifacts", []):
                asset = artifact.get("asset") if isinstance(artifact, dict) else None
                if not isinstance(asset, str): raise PlayerBuildError(f"Resource descriptor has no artifact asset: {path}")
                assets.add(asset)
    return document


def _story_companion_source(root):
    names = {"build.json"}
    all_story_models = set()
    for prefix in ("", "jp/"):
        stories_path = root / f"{prefix}stories.json"
        if not stories_path.is_file():
            continue
        site_required = {f"{prefix}stories.json", f"{prefix}models.json", f"{prefix}charts.json"}
        if not all((root / path).is_file() for path in site_required):
            raise PlayerBuildError(f"C# story root {prefix or 'intl'} is missing an index")
        stories = json.loads(stories_path.read_bytes())
        models = json.loads((root / f"{prefix}models.json").read_bytes())
        if stories.get("format") != "ournotes.stories/1" or models.get("format") != 2:
            raise PlayerBuildError("C# story/model index format mismatch")
        model_rows, story_rows = models.get("models"), stories.get("stories")
        if not isinstance(model_rows, list) or not isinstance(story_rows, list) or not story_rows:
            raise PlayerBuildError("C# player has no story rows")
        names.update(site_required)
        assets = set()
        for row in model_rows:
            rel = row.get("manifest") if isinstance(row, dict) else None
            if not isinstance(rel, str) or not rel.startswith("models/"):
                raise PlayerBuildError("C# models index has an unsafe manifest")
            names.add(prefix + rel)
            _manifest_refs(root, prefix + rel, assets)
        for row in story_rows:
            rel = row.get("manifest") if isinstance(row, dict) else None
            if not isinstance(rel, str) or not rel.startswith("stories/"):
                raise PlayerBuildError("C# stories index has an unsafe manifest")
            names.add(prefix + rel)
            document = _manifest_refs(root, prefix + rel, assets)
            model_refs = document.get("models", {})
            if not isinstance(model_refs, dict):
                raise PlayerBuildError("C# story model refs are invalid")
            for model_id, model_path in model_refs.items():
                if model_path != f"models/{model_id}.json":
                    raise PlayerBuildError("C# story model ref escapes its regional site")
                all_story_models.add(prefix + model_path)
        page_found = False
        for directory in ("story", "live2d"):
            page = root / prefix / directory
            if not page.is_dir():
                raise PlayerBuildError(f"C# player output is missing {prefix}{directory} page")
            for path in page.rglob("*"):
                if path.is_symlink():
                    raise PlayerBuildError("C# player page contains a symlink")
                if path.is_file():
                    names.add(path.relative_to(root).as_posix())
                    page_found = True
        if not page_found:
            raise PlayerBuildError(f"C# player root {prefix or 'intl'} has no story page files")
        for bundle in companions._PLAYER_BUNDLES:
            name = prefix + bundle
            if not (root / name).is_file():
                raise PlayerBuildError(f"C# player output is missing {name}")
            names.add(name)
            source_map = root / (name + ".map")
            if source_map.is_file():
                names.add(name + ".map")
        for asset in assets:
            if not isinstance(asset, str) or not asset.startswith("assets/"):
                raise PlayerBuildError("Story closure contains an unsafe asset reference")
            names.add(prefix + asset)
    names.update(_songs_source(root))
    if not all_story_models:
        raise PlayerBuildError("Story roots have no Live2D model references")
    return names


def _songs_source(root):
    names = set()
    songs = root / "songs"
    if songs.is_symlink() or not songs.is_dir():
        raise PlayerBuildError("Pinned player output has no songs page")
    for path in songs.rglob("*"):
        if path.is_symlink():
            raise PlayerBuildError("Songs page contains a symlink")
        if path.is_file():
            names.add(path.relative_to(root).as_posix())
    if "songs/index.html" not in names:
        raise PlayerBuildError("Pinned player output has no songs page")
    return names


def _copy_player_pages(root, player_source, player_commit, *, skip_stories=False):
    source = Path(player_source).absolute()
    if source.is_symlink() or not source.is_dir():
        raise PlayerBuildError("Pinned ournotes-player source checkout is unavailable")
    try:
        import subprocess
        head = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              stdin=subprocess.DEVNULL, timeout=30).stdout.strip().lower()
    except (OSError, subprocess.SubprocessError):
        raise PlayerBuildError("Cannot verify pinned player checkout") from None
    if head != player_commit:
        raise PlayerBuildError("Pinned player checkout commit differs from build provenance")

    def copy_tree(origin, destination):
        if origin.is_symlink() or not origin.is_dir():
            raise PlayerBuildError("Pinned player page is missing or unsafe")
        for path in origin.rglob("*"):
            if path.is_symlink():
                raise PlayerBuildError("Pinned player page contains a symlink")
            if not path.is_file():
                continue
            target = destination / path.relative_to(origin)
            target.parent.mkdir(parents=True, exist_ok=True)
            # The pinned player commit, not the static-base package, owns these consumer pages.
            shutil.copyfile(path, target)

    copy_tree(source / "examples/live2d", root / "live2d")
    copy_tree(source / "examples/songs", root / "songs")
    regions = (root,) if skip_stories else (root, root / "jp")
    if not skip_stories:
        # Story consumers use independent regional site roots.
        for region in regions:
            copy_tree(source / "examples/story-list", region / "story")
        copy_tree(source / "examples/live2d", root / "jp" / "live2d")
    bundles = companions._PLAYER_BUNDLES
    if skip_stories:
        bundles = bundles - {"ournotes-player.story.element.min.js"}
    for bundle_name in sorted(bundles):
        origin = source / "dist" / bundle_name
        if origin.is_symlink() or not origin.is_file():
            raise PlayerBuildError(f"Pinned player bundle is missing: {bundle_name}")
        for region in regions:
            shutil.copyfile(origin, region / bundle_name)
        map_file = source / "dist" / (bundle_name + ".map")
        if map_file.is_file():
            if map_file.is_symlink():
                raise PlayerBuildError("Pinned player source map is a symlink")
            for region in regions:
                shutil.copyfile(map_file, region / map_file.name)
    manifest = root / "build.json"
    data = {"format": "moenotes.player-build/1", "player_commit": player_commit}
    manifest.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")


def _family_set(metadata):
    families = set(metadata.get("families", ()))
    counts = metadata.get("counts", {})
    for family in ("recognition", "songs", "game_ui", "story_site", "slidepuzzle"):
        if counts.get(family):
            families.add(family)
    return families


def _covers_families(previous, current):
    """True when a newly staged closure keeps every previously published companion family."""
    if not _family_set(previous) <= _family_set(current):
        return False
    return set(previous.get("game_ui", ())) <= set(current.get("game_ui", ()))


def _stage_story_companions(backend, root, previous=None, *, skip_stories=False, extra_sources=()):
    extras = [Path(source).absolute() for source in extra_sources]
    for extra in extras:
        if extra.is_symlink() or not extra.is_dir():
            raise PlayerBuildError("Extra companion source is missing or unsafe")
    if skip_stories:
        names = _songs_source(root) | {"build.json"}
    else:
        names = _story_companion_source(root)
    with tempfile.TemporaryDirectory(prefix="player-companions-") as temp_name:
        staging = Path(temp_name) / "source"
        staging.mkdir()
        for name in sorted(names):
            destination = staging / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if name in {"charts.json", "jp/charts.json"}:
                destination.write_text(json.dumps({"format": 2, "charts": []}, separators=(",", ":")), encoding="utf-8")
                continue
            source = root / name
            if source.is_symlink() or not source.is_file():
                raise PlayerBuildError(f"Story companion file is missing or unsafe: {name}")
            shutil.copyfile(source, destination)
        if extras:
            from deploy.prepare_sites import prepare as prepare_sites
            merged = Path(temp_name) / "merged"
            prepare_sites(merged, sources=[staging, *extras])
            staged_root = merged
            _, new_metadata = companions.verify(staged_root)
        else:
            staged_root = staging
            _, new_metadata = companions.verify(staged_root)
        if skip_stories and previous is not None:
            _, prior_metadata = companions.restore(backend, previous)
            if not _covers_families(prior_metadata, new_metadata):
                # Verify the new closure but retain the previous complete companion closure.
                return previous
        revision = companions.stage(backend, staged_root, previous)
    companions.restore(backend, revision)
    return revision


def build(source, store, apk_data, player_source, player_commit, *, skip_stories=False, extra_companions=()):
    """Build charts/models and optional ADV stories from pinned C# and player inputs."""
    output = source.build_player(skip_stories=skip_stories)
    root = Path(output["path"])
    if root.is_symlink() or not root.is_dir():
        raise PlayerBuildError("C# player output is not a local directory")
    apks = Path(apk_data)
    if apks.is_symlink() or not apks.is_dir():
        raise PlayerBuildError("Verified APK-derived input directory is missing")
    destination = root / "apk-data"
    if destination.exists():
        raise PlayerBuildError("C# player output already contains APK data")
    shutil.copytree(apks, destination, symlinks=False)
    if skip_stories and (output.get("story_count") != 0 or output.get("story_models") != 0
                         or any((region / name).exists() for region in (root, root / "jp")
                                for name in ("stories.json", "stories", "story"))):
        raise PlayerBuildError("C# produced story output in a non-story build")
    _copy_player_pages(root, player_source, player_commit, skip_stories=skip_stories)

    files, counts = player_site.verify(root)
    if counts.get("charts", 0) <= 0 or counts.get("models", 0) <= 0 or counts.get("apk_data", 0) <= 0:
        raise PlayerBuildError("C# player output lacks charts, models, or APK-derived data")
    if (output.get("charts") != counts["charts"] or output.get("models") != counts["models"]
            or output.get("apk_sha256") != json.loads((destination / "apk.json").read_bytes())["apk"]["sha256"]
            or output.get("jp_apk_sha256") != json.loads((destination / "jp" / "apk.json").read_bytes())["apk"]["sha256"]):
        raise PlayerBuildError("C# player counts or APK provenance mismatch")

    backend = store if isinstance(store, LocalStore) else LocalStore(Path(store))
    pointer = backend.read(ROOT)
    prior_root = root_collections(backend, root_pointer(pointer)[0]) if pointer else {}
    player_revision = player_site.stage(backend, root, prior_root.get("player"))
    restored, saved_counts = player_site.restore(backend, player_revision)
    if restored != files or saved_counts != counts:
        raise PlayerBuildError("Staged player revision does not match its build")
    companions_revision = _stage_story_companions(backend, root, prior_root.get("companions"), skip_stories=skip_stories,
                                                  extra_sources=extra_companions)
    return dict(revision=player_revision, companions_revision=companions_revision,
                charts=counts["charts"], models=counts["models"], apk_data=counts["apk_data"],
                stories=output.get("story_count", 0), story_models=output.get("story_models", 0))
