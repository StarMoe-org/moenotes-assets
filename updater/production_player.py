"""Build and immutably stage the C# player and its story companion closure."""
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
    for entry in files.values():
        _asset_refs(entry, assets)
    for group in (document.get("languages") or {}).values():
        if not isinstance(group, dict) or not isinstance(group.get("files"), dict):
            raise PlayerBuildError(f"Story language group is invalid: {relative}")
        for entry in group["files"].values():
            _asset_refs(entry, assets)
    return document


def _story_companion_source(root):
    required = {"stories.json", "models.json", "charts.json"}
    if not required <= {p.name for p in root.iterdir() if p.is_file()}:
        raise PlayerBuildError("C# player output is missing story/model indexes")
    stories = json.loads((root / "stories.json").read_bytes())
    models = json.loads((root / "models.json").read_bytes())
    if stories.get("format") != "ournotes.stories/1" or models.get("format") != 2:
        raise PlayerBuildError("C# story/model index format mismatch")
    names = set(required)
    assets = set()
    model_rows = models.get("models")
    story_rows = stories.get("stories")
    if not isinstance(model_rows, list) or not isinstance(story_rows, list) or not story_rows:
        raise PlayerBuildError("C# player has no story rows")
    for row in model_rows:
        rel = row.get("manifest") if isinstance(row, dict) else None
        if not isinstance(rel, str) or not rel.startswith("models/"):
            raise PlayerBuildError("C# models index has an unsafe manifest")
        names.add(rel)
        _manifest_refs(root, rel, assets)
    for row in story_rows:
        rel = row.get("manifest") if isinstance(row, dict) else None
        if not isinstance(rel, str) or not rel.startswith("stories/"):
            raise PlayerBuildError("C# stories index has an unsafe manifest")
        names.add(rel)
        _manifest_refs(root, rel, assets)
    # Player pages and bundles are part of the story consumer closure; songs are checked by companions when present.
    for prefix in ("story", "live2d"):
        directory = root / prefix
        if not directory.is_dir():
            raise PlayerBuildError(f"C# player output is missing {prefix} page")
        names.update(path.relative_to(root).as_posix() for path in directory.rglob("*") if path.is_file())
    for bundle in companions._PLAYER_BUNDLES:
        if not (root / bundle).is_file():
            raise PlayerBuildError(f"C# player output is missing {bundle}")
        names.add(bundle)
        map_path = root / (bundle + ".map")
        if map_path.is_file():
            names.add(map_path.relative_to(root).as_posix())
    for asset in assets:
        if not isinstance(asset, str) or not asset.startswith("assets/"):
            raise PlayerBuildError("Story closure contains an unsafe asset reference")
        names.add(asset)
    return names


def _stage_story_companions(backend, root, previous=None):
    names = _story_companion_source(root)
    with tempfile.TemporaryDirectory(prefix="player-story-companions-") as temp_name:
        staging = Path(temp_name)
        for name in sorted(names):
            source = root / name
            if source.is_symlink() or not source.is_file():
                raise PlayerBuildError(f"Story companion file is missing or unsafe: {name}")
            destination = staging / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        revision = companions.stage(backend, staging, previous)
    companions.restore(backend, revision)
    return revision


def build(source, store, apk_data):
    """Build charts/models/ADV stories from pinned C# catalogs and APK-derived inputs."""
    output = source.build_player()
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

    files, counts = player_site.verify(root)
    if counts.get("charts", 0) <= 0 or counts.get("models", 0) <= 0 or counts.get("apk_data", 0) <= 0:
        raise PlayerBuildError("C# player output lacks charts, models, or APK-derived data")
    if (output.get("charts") != counts["charts"] or output.get("models") != counts["models"]
            or output.get("apk_sha256") != json.loads((destination / "apk.json").read_bytes())["apk"]["sha256"]
            or output.get("jp_apk_sha256") != json.loads((destination / "jp" / "apk.json").read_bytes())["apk"]["sha256"]):
        raise PlayerBuildError("C# player counts or APK provenance mismatch")

    backend = LocalStore(store)
    pointer = backend.read(ROOT)
    prior_root = root_collections(backend, root_pointer(pointer)[0]) if pointer else {}
    player_revision = player_site.stage(backend, root, prior_root.get("player"))
    restored, saved_counts = player_site.restore(backend, player_revision)
    if restored != files or saved_counts != counts:
        raise PlayerBuildError("Staged player revision does not match its build")
    companions_revision = _stage_story_companions(backend, root, prior_root.get("companions"))
    return dict(revision=player_revision, companions_revision=companions_revision,
                charts=counts["charts"], models=counts["models"], apk_data=counts["apk_data"],
                stories=output.get("story_count", 0), story_models=output.get("story_models", 0))
