"""Static `MNPK/1` pre-packing (`chart-shared` / `chart-band` / `chart-diff` / `model-shared` / `model`) for `chart-site/`.

Loose `assets/`, `charts/*.json`, `models/*.json`, `charts.json` and `models.json` are NEVER
modified or removed. Packs are additive immutable CAS bundles under `packs/<sha256>.pack`
indexed by an atomic `packs.json` sidecar (`moenotes.chart-pack-index/1`).

CLI:
  python -B -m updater.chart_pack build --root <player_root>
  python -B -m updater.chart_pack verify --root <player_root>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater import mnpk  # noqa: E402
from updater.mnpk import PackError, PackSource  # noqa: E402
from updater.story_pool import (  # noqa: E402
    ASSET_PATH_RE,
    StoryPoolError,
    atomic_write_bytes,
)

CHART_PACK_INDEX_FORMAT = "moenotes.chart-pack-index/1"
CHART_PACK_INDEX_VERSION = 1
CHART_PACK_KINDS = ("chart-shared", "chart-band", "chart-diff", "model-shared", "model")
CHART_PACK_RECIPE_VERSION = 1
MAX_PACK_BYTES = 24 * 1024 * 1024
MAX_VERIFY_PACK_BYTES = 64 * 1024 * 1024

_CHART_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MODEL_KEY_RE = re.compile(r"^[a-z0-9_]+$")
_BGM_SUFFIXES = (".m4a", ".m4a.gz")
_TEXTURE_MODEL_SUFFIXES = (
    ".png", ".webp", ".jpg", ".jpeg", ".moc3",
    ".png.gz", ".webp.gz", ".jpg.gz", ".jpeg.gz", ".moc3.gz",
)


def _iter_entry_blobs(entry: Any):
    """Expand `{asset}` or `{parts}` descriptors without requiring exact byte `size` fields."""
    if not isinstance(entry, Mapping):
        return
    if isinstance(entry.get("asset"), str) and "parts" not in entry:
        yield entry["asset"]
        return
    parts = entry.get("parts")
    if isinstance(parts, list) and "asset" not in entry:
        for part in parts:
            if isinstance(part, list) and len(part) in (3, 4) and isinstance(part[1], str):
                yield part[1]


def _manifest_asset_set(root: Path, doc: Mapping[str, Any], logicals: dict[str, set[str]] | None = None) -> set[str]:
    files = doc.get("files")
    found: set[str] = set()
    if not isinstance(files, Mapping):
        return found
    for logical_key, entry in files.items():
        logical = logical_key if isinstance(logical_key, str) else ""
        for asset in _iter_entry_blobs(entry) or ():
            if not ASSET_PATH_RE.fullmatch(asset) or mnpk.is_video_asset(asset):
                continue
            path = root / asset
            if path.is_symlink() or not path.is_file():
                raise PackError(f"referenced chart-site asset is missing or unsafe: {asset}")
            size = path.stat().st_size
            if size <= 0:
                continue  # zero-byte assets stay loose (pack span runtime requires length > 0)
            found.add(asset)
            if logicals is not None:
                logicals.setdefault(asset, set()).add(logical)
    return found


def _read_manifest(root: Path, relative: str) -> dict[str, Any]:
    if not relative.startswith(("charts/", "models/")) or not relative.endswith(".json") or ".." in relative.split("/"):
        raise PackError(f"unsafe chart-site manifest path: {relative!r}")
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise PackError(f"chart-site manifest missing: {relative}")
    try:
        doc = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise PackError(f"invalid chart-site manifest {relative}: {error}") from error
    if not isinstance(doc, dict):
        raise PackError(f"chart-site manifest must be an object: {relative}")
    return doc


def _bin_sources(
    sources: Mapping[str, PackSource],
    kind: str,
) -> tuple[list[dict[str, PackSource]], list[str]]:
    """Deterministically bin `(-wire_size, asset_key)` into packs with exact MNPK size <= MAX_PACK_BYTES."""
    ordered = sorted(sources.keys(), key=lambda k: (-mnpk._source_size(sources[k]), k))
    bins: list[dict[str, PackSource]] = []
    loose: list[str] = []
    for key in ordered:
        src = sources[key]
        if mnpk._build_pack_plan({key: src}, kind)[3] > MAX_PACK_BYTES:
            loose.append(key)  # single entry too large for the 24 MiB cap: keep loose
            continue
        placed = False
        for current in bins:
            candidate = dict(current)
            candidate[key] = src
            if mnpk._build_pack_plan(candidate, kind)[3] <= MAX_PACK_BYTES:
                current[key] = src
                placed = True
                break
        if not placed:
            bins.append({key: src})
    return bins, loose


def _is_song_bgm(asset: str, logicals: set[str]) -> bool:
    if not asset.lower().endswith(_BGM_SUFFIXES):
        return False
    return any(l.startswith("audio/") or l.endswith(_BGM_SUFFIXES) for l in logicals)


def _is_song_jacket(logicals: set[str]) -> bool:
    return any(l.startswith("livescene/textures/") for l in logicals)


def _item_from_result(result: mnpk.PackResult, *, band: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": result.kind,
        "path": result.path,
        "size": result.size,
        "sha256": result.sha256,
        "provides": sorted(result.entries.keys()),
    }
    if band is not None:
        item["band"] = band
    return item


def build_chart_packs(player_root: str | Path) -> dict[str, Any]:
    """Build chart/model MNPK/1 packs and atomic `packs.json` under `player_root` without touching loose files."""
    root = Path(player_root)
    charts_index_path = root / "charts.json"
    models_index_path = root / "models.json"
    empty_index: dict[str, Any] = {
        "format": CHART_PACK_INDEX_FORMAT,
        "version": CHART_PACK_INDEX_VERSION,
        "items": [],
        "charts": {},
        "modelShared": [],
        "models": {},
    }

    if not charts_index_path.is_file() and not models_index_path.is_file():
        _remove_orphan_packs(root / "packs", set())
        return empty_index

    packs_dir = root / "packs"
    written_items: list[tuple[dict[str, Any], dict[str, Path]]] = []

    def emit(sources: Mapping[str, Path], kind: str, band: int | None = None) -> list[dict[str, Any]]:
        if not sources:
            return []
        result = mnpk.write_pack_file(sources, kind, packs_dir)
        item = _item_from_result(result, band=band)
        written_items.append((item, dict(sources)))
        return [item]

    # --- Charts ---
    chart_rows: list[Any] = []
    if charts_index_path.is_file():
        if charts_index_path.is_symlink():
            raise PackError("charts.json must not be a symlink")
        try:
            index_doc = json.loads(charts_index_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise PackError(f"invalid charts.json: {error}") from error
        if isinstance(index_doc, dict) and isinstance(index_doc.get("charts"), list):
            chart_rows = index_doc["charts"]

    asset_music_ids: dict[str, set[Any]] = {}
    asset_bands: dict[str, set[int]] = {}
    asset_logicals: dict[str, set[str]] = {}
    chart_asset_sets: dict[str, set[str]] = {}
    chart_meta: dict[str, tuple[Any, int]] = {}

    for row in chart_rows:
        if not isinstance(row, Mapping):
            continue
        music_id = row.get("musicId")
        chart_id = row.get("id")
        if not isinstance(chart_id, str) or not chart_id:
            chart_id = f"{music_id}_{row.get('difficulty')}"
        manifest_rel = row.get("manifest") if isinstance(row.get("manifest"), str) else f"charts/{chart_id}.json"
        doc = _read_manifest(root, manifest_rel)
        if music_id is None:
            music_id = doc.get("musicId", chart_id)
        band = row.get("stageBand")
        if type(band) is not int:
            band = doc.get("stageBand")
        if type(band) is not int:
            nested = doc.get("chart")
            band = nested.get("stageBand") if isinstance(nested, Mapping) else None
        if type(band) is not int:
            band = 0

        assets = _manifest_asset_set(root, doc)
        files = doc.get("files")
        local_logicals: dict[str, set[str]] = {}
        if isinstance(files, Mapping):
            for logical_key, entry in files.items():
                if not isinstance(logical_key, str):
                    continue
                for asset in _iter_entry_blobs(entry) or ():
                    if asset in assets:
                        local_logicals.setdefault(asset, set()).add(logical_key)
        for asset, keys in local_logicals.items():
            asset_logicals.setdefault(asset, set()).update(keys)

        for asset in assets:
            asset_music_ids.setdefault(asset, set()).add(music_id)
            asset_bands.setdefault(asset, set()).add(band)
        chart_asset_sets[chart_id] = assets
        chart_meta[chart_id] = (music_id, band)

    all_bands = {band for _mid, band in chart_meta.values()}
    global_assets: set[str] = set()
    for asset, mids in asset_music_ids.items():
        bands = asset_bands[asset]
        logicals = asset_logicals.get(asset, set())
        if len(mids) > 1 and len(bands) > 1:
            global_assets.add(asset)
        elif len(all_bands) == 1 and len(mids) > 1 and not _is_song_bgm(asset, logicals) and not _is_song_jacket(logicals):
            global_assets.add(asset)

    band_groups: dict[int, set[str]] = {}
    all_band_assets: set[str] = set()
    for asset, mids in asset_music_ids.items():
        bands = asset_bands[asset]
        if asset not in global_assets and len(mids) >= 2 and len(bands) == 1:
            band = next(iter(bands))
            band_groups.setdefault(band, set()).add(asset)
            all_band_assets.add(asset)

    top_items: list[dict[str, Any]] = []
    global_sources = {a: root / a for a in sorted(global_assets)}
    global_bins, _global_loose = _bin_sources(global_sources, "chart-shared")
    for chunk in global_bins:
        top_items.extend(emit(chunk, "chart-shared"))

    for band in sorted(band_groups):
        band_sources = {a: root / a for a in sorted(band_groups[band])}
        band_bins, _band_loose = _bin_sources(band_sources, "chart-band")
        for chunk in band_bins:
            top_items.extend(emit(chunk, "chart-band", band=band))

    charts_index: dict[str, list[dict[str, Any]]] = {}
    for chart_id in sorted(chart_asset_sets):
        diff_sources = {
            asset: root / asset
            for asset in sorted(chart_asset_sets[chart_id])
            if asset not in global_assets
            and asset not in all_band_assets
            and not _is_song_bgm(asset, asset_logicals.get(asset, set()))
            and not _is_song_jacket(asset_logicals.get(asset, set()))
        }
        diff_items: list[dict[str, Any]] = []
        diff_bins, _diff_loose = _bin_sources(diff_sources, "chart-diff")
        for chunk in diff_bins:
            diff_items.extend(emit(chunk, "chart-diff"))
        charts_index[chart_id] = diff_items

    # --- Live2D models ---
    model_rows: list[Any] = []
    if models_index_path.is_file():
        if models_index_path.is_symlink():
            raise PackError("models.json must not be a symlink")
        try:
            model_doc = json.loads(models_index_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise PackError(f"invalid models.json: {error}") from error
        if isinstance(model_doc, dict) and isinstance(model_doc.get("models"), list):
            model_rows = model_doc["models"]

    model_asset_map: dict[str, set[str]] = {}
    model_ref_counts: dict[str, int] = {}
    for row in model_rows:
        if not isinstance(row, Mapping):
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        manifest_rel = row.get("manifest") if isinstance(row.get("manifest"), str) else f"models/{model_id}.json"
        doc = _read_manifest(root, manifest_rel)
        assets = _manifest_asset_set(root, doc)
        model_asset_map[model_id] = assets
        for asset in assets:
            model_ref_counts[asset] = model_ref_counts.get(asset, 0) + 1

    model_shared_assets = {
        asset for asset, count in model_ref_counts.items()
        if count > 1 and not asset.lower().endswith(_TEXTURE_MODEL_SUFFIXES)
    }
    model_shared_items: list[dict[str, Any]] = []
    ms_bins, _ms_loose = _bin_sources({a: root / a for a in sorted(model_shared_assets)}, "model-shared")
    for chunk in ms_bins:
        model_shared_items.extend(emit(chunk, "model-shared"))

    models_index: dict[str, list[dict[str, Any]]] = {}
    for model_id in sorted(model_asset_map):
        model_sources = {a: root / a for a in sorted(model_asset_map[model_id] - model_shared_assets)}
        model_items: list[dict[str, Any]] = []
        if model_sources:
            priority = sorted(model_sources, key=lambda k: (-mnpk._source_size(model_sources[k]), k))
            chunks, _oversized = mnpk.split_pack_entries(
                model_sources, soft_limit=MAX_PACK_BYTES, hard_limit=MAX_PACK_BYTES, priority_keys=priority
            )
            for chunk in chunks:
                if chunk:
                    model_items.extend(emit(chunk, "model"))
        models_index[model_id] = model_items

    keep_filenames = {item["path"].split("/", 1)[1] for item, _sources in written_items}
    _remove_orphan_packs(packs_dir, keep_filenames)

    document = {
        "format": CHART_PACK_INDEX_FORMAT,
        "version": CHART_PACK_INDEX_VERSION,
        "items": top_items,
        "charts": charts_index,
        "modelShared": model_shared_items,
        "models": models_index,
    }
    payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    target_index = root / "packs.json"
    atomic_write_bytes(target_index, payload)
    os.chmod(target_index, 0o644)
    return document


def _remove_orphan_packs(packs_dir: Path, keep_filenames: set[str]) -> None:
    if packs_dir.is_symlink():
        raise PackError(f"packs directory must not be a symlink: {packs_dir}")
    if not packs_dir.is_dir():
        return
    for entry in sorted(packs_dir.iterdir()):
        if entry.is_symlink() and entry.name in keep_filenames:
            raise PackError(f"pack file must not be a symlink: {entry}")
        if entry.name.endswith(".pack") and entry.name not in keep_filenames:
            if entry.is_dir() and not entry.is_symlink():
                raise PackError(f"unexpected directory named like a pack: {entry}")
            entry.unlink()


def _validate_item(raw: Any, allowed_kinds: tuple[str, ...], label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PackError(f"pack item must be an object: {label}")
    kind = raw.get("kind")
    if kind not in allowed_kinds:
        raise PackError(f"unexpected pack item kind {kind!r} in {label}")
    path = raw.get("path")
    if not isinstance(path, str):
        raise PackError(f"invalid pack path in {label}")
    match = mnpk.PACK_PATH_RE.fullmatch(path)
    if match is None:
        raise PackError(f"invalid pack path in {label}: {path!r}")
    sha256 = raw.get("sha256")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256) or path != f"packs/{sha256}.pack":
        raise PackError(f"pack path/sha256 mismatch in {label}")
    size = raw.get("size")
    if type(size) is not int or not (0 < size <= MAX_VERIFY_PACK_BYTES):
        raise PackError(f"invalid pack size in {label}: {size!r}")
    provides = raw.get("provides")
    if not isinstance(provides, list) or not provides:
        raise PackError(f"pack provides must be non-empty in {label}")
    seen: set[str] = set()
    for key in provides:
        if not isinstance(key, str) or not ASSET_PATH_RE.fullmatch(key) or mnpk.is_video_asset(key):
            raise PackError(f"invalid or video pack key in {label}: {key!r}")
        if key in seen:
            raise PackError(f"duplicate pack key in provides of {label}: {key}")
        seen.add(key)
    allowed_fields = {"kind", "path", "size", "sha256", "provides"}
    if kind == "chart-band":
        band = raw.get("band")
        if type(band) is not int or band < 0:
            raise PackError(f"chart-band item missing non-negative band in {label}")
        allowed_fields.add("band")
    if set(raw) - allowed_fields:
        raise PackError(f"unknown fields on pack item in {label}: {sorted(set(raw) - allowed_fields)}")
    return raw


def _validate_item_list(raw: Any, allowed_kinds: tuple[str, ...], label: str) -> tuple[list[dict[str, Any]], set[str]]:
    if not isinstance(raw, list):
        raise PackError(f"pack item list expected at {label}")
    items: list[dict[str, Any]] = []
    union: set[str] = set()
    for idx, entry in enumerate(raw):
        item = _validate_item(entry, allowed_kinds, f"{label}[{idx}]")
        provides = set(item["provides"])
        if provides & union:
            raise PackError(f"overlapping pack provides within {label}")
        union.update(provides)
        items.append(item)
    return items, union


def verify_chart_packs(
    read: Callable[[str], bytes],
    exists: Callable[[str], bool],
    *,
    directory: Path | None = None,
    verified_assets: Mapping[str, int] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Strictly validate `packs.json` and every referenced MNPK/1 pack.

    Returns `(pack_hashes, summary)` where `pack_hashes` maps `packs.json` and each
    `packs/<sha256>.pack` to its SHA-256 digest. Raises `PackError` on any mismatch.
    """
    if not exists("packs.json"):
        raise PackError("packs.json is missing")

    def read_checked(name: str) -> bytes:
        try:
            data = read(name)
        except PackError:
            raise
        except Exception as error:
            raise PackError(f"cannot read pack file {name}: {error}") from error
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise PackError(f"read({name!r}) did not return bytes")
        return bytes(data)

    raw_index = read_checked("packs.json")
    try:
        doc = json.loads(raw_index.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise PackError(f"invalid packs.json JSON: {error}") from error
    if not isinstance(doc, dict) or set(doc) != {"format", "version", "items", "charts", "modelShared", "models"}:
        raise PackError("packs.json must have exactly format, version, items, charts, modelShared, models")
    if doc["format"] != CHART_PACK_INDEX_FORMAT:
        raise PackError(f"invalid packs.json format: {doc['format']!r}")
    if type(doc["version"]) is not int or doc["version"] != CHART_PACK_INDEX_VERSION:
        raise PackError(f"invalid packs.json version: {doc['version']!r}")

    top_items, top_provides = _validate_item_list(
        doc["items"], ("chart-shared", "chart-band"), "items"
    )
    model_shared_items, model_shared_provides = _validate_item_list(
        doc["modelShared"], ("model-shared",), "modelShared"
    )

    charts_raw = doc["charts"]
    if not isinstance(charts_raw, dict):
        raise PackError("packs.json charts must be an object")
    charts_items: dict[str, tuple[list[dict[str, Any]], set[str]]] = {}
    for key, value in charts_raw.items():
        if not isinstance(key, str) or not _CHART_KEY_RE.fullmatch(key):
            raise PackError(f"invalid chart key in packs.json: {key!r}")
        chart_items, chart_union = _validate_item_list(value, ("chart-diff",), f"charts[{key!r}]")
        overlap = chart_union & top_provides
        if overlap:
            raise PackError(f"chart {key} diff packs overlap global/band provides: {sorted(overlap)[:3]}")
        charts_items[key] = (chart_items, chart_union)

    models_raw = doc["models"]
    if not isinstance(models_raw, dict):
        raise PackError("packs.json models must be an object")
    models_items: dict[str, tuple[list[dict[str, Any]], set[str]]] = {}
    for key, value in models_raw.items():
        if not isinstance(key, str) or not _MODEL_KEY_RE.fullmatch(key):
            raise PackError(f"invalid model key in packs.json: {key!r}")
        model_items, model_union = _validate_item_list(value, ("model",), f"models[{key!r}]")
        overlap = model_union & model_shared_provides
        if overlap:
            raise PackError(f"model {key} packs overlap modelShared provides: {sorted(overlap)[:3]}")
        models_items[key] = (model_items, model_union)

    all_lists = [top_items, model_shared_items] + [v[0] for v in charts_items.values()] + [v[0] for v in models_items.values()]
    by_path: dict[str, dict[str, Any]] = {}
    for items in all_lists:
        for item in items:
            existing = by_path.get(item["path"])
            if existing is not None and existing != item:
                raise PackError(f"conflicting pack item metadata for {item['path']}")
            by_path[item["path"]] = item

    pack_hashes: dict[str, str] = {"packs.json": hashlib.sha256(raw_index).hexdigest()}
    entry_total = 0
    for path in sorted(by_path):
        item = by_path[path]
        data = read_checked(path)
        if len(data) != item["size"]:
            raise PackError(f"pack byte length mismatch for {path}: got {len(data)}, expected {item['size']}")
        digest = hashlib.sha256(data).hexdigest()
        if digest != item["sha256"]:
            raise PackError(f"pack SHA-256 mismatch for {path}: got {digest}, expected {item['sha256']}")
        try:
            header = mnpk.parse_pack_header(data, pack_size=item["size"])
        except PackError:
            raise
        except Exception as error:
            raise PackError(f"invalid MNPK header in {path}: {error}") from error
        if header.kind != item["kind"]:
            raise PackError(f"pack kind mismatch for {path}: header {header.kind!r}, index {item['kind']!r}")
        if set(header.entries.keys()) != set(item["provides"]) or len(header.entries) != len(item["provides"]):
            raise PackError(f"pack provides mismatch header entries for {path}")

        pack_path_on_disk = (directory / path) if directory is not None else None
        for key, (offset, length) in header.entries.items():
            if length <= 0:
                raise PackError(f"zero-length pack entry {key} in {path}")
            if verified_assets is not None and key in verified_assets and verified_assets[key] != length:
                raise PackError(f"pack entry wire size mismatch for {key} in {path}")
            if pack_path_on_disk is not None:
                asset_file = directory / key  # type: ignore[operator]
                try:
                    if asset_file.is_symlink() or not asset_file.is_file():
                        raise PackError(f"loose source asset missing for packed entry: {key}")
                    asset_bytes = asset_file.read_bytes()
                except OSError as error:
                    raise PackError(f"cannot read loose asset {key}: {error}") from error
                if len(asset_bytes) != length:
                    raise PackError(f"packed entry size differs from loose asset {key}")
                start = header.data_base + offset
                if data[start:start + length] != asset_bytes:
                    raise PackError(f"packed entry bytes differ from loose asset {key}")
            entry_total += 1

        if pack_path_on_disk is not None:
            mnpk.verify_pack_file(pack_path_on_disk, expected_size=item["size"], expected_sha256=item["sha256"])
        pack_hashes[path] = digest

    if directory is not None:
        root = Path(directory)
        for candidate in (root, root / "packs.json", root / "packs"):
            if candidate.is_symlink() or candidate.is_junction():
                raise PackError(f"symlink/junction not allowed in chart-site packs: {candidate}")
        packs_dir = root / "packs"
        disk_pack_names: set[str] = set()
        if packs_dir.is_dir():
            for entry in packs_dir.rglob("*"):
                if entry.is_symlink() or entry.is_junction():
                    raise PackError(f"symlink/junction not allowed inside packs/: {entry}")
                if entry.is_file():
                    disk_pack_names.add(entry.name)
        expected_names = {path.split("/", 1)[1] for path in by_path}
        if disk_pack_names != expected_names:
            raise PackError(
                f"orphan or missing pack files on disk: extra={sorted(disk_pack_names - expected_names)[:5]}, "
                f"missing={sorted(expected_names - disk_pack_names)[:5]}"
            )

    summary = {
        "format": CHART_PACK_INDEX_FORMAT,
        "version": CHART_PACK_INDEX_VERSION,
        "packCount": len(by_path),
        "entryCount": entry_total,
        "itemCount": len(top_items),
        "chartCount": len(charts_items),
        "modelSharedCount": len(model_shared_items),
        "modelCount": len(models_items),
        "bytes": sum(item["size"] for item in by_path.values()),
    }
    return pack_hashes, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or verify chart-site MNPK/1 packs.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "verify"):
        sub_cmd = sub.add_parser(name)
        sub_cmd.add_argument("--root", required=True, type=Path, help="chart-site root directory")
    args = parser.parse_args(argv)

    try:
        if args.command == "build":
            doc = build_chart_packs(args.root)
            summary: dict[str, Any] = {
                "ok": True,
                "packCount": len({i["path"] for i in doc["items"] + doc["modelShared"] + [i for v in doc["charts"].values() for i in v] + [i for v in doc["models"].values() for i in v]}),
                "itemCount": len(doc["items"]),
                "chartCount": len(doc["charts"]),
                "modelCount": len(doc["models"]),
            }
        else:
            if not (args.root / "packs.json").is_file():
                raise PackError("packs.json is missing")

            def read(name: str) -> bytes:
                return (args.root / name).read_bytes()

            def exists(name: str) -> bool:
                return (args.root / name).exists()

            _hashes, summary = verify_chart_packs(read, exists, directory=args.root)
            summary["ok"] = True
    except (PackError, StoryPoolError, OSError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, sort_keys=True), flush=True)
        return 1
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
