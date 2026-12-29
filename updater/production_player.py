"""Build and immutably stage the C# player, songs page and optional story closure."""
import gzip
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from . import chart_pack, companions, demand, player_site, player_delta
from .pipeline import SOURCES
from .publication import (ROOT, IntegrityError, checked_hash, digest, encode, read_version,
                          root_collections, root_pointer)
from .storage import Conflict, LocalStore


FINGERPRINT_FORMAT = "moenotes.player-fingerprint/1"
FINGERPRINT_INPUTS_FORMAT = "moenotes.player-inputs/1"
BASE_PLAYER_RECIPE_VERSION = "moenotes.base-player/2"
BASE_FINGERPRINT_INPUTS_FORMAT = "moenotes.base-player-inputs/1"
FINGERPRINT_STATE_KEY = "state/player-build-fingerprint.json"
MASTER_REGIONS = ("hk-tw-mo", "en", "kr", "jp")
# Story-only MasterAdv / Overlay / spot-episode tables do not affect non-story charts, models or APK data.
STORY_MASTER_TABLES = frozenset({
    "MasterAdv", "MasterAdvChat", "MasterCharacterFriendship", "MasterHomeSpot",
    "MasterStoryChapter", "MasterStoryEpisode", "MasterStoryFriendshipEpisode",
    "MasterStoryHomeSpotTapTalkEpisode", "MasterStoryLiveResultEpisode",
})


class PlayerBuildError(RuntimeError):
    pass


def _asset_refs(entry, output):
    if not isinstance(entry, dict):
        raise PlayerBuildError("Story manifest file entry is invalid")
    if "asset" in entry and "parts" not in entry:
        output.add(entry["asset"])
    elif "parts" in entry and "asset" not in entry and isinstance(entry["parts"], list):
        for part in entry["parts"]:
            if not isinstance(part, list) or len(part) not in (3, 4):
                raise PlayerBuildError("Story manifest split entry is invalid")
            output.add(part[1])
    else:
        raise PlayerBuildError("Story manifest file entry has no asset form")


def _manifest_refs(root, relative, assets, prefix=""):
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
            blob = root / (prefix + entry["asset"])
            try:
                disk = blob.read_bytes()
                raw = gzip.decompress(disk) if str(entry["asset"]).endswith(".gz") else disk
                descriptor = json.loads(raw)
            except (OSError, EOFError, ValueError) as error: raise PlayerBuildError(f"Invalid resource descriptor: {path}") from error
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
            _manifest_refs(root, prefix + rel, assets, prefix=prefix)
        for row in story_rows:
            rel = row.get("manifest") if isinstance(row, dict) else None
            if not isinstance(rel, str) or not rel.startswith("stories/"):
                raise PlayerBuildError("C# stories index has an unsafe manifest")
            names.add(prefix + rel)
            document = _manifest_refs(root, prefix + rel, assets, prefix=prefix)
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


_SONGS_SITE_ANCHOR = 'const site = new URL(q.get("site") || "../music-data/", location.href);'
_SONGS_SITE_PATCH = ('const site = q.get("site") ? new URL(q.get("site"), location.href) : '
                     '(/\\/(?:versions\\/[^/]+|current)\\/songs(?:\\/|$)/.test(location.pathname) ? new URL("../music/zh-cn/", location.href) '
                     ': new URL("../music-data/", location.href));')

_SONGS_APP_ANCHOR = """// ---------------------------------------------------------------- app
const main = async () => {"""

_SONGS_DECODER_BLOCK = r'''// moenotes:begin decodeMusicFactsView
/* Pure decoder for moenotes.music-facts/1 + moenotes.music-master/1 into the static page view model. */
function decodeMusicFactsView(facts, master, build, site) {
  const DIFFS = ["easy", "normal", "hard", "expert"];
  if (!facts || facts.format !== "moenotes.music-facts/1" || !Array.isArray(facts.songs) || !Array.isArray(facts.bonus)) {
    throw new Error("Invalid music-facts document");
  }
  if (!master || master.format !== "moenotes.music-master/1" || !Array.isArray(master.songs)) {
    throw new Error("Invalid music-master document");
  }
  const pk = facts.plainKind;
  if (!Number.isInteger(pk) || pk < 0) throw new Error("Invalid plainKind");
  const bonus = facts.bonus;
  const synthKinds = Array.from({ length: pk + 1 }, (_, i) => i === pk
    ? { id: pk, effectType: 2000, durationMs: 5000, skillTargetIds: [], skillConditionGroup: 0, skillReleaseConditionGroup: 0, effectLimitCount: 0, effectExecuteLimitCount: 0 }
    : { id: i });
  const plainWeights = (row) => Array.from({ length: pk + 1 }, (_, k) => (k === pk ? row : null));
  const bp = (build && build.provenance) || {};
  const fp = facts.provenance || {};
  const provenance = {
    ...(fp.developmentSample !== undefined ? { developmentSample: fp.developmentSample } : {}),
    ...(fp.localModel !== undefined ? { localModel: fp.localModel } : {}),
    ...(fp.exporter !== undefined ? { exporter: fp.exporter } : {}),
    region: bp.region ?? "",
    master: { version: bp.masterVersion ?? "" },
    deck: { ...(fp.deck || {}), ...(bp.deckCommit !== undefined ? { commit: bp.deckCommit } : {}) },
    ...(bp.client !== undefined ? { client: bp.client } : {}),
  };
  const expandDeck = (dm, exp, off, missions, skillEventsMs) => {
    const [positions, skip, justNotes, unplayable, eventPos, rangeCount, bonusIdx] = dm;
    const bonusRows = bonus[bonusIdx];
    const ranges = Array.from({ length: rangeCount }, (_, i) => {
      const percents = bonusRows[i] || [];
      return { index: i, mission: missions[i], rankBonusPercent: percents[0], rankBonusPercents: percents.slice() };
    });
    const events = skillEventsMs.map((ms, i) => [eventPos ? eventPos[i] : i, ms]);
    let expectation = null;
    if (exp !== null) {
      const [scoreEst, scorePerfectC, weightsPlainC, rangeRows, rwPlainC] = exp;
      const weights = Array.from({ length: pk + 1 }, (_, k) => (k === pk ? weightsPlainC.map((c) => [c, 0]) : null));
      const rangeWeights = rwPlainC === null ? null
        : Array.from({ length: pk + 1 }, (_, k) => (k === pk ? rwPlainC.map((row) => row.map((v) => [v, 0])) : null));
      const rangesOut = rangeRows.map((rr) => ({
        rangeScore: [rr[0], 0],
        rangeScorePerfect: [rr[1], 0],
        rankBonus: [rr[2], 0],
        rankBonusPerfect: [rr[3], 0],
        maxCombo: rr[4],
        justCount: rr[5],
        luckPoints: [rr[6][0], rr[6][1]],
      }));
      expectation = {
        score: [scoreEst[0], scoreEst[1]], scorePerfect: [scorePerfectC, 0],
        weights, rangeWeights, ranges: rangesOut,
      };
    }
    const offSeeds = off === null ? [] : [{ seed: 0, score: off[0], weights: plainWeights(off[1]) }];
    return { positions, skip, justNotes, unplayable, ranges, events, expectation, offSeeds, gekisouAptitude: null };
  };
  const masterSongs = new Map(master.songs.map((s) => [s.id, s]));
  const songs = facts.songs.map((row) => {
    const mm = masterSongs.get(row[0]);
    const textFields = mm ? {
      title: mm.title ?? null, ruby: mm.ruby ?? null, phonetic: mm.phonetic ?? null,
      lyricist: mm.lyricist ?? null, composer: mm.composer ?? null, arranger: mm.arranger ?? null,
      bandName: mm.bandName ?? null, scoreRanks: mm.scoreRanks ?? [],
    } : { title: null, scoreRanks: [] };
    const charts = row[7].map((c) => ({
      scoreId: c[0], difficulty: DIFFS[c[1]], level: c[2], displayLevel: c[3], fullComboCount: c[4],
      notes: { judged: c[4], byOperateType: { 1: c[5][0], 40: c[5][1], 20: c[5][2], 60: c[5][3], 120: c[5][4] } },
      bpm: { main: c[6][0], min: c[6][1], max: c[6][2], changes: c[7].map(([timeMs, bpm]) => ({ timeMs, bpm })) },
      firstNoteMs: c[8], lastJudgedNoteMs: c[9], lastNoteMs: c[10], musicLengthMs: c[11],
      skillEventsMs: c[12], fevers: c[13],
      deck: expandDeck(c[14], c[15], c[16], row[5], c[12]),
    }));
    return {
      id: row[0], ...textFields, bandIds: row[2],
      ...(row[3] !== null ? { musicType: row[3] } : {}),
      gekisouMissions: row[5],
      ...(row[6] !== null ? { jacket: row[6] } : {}),
      bgm: { length: { durationMs: row[1], lengthMs: row[1] } },
      charts,
    };
  });
  return {
    format: "nnnotes.music-data/2",
    languages: ["ja", "en", "zh-Hant", "zh-Hans", "ko"],
    provenance, bands: master.bands, characters: master.characters, gekisouCatalog: master.gekisouCatalog,
    deck: { model: { power: facts.power }, kinds: synthKinds, gekisouAptitude: null },
    songs,
    ...(build && build.replay ? { replay: { ...build.replay, manifestUrl: new URL(build.replay.manifestUrl, new URL("build.json", site)).href } } : {}),
  };
}
// moenotes:end decodeMusicFactsView

// ---------------------------------------------------------------- app
const main = async () => {'''

_SONGS_BOOT_ANCHOR = '  const songs = await load("music-data.json");'
_SONGS_BOOT_PATCH = r'''  const build = await load("build.json", true);
  let songs = null;
  if (build && build.facts && build.facts.file && build.master && build.master.file) {
    const compact = await Promise.all([load(build.facts.file), load(build.master.file)]).catch(() => [null, null]);
    if (compact[0] && compact[1]) {
      try { songs = decodeMusicFactsView(compact[0], compact[1], build, site); } catch (error) { songs = null; }
    }
  }
  if (!songs) songs = await load("music-data.json");'''


def _patch_songs_page(path):
    """Deterministically upgrade songs/songs.js to dual-read build.json compact pointers.

    Every anchor must occur exactly once; missing or repeated anchors fail closed with PlayerBuildError.
    """
    path = Path(path)
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise PlayerBuildError(f"Cannot read songs page script: {path}") from error
    anchors = (
        (_SONGS_SITE_ANCHOR, _SONGS_SITE_PATCH),
        (_SONGS_APP_ANCHOR, _SONGS_DECODER_BLOCK),
        (_SONGS_BOOT_ANCHOR, _SONGS_BOOT_PATCH),
    )
    for anchor, _replacement in anchors:
        if text.count(anchor) != 1:
            raise PlayerBuildError(f"Songs page anchor must occur exactly once (got {text.count(anchor)})")
    for anchor, replacement in anchors:
        text = text.replace(anchor, replacement, 1)
    try:
        path.write_bytes(text.encode("utf-8"))
    except OSError as error:
        raise PlayerBuildError(f"Cannot write patched songs page script: {path}") from error
    return text


def _rewrite_story_list_imports(story_dir, site_root):
    """Point story-list module imports at the deployed `ournotes-player.story.element.min.js` bundle.

    Import specifiers are computed relative to each module's own directory so `story/` and `jp/story/` both
    resolve to their regional bundle. Fails closed if an unexpected ../../src import remains.
    """
    bundle_url = Path(os.path.relpath(site_root / "ournotes-player.story.element.min.js", story_dir)).as_posix()
    if not bundle_url.startswith("."):
        bundle_url = "./" + bundle_url
    import_map = {
        '"../../src/story/define.js"': f'"{bundle_url}"',
        '"../../src/story/pool-index.js"': f'"{bundle_url}"',
    }
    for js_path in sorted(Path(story_dir).glob("*.js")):
        text = js_path.read_text(encoding="utf-8")
        for old, new in import_map.items():
            text = text.replace(old, new)
        for line in text.splitlines():
            if line.lstrip().startswith("import ") and '"../../src/' in line:
                raise PlayerBuildError(f"Unresolved source import in player story page {js_path}: {line}")
        js_path.write_text(text, encoding="utf-8")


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
    _patch_songs_page(root / "songs" / "songs.js")
    regions = (root,) if skip_stories else (root, root / "jp")
    if not skip_stories:
        # Story consumers use independent regional site roots. examples/story-list imports from ../../src/... in
        # the repository; a published site ships the self-contained story bundle instead (0.3.1 exports
        # fetchStoryIndex and STORY_POOL_INDEX_FORMAT from that bundle), so rewrite relative source imports to
        # point at the bundle beside the story directory.
        for region in regions:
            target_dir = region / "story"
            copy_tree(source / "examples/story-list", target_dir)
            _rewrite_story_list_imports(target_dir, root)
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
        else:
            staged_root = staging
        _, new_metadata = companions.verify(staged_root)
        use_incremental = False
        if previous is not None:
            _, prior_metadata = companions.restore(backend, previous, verify_blobs=False)
            prior_families = _family_set(prior_metadata)
            if (demand.enabled(backend) and "recognition" in prior_families
                    and "recognition" not in _family_set(new_metadata)
                    and prior_families - {"story_site", "recognition"} <= _family_set(new_metadata)):
                use_incremental = True
            elif skip_stories:
                if "story_site" in prior_families:
                    prior_non_story = prior_families - {"story_site"}
                    local_families = _family_set(new_metadata)
                    if (not prior_non_story <= local_families
                            or not set(prior_metadata.get("game_ui", ())) <= set(new_metadata.get("game_ui", ()))):
                        return previous
                    use_incremental = True
                elif not _covers_families(prior_metadata, new_metadata):
                    return previous
            elif "story_site" in _family_set(new_metadata):
                # Incremental or complete story builds preserve any previous story/content-addressed closure
                # that the local build did not replace while still verifying every new local file.
                use_incremental = True
        revision = (companions.stage_incremental(backend, staged_root, previous) if use_incremental
                    else companions.stage(backend, staged_root, previous))
    companions.restore(backend, revision, verify_blobs=False)
    return revision


def _build_incremental_stories(source, backend, apk_data, player_source, player_commit, previous,
                               extra_companions, story_ids, story_batch_limit):
    """Build only missing/selected ADV episodes and merge them into the previous companion closure."""
    skip_ids = []
    if story_ids is None and previous is not None:
        _, prior_metadata = companions.restore(backend, previous, verify_blobs=False)
        if "story_site" in _family_set(prior_metadata):
            skip_ids = sorted(companions.published_story_ids(backend, previous))
    result = source.build_stories(story_ids=story_ids, story_skip_ids=skip_ids,
                                  story_batch_limit=story_batch_limit)
    report = {
        "stories": result.get("story_count", 0),
        "story_models": result.get("story_models", 0),
        "story_ids": result.get("story_ids", []),
        "story_deferred": result.get("story_deferred", []),
    }
    if result.get("story_count", 0) == 0:
        with tempfile.TemporaryDirectory(prefix="player-stories-empty-") as temp_name:
            root = Path(temp_name) / "root"
            root.mkdir()
            _copy_player_pages(root, player_source, player_commit, skip_stories=True)
            revision = _stage_story_companions(backend, root, previous, skip_stories=True,
                                               extra_sources=extra_companions)
        return revision, report
    story_root = Path(result["path"])
    if story_root.is_symlink() or not story_root.is_dir():
        raise PlayerBuildError("C# story output is not a local directory")
    _copy_player_pages(story_root, player_source, player_commit, skip_stories=False)
    for prefix in ("", "jp/"):
        directory = story_root / prefix
        if (directory / "stories.json").is_file():
            (directory / "charts.json").write_text(
                json.dumps({"format": 2, "charts": []}, separators=(",", ":")), encoding="utf-8")
            continue
        # Do not leave orphan page files under a regional root without a story index.
        for name in ("story", "live2d"):
            target = directory / name
            if target.is_dir():
                shutil.rmtree(target)
        for name in companions._PLAYER_BUNDLES:
            for candidate in (directory / name, directory / (name + ".map")):
                if candidate.is_file():
                    candidate.unlink()
    revision = _stage_story_companions(backend, story_root, previous, skip_stories=False,
                                       extra_sources=extra_companions)
    return revision, report


def _real_directory(path, label):
    root = Path(path)
    if root.is_symlink() or not root.is_dir():
        raise PlayerBuildError(f"{label} is missing or unsafe")
    return root.absolute()


def _file_sha256(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _walk_regular_files(root, *, suffix=None, skip_git=False):
    relatives = []
    for current, names, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        if skip_git:
            names[:] = [name for name in names if name != ".git"]
        names.sort()
        for name in names:
            path = base / name
            if path.is_symlink() or not path.is_dir():
                raise PlayerBuildError("Player input contains a symlink or unsafe directory")
        for name in sorted(filenames):
            path = base / name
            if path.is_symlink() or not path.is_file():
                raise PlayerBuildError("Player input contains a symlink or unsafe file")
            if suffix is not None and not name.endswith(suffix):
                continue
            relatives.append(path.relative_to(root).as_posix())
    relatives.sort()
    return relatives


def _hashed_tree(root, relatives):
    return [[relative, _file_sha256(root / relative)] for relative in relatives]


def _master_inputs(master_root):
    root = _real_directory(master_root, "Player master directory")
    relatives = _walk_regular_files(root, suffix=".json", skip_git=True)
    return _hashed_tree(root, relatives)


def _base_master_inputs(master_root):
    """Non-story master table hashes, excluding story-only tables and aggregate manifest/version index files."""
    root = _real_directory(master_root, "Player master directory")
    kept = []
    for relative in _walk_regular_files(root, suffix=".json", skip_git=True):
        name = relative.rsplit("/", 1)[-1]
        if name in ("MasterManifest.json", "current_version.json") or name[:-5] in STORY_MASTER_TABLES:
            continue
        kept.append(relative)
    return _hashed_tree(root, kept)


def _apk_inputs(apk_data):
    root = _real_directory(apk_data, "Verified APK-derived input directory")
    relatives = _walk_regular_files(root, suffix=None, skip_git=False)
    return _hashed_tree(root, relatives)


def _normalize_catalog_snapshots(catalog_snapshots):
    if isinstance(catalog_snapshots, dict):
        catalog_snapshots = catalog_snapshots_sorted(catalog_snapshots)
    if not isinstance(catalog_snapshots, (list, tuple)):
        raise PlayerBuildError("Invalid player catalog snapshots")
    rows = []
    for row in catalog_snapshots:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise PlayerBuildError("Invalid player catalog snapshot identity")
        region, locale, resource_version, snapshot = row
        if any(not isinstance(value, str) or not value for value in row):
            raise PlayerBuildError("Invalid player catalog snapshot identity")
        rows.append([region, locale, resource_version, snapshot])
    if len(rows) != len(SOURCES) or len({tuple(row) for row in rows}) != len(rows):
        raise PlayerBuildError("Player fingerprint requires five distinct catalog snapshots")
    rows.sort()
    return rows


def catalog_snapshots_sorted(languages):
    rows = []
    for language in SOURCES:
        origin = languages.get(language) if isinstance(languages, dict) else None
        if isinstance(origin, dict) and "source" in origin:
            origin = origin.get("source")
        if not isinstance(origin, dict):
            raise PlayerBuildError(f"Missing player catalog snapshot for {language}")
        region, locale = SOURCES[language]
        if (origin.get("region"), origin.get("locale")) != (region, locale):
            raise PlayerBuildError(f"Mismatched player catalog snapshot scope for {language}")
        resource_version, snapshot = origin.get("resource_version"), origin.get("snapshot")
        if not isinstance(resource_version, str) or not resource_version or not isinstance(snapshot, str) or not snapshot:
            raise PlayerBuildError(f"Incomplete player catalog snapshot identity for {language}")
        rows.append((region, locale, resource_version, snapshot))
    return rows


def catalog_snapshots_from_languages(languages):
    return catalog_snapshots_sorted(languages)


def catalog_snapshots_from_store(store):
    pointer = store.read("published/scores/current.json")
    if not pointer:
        raise PlayerBuildError("Missing published score snapshot pointer")
    try:
        revision = checked_hash(json.loads(pointer[0]).get("revision"))
    except (ValueError, TypeError, AttributeError, IntegrityError) as error:
        raise PlayerBuildError("Invalid published score pointer") from error
    try:
        document = read_version(store, revision, "scores", "moenotes.scores/1")
    except (IntegrityError, ValueError) as error:
        raise PlayerBuildError("Invalid published score snapshot") from error
    return catalog_snapshots_sorted(document.get("languages"))


def player_inputs_fingerprint(catalog_snapshots, master_root, apk_data, *, skip_stories=False, assembly_sha256=None, components=None):
    if not isinstance(skip_stories, bool):
        raise PlayerBuildError("Player fingerprint skip_stories must be boolean")
    if isinstance(assembly_sha256, Path):
        assembly_sha256 = _file_sha256(assembly_sha256)
    try:
        assembly = checked_hash(assembly_sha256)
    except IntegrityError as error:
        raise PlayerBuildError("Player fingerprint requires a valid assembly SHA-256") from error
    document = {
        "format": FINGERPRINT_INPUTS_FORMAT,
        "catalog": _normalize_catalog_snapshots(catalog_snapshots),
        "master": _master_inputs(master_root),
        "apk": _apk_inputs(apk_data),
        "skip_stories": skip_stories,
        "assembly_sha256": assembly,
        "chart_pack_recipe": chart_pack.CHART_PACK_RECIPE_VERSION,
    }
    if components is not None:
        components.update({key: digest(encode(value)) for key, value in document.items()})
    return digest(encode(document))


def base_player_inputs_fingerprint(catalog_snapshots, master_root, apk_data, *, player_commit):
    """Fingerprint of inputs that can change non-story charts/models/apk_data (independent of Story code and tables)."""
    if not isinstance(player_commit, str) or not player_commit.strip():
        raise PlayerBuildError("Base player fingerprint requires a player commit")
    document = {
        "format": BASE_FINGERPRINT_INPUTS_FORMAT,
        "recipe": BASE_PLAYER_RECIPE_VERSION,
        "catalog": _normalize_catalog_snapshots(catalog_snapshots),
        "master": _base_master_inputs(master_root),
        "apk": _apk_inputs(apk_data),
        "player_commit": player_commit.strip(),
        "chart_pack_recipe": chart_pack.CHART_PACK_RECIPE_VERSION,
    }
    return digest(encode(document))


def _player_receipt_key(revision, inputs):
    identity = digest(encode(["moenotes.player-receipt/1", revision, inputs]))
    return f"state/playerreceipt/{identity}.json"


def _read_fingerprint_state(store, *, revision=None, inputs=None):
    key = _player_receipt_key(revision, inputs) if revision else FINGERPRINT_STATE_KEY
    item = store.read(key)
    if not item:
        return None
    try:
        document = json.loads(item[0])
        if revision:
            payload = document["state"]
            if (document["digest"] != digest(encode(payload)) or not isinstance(payload, dict)
                    or payload.get("player_revision") != revision or payload.get("inputs_sha256") != inputs):
                return None
            document = payload
        if not isinstance(document, dict) or document.get("format") != FINGERPRINT_FORMAT:
            return None
        checked_hash(document.get("inputs_sha256"))
        if "base_inputs_sha256" in document:
            checked_hash(document.get("base_inputs_sha256"))
        checked_hash(document.get("player_revision"))
        player_site.validate_counts(document.get("counts"))
        if not isinstance(document.get("skip_stories"), bool):
            return None
    except (ValueError, UnicodeDecodeError, TypeError, KeyError, IntegrityError):
        return None
    return document


def _write_fingerprint_state(store, document):
    data = encode(document)
    # Keep each successful version/input pair independently recoverable if a later
    # build updates the mutable pointer but fails before switching the root.
    receipt = _player_receipt_key(document["player_revision"], document["inputs_sha256"])
    encoded = encode({"state": document, "digest": digest(data)})
    prior = store.read(receipt)
    if not prior or prior[0] != encoded:
        store.write(receipt, encoded, prior[1] if prior else None)
    for _ in range(2):
        existing = store.read(FINGERPRINT_STATE_KEY)
        try:
            store.write(FINGERPRINT_STATE_KEY, data, existing[1] if existing else None)
            return
        except Conflict:
            continue
    raise PlayerBuildError("Player fingerprint state changed concurrently")


def _reusable_player(backend, prior_root, *, inputs_sha256, force_rebuild, skip_stories,
                     base_inputs_sha256=None, story_mode=False, components=None):
    def miss(reason):
        print(f"[player] reuse=miss reason={reason}", file=sys.stderr, flush=True)
        return None

    prior_player = prior_root.get("player")
    if force_rebuild:
        return miss("forced")
    if not prior_player:
        return miss("no-prior-player")
    if not skip_stories and not story_mode:
        return miss("mode")
    if inputs_sha256 is None and base_inputs_sha256 is None:
        return miss("inputs-unavailable")
    state = _read_fingerprint_state(backend)
    if inputs_sha256 and (state is None or state["player_revision"] != prior_player
                          or state["inputs_sha256"] != inputs_sha256):
        recovered = _read_fingerprint_state(backend, revision=prior_player, inputs=inputs_sha256)
        print(f"[player] bound_receipt={'matched' if recovered else 'absent-or-invalid'}", file=sys.stderr, flush=True)
        if recovered:
            state = recovered
    if state is None:
        return miss("invalid-fingerprint" if backend.read(FINGERPRINT_STATE_KEY) else "missing-fingerprint")
    previous = state.get("component_sha256")
    changed = "unknown"
    if components and isinstance(previous, dict) and previous.keys() == components.keys():
        changed = ",".join(sorted(key for key, value in components.items() if previous[key] != value)) or "none"
    print(f"[player] full_input_changes={changed}", file=sys.stderr, flush=True)
    if state["player_revision"] != prior_player:
        return miss("prior-revision-mismatch")
    if story_mode and base_inputs_sha256 is not None:
        if "base_inputs_sha256" in state:
            if state["base_inputs_sha256"] != base_inputs_sha256:
                return miss("base-inputs-changed")
        elif state["inputs_sha256"] != inputs_sha256:
            # Legacy fingerprint state without base_inputs_sha256: accept one exact full-fingerprint match.
            return miss("legacy-inputs-changed")
    elif (inputs_sha256 is None or state["inputs_sha256"] != inputs_sha256
            or state["skip_stories"] is not True):
        return miss("full-inputs-or-mode-changed")
    try:
        _, counts = player_site.restore(backend, prior_player, verify_blobs=False)
    except (IntegrityError, ValueError, KeyError, TypeError, OSError):
        return miss("prior-index-invalid")
    if counts != state.get("counts"):
        return miss("prior-counts-mismatch")
    if any(counts.get(kind, 0) <= 0 for kind in ("charts", "models", "apk_data")):
        return miss("prior-counts-empty")
    print("[player] reuse=hit index=verified counts=verified", file=sys.stderr, flush=True)
    return prior_player, counts


def build(source, store, apk_data, player_source, player_commit, *, skip_stories=False,
          extra_companions=(), force_rebuild=False, assembly_sha256=None, master_root=None,
          catalog_snapshots=None, story_ids=None, story_batch_limit=None):
    """Build charts/models and optional ADV stories from pinned C# and player inputs."""
    story_mode = story_ids is not None or story_batch_limit is not None
    if story_ids is not None:
        try:
            story_ids = sorted({int(value) for value in story_ids})
        except (TypeError, ValueError):
            raise PlayerBuildError("Invalid story id selection") from None
        if not story_ids or any(value <= 0 for value in story_ids):
            raise PlayerBuildError("Invalid story id selection")
    if story_batch_limit is not None:
        if type(story_batch_limit) is not int or story_batch_limit < 0:
            raise PlayerBuildError("Invalid story batch limit")
    player_skip_stories = True if story_mode else skip_stories
    backend = store if isinstance(store, LocalStore) else LocalStore(Path(store))
    pointer = backend.read(ROOT)
    prior_root = root_collections(backend, root_pointer(pointer)[0]) if pointer else {}
    if not force_rebuild and os.environ.get("MOENOTES_FORCE_PLAYER_REBUILD", "").strip().lower() in ("1", "true", "yes"):
        force_rebuild = True
    if master_root is None:
        master_root = os.environ.get("MOENOTES_PLAYER_MASTER_ROOT")
    if assembly_sha256 is None:
        candidate = Path("CSharp/bin/Release/net10.0/MoenotesAssets.dll")
        if candidate.is_file() and not candidate.is_symlink():
            assembly_sha256 = _file_sha256(candidate)
    components = {}
    inputs_sha256 = None
    base_inputs_sha256 = None
    if master_root:
        try:
            snapshots = catalog_snapshots if catalog_snapshots is not None else catalog_snapshots_from_store(backend)
            inputs_sha256 = player_inputs_fingerprint(
                snapshots, master_root, apk_data, skip_stories=player_skip_stories, assembly_sha256=assembly_sha256, components=components)
            base_inputs_sha256 = base_player_inputs_fingerprint(
                snapshots, master_root, apk_data, player_commit=player_commit)
        except (PlayerBuildError, IntegrityError, OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            inputs_sha256 = None
            base_inputs_sha256 = None
    reused = _reusable_player(backend, prior_root, inputs_sha256=inputs_sha256,
                              force_rebuild=force_rebuild, skip_stories=player_skip_stories,
                              base_inputs_sha256=base_inputs_sha256 if story_mode else None, story_mode=story_mode, components=components)
    if reused is not None:
        prior_player, counts = reused
        print(f"[player] inputs unchanged; reusing verified player revision {prior_player}", file=sys.stderr, flush=True)
        story_report = {"stories": 0, "story_models": 0, "story_ids": [], "story_deferred": []}
        if story_mode:
            companions_revision, story_report = _build_incremental_stories(
                source, backend, apk_data, player_source, player_commit, prior_root.get("companions"),
                extra_companions, story_ids, story_batch_limit)
        else:
            with tempfile.TemporaryDirectory(prefix="player-reuse-") as temp_name:
                root = Path(temp_name) / "root"
                root.mkdir()
                _copy_player_pages(root, player_source, player_commit, skip_stories=True)
                companions_revision = _stage_story_companions(
                    backend, root, prior_root.get("companions"), skip_stories=True, extra_sources=extra_companions)
        return dict(revision=prior_player, companions_revision=companions_revision,
                    charts=counts["charts"], models=counts["models"], apk_data=counts["apk_data"],
                    player_reused=True, **story_report)

    prior = None
    if player_skip_stories and not force_rebuild and inputs_sha256:
        prior = player_delta.load(backend, prior_root.get("player"), components)
    options = {"prior_items": {path: item["input"] for path, item in prior[0]["items"].items()}} if prior else {}
    output = source.build_player(skip_stories=player_skip_stories, **options)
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
    if player_skip_stories and (output.get("story_count") != 0 or output.get("story_models") != 0
                         or any((region / name).exists() for region in (root, root / "jp")
                                for name in ("stories.json", "stories", "story"))):
        raise PlayerBuildError("C# produced story output in a non-story build")
    _copy_player_pages(root, player_source, player_commit, skip_stories=player_skip_stories)
    chart_pack.build_chart_packs(root)

    files, counts = player_site.verify(root)
    if (counts.get("apk_data", 0) <= 0
            or output.get("apk_sha256") != json.loads((destination / "apk.json").read_bytes())["apk"]["sha256"]
            or output.get("jp_apk_sha256") != json.loads((destination / "jp" / "apk.json").read_bytes())["apk"]["sha256"]):
        raise PlayerBuildError("C# player APK provenance mismatch")
    if inputs_sha256 and player_skip_stories and "item_inputs" in output:
        player_revision, files, counts = player_delta.stage(backend, root, output, prior, components, files, counts)
        restored, saved_counts = player_site.restore(backend, player_revision, verify_blobs=not output["reused_items"])
    else:
        if (counts.get("charts", 0) <= 0 or counts.get("models", 0) <= 0 or output.get("reused_items")
                or output.get("charts") != counts["charts"] or output.get("models") != counts["models"]):
            raise PlayerBuildError("C# player counts or APK provenance mismatch")
        player_revision = player_site.stage(backend, root, prior_root.get("player"))
        restored, saved_counts = player_site.restore(backend, player_revision)
    if restored != files or saved_counts != counts:
        raise PlayerBuildError("Staged player revision does not match its build")
    if inputs_sha256 is not None:
        state_document = dict(
            format=FINGERPRINT_FORMAT, inputs_sha256=inputs_sha256, player_revision=player_revision, component_sha256=components,
            counts=counts, skip_stories=player_skip_stories)
        if base_inputs_sha256 is not None:
            state_document["base_inputs_sha256"] = base_inputs_sha256
        _write_fingerprint_state(backend, state_document)
    if story_mode:
        companions_revision, story_report = _build_incremental_stories(
            source, backend, apk_data, player_source, player_commit, prior_root.get("companions"),
            extra_companions, story_ids, story_batch_limit)
    else:
        companions_revision = _stage_story_companions(backend, root, prior_root.get("companions"), skip_stories=skip_stories,
                                                      extra_sources=extra_companions)
        story_report = {"stories": output.get("story_count", 0), "story_models": output.get("story_models", 0),
                        "story_ids": output.get("story_ids", []), "story_deferred": output.get("story_deferred", [])}
    return dict(revision=player_revision, companions_revision=companions_revision,
                charts=counts["charts"], models=counts["models"], apk_data=counts["apk_data"],
                player_reused=False, **story_report)
