"""Offline / incremental static pre-packing (`MNPK/1`, Scheme Q) for `story-pool/`.

Packs are strictly additive immutable CAS bundles under `story-pool/packs/<sha256>.pack`:
  - Layer 1 (`kind="template"`): `sceneBase` + `stages` and `uiBase` (+ small Overlay `hostDoc`/`simpleUiByLang`)
    orthogonal packs. Multi-part fonts may be packed per language; single-asset fonts stay loose.
  - Layer 2 (`kind="model"`): one pack (or deterministic shards) per Live2D model containing
    `models/<modelId>.json` raw disk JSON plus all `mm.files` wire blobs.
  - Layer 3A (`kind="story"`, Scheme Q): ALL non-video episode audio (`audio/*` and `.m4a/.ogg/.mp3/.wav`)
    plus `story_ref_count == 1` non-video small files. `.webm`/`.mp4` are NEVER packed.
  - Layer 3B (`kind="shared"`): global shared small shader/text blobs (`story_ref_count >= 2`, <= 64 KiB).

Loose CAS `assets/` and `models/` files are never modified or deleted during backfill. Media maps keep
`"format": "moenotes.story-media-map/1"` and gain an optional `"packs"` object. Optional `prune-loose`
safely removes verified packed non-audio loose blobs (e.g. Live2D model files) while preserving audio,
video, unpacked textures/fonts, and `models/*.json`.

CLI:
  python -B -m updater.story_pack backfill --pool-dir <pool> [--regions tw,jp] [--adv-id 10000] [--sync-meta]
  python -B -m updater.story_pack verify --pool-dir <pool> [--check-bytes] [--allow-pruned-loose]
  python -B -m updater.story_pack repair-stored --pool-dir <pool> [--regions tw,jp] [--apply] [--sync-meta]
  python -B -m updater.story_pack backfill-lang-files --pool-dir <pool> [--regions tw,jp] [--apply] [--sync-meta]
  python -B -m updater.story_pack backfill-episode-files --pool-dir <pool> [--regions tw,jp] [--apply] [--sync-meta]
  python -B -m updater.story_pack prune-loose --pool-dir <pool> [--scope l2d|non-audio] [--apply]
  python -B -m updater.story_pack strip-packs --pool-dir <pool> [--sync-meta]
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.story_assembly import extract_language_files_by_lang  # noqa: E402

from updater.story_pool import (  # noqa: E402
    ASSET_PATH_RE,
    MODEL_ID_RE,
    MODEL_PATH_RE,
    StoryPoolError,
    StoryPoolIngester,
    atomic_write_bytes,
    atomic_write_json,
    iter_descriptor_blobs as _iter_descriptor_blobs,
    reconcile_descriptor_stored,
    reconcile_files_stored,
    validate_region,
)

from updater.mnpk import (  # noqa: E402
    DEFAULT_HARD_PACK_BYTES,
    DEFAULT_SOFT_PACK_BYTES,
    FIXED_HEADER_SIZE,
    IO_CHUNK_SIZE,
    MAX_ENTRIES,
    MIN_HEADER_PADDED_LEN,
    PACK_FORMAT,
    PACK_MAGIC,
    PACK_PATH_RE,
    PackError,
    PackHeader,
    PackResult,
    PackSource,
    _HashingSink,
    _PACK_KIND_RE,
    _build_pack_plan,
    _compare_entry_bytes,
    _sha256_file,
    _source_size,
    align4,
    is_video_asset,
    parse_pack_header,
    read_pack_entry,
    split_pack_entries,
    validate_pack_key,
    verify_pack_file,
    write_pack_bytes,
    write_pack_file,
)

MEDIA_MAP_FORMAT = "moenotes.story-media-map/1"
PACKS_MANIFEST_VERSION = 1

HOST_DOC_MAX_BYTES = 1 * 1024 * 1024
SHARED_TEXT_MAX_BYTES = 64 * 1024
STORY_REF1_MAX_BYTES = 2 * 1024 * 1024
STORY_TEXTURE_MAX_BYTES = 1 * 1024 * 1024

VALID_PACK_KINDS = ("template", "model", "story", "shared")
_AUDIO_SUFFIXES = (".m4a", ".ogg", ".mp3", ".wav", ".m4a.gz", ".ogg.gz", ".mp3.gz", ".wav.gz")
_TEXTURE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".png.gz", ".jpg.gz", ".webp.gz")


def is_audio_path(asset: str, logical_key: str = "") -> bool:
    return logical_key.startswith("audio/") or asset.lower().endswith(_AUDIO_SUFFIXES)


def is_texture_asset(asset: str) -> bool:
    return asset.lower().endswith(_TEXTURE_SUFFIXES)


def iter_descriptor_blobs(desc: Any) -> list[tuple[str, int | None, int | None]]:
    """Expand `{asset}` or `{parts}` descriptors to `(asset, size, stored)` tuples."""
    return _iter_descriptor_blobs(desc)


def _wire_size_hint(size: int | None, stored: int | None, asset: str) -> int | None:
    if asset.endswith(".gz") and stored is not None:
        return stored
    return size


def _resolve_story_pool_root(pool_dir: str | Path) -> Path:
    root = Path(pool_dir)
    nested = root / "story-pool"
    if root.name == "story-pool" or (not nested.is_dir() and (root / "assets").is_dir()):
        return root
    return nested





# ---------------------------------------------------------------------------
# CAS blob resolution (local + verified CDN fallback for incremental CI)
# ---------------------------------------------------------------------------


def _verify_cas_wire(asset: str, wire: bytes) -> None:
    StoryPoolIngester._decode_and_verify(wire, asset, None, check_wire=False, stored=None)


def read_pool_blob_or_cdn(
    pool_root: str | Path,
    asset: str,
    public_pool_base: str | None = None,
    *,
    opener: Callable[[str], bytes] | None = None,
    timeout: float = 60.0,
    max_attempts: int = 3,
    cache_root: str | Path | None = None,
) -> bytes:
    """Read a CAS asset's raw wire bytes from local pool or fetch + SHA-256-verify from CDN.

    Verifies the SHA-256 embedded in `assets/<64hex>...` (decompressed content hash for `.gz`) before
    trusting or caching the bytes. Verified CDN downloads are atomically cached into `cache_root`
    (or local `story-pool/assets/` when `cache_root` is omitted).
    """
    if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
        raise PackError(f"invalid pool asset path: {asset!r}")
    story_root = _resolve_story_pool_root(pool_root)
    cache_base = Path(cache_root) if cache_root is not None else story_root
    candidates = [story_root / asset]
    if cache_base != story_root:
        candidates.append(cache_base / asset)
    for local_path in candidates:
        if local_path.is_file() and not local_path.is_symlink():
            try:
                wire = local_path.read_bytes()
                _verify_cas_wire(asset, wire)
                return wire
            except (OSError, StoryPoolError):
                pass  # Corrupt local cache: replace from verified CDN copy below.

    if not public_pool_base:
        raise PackError(f"blob {asset} missing locally and public_pool_base is not configured")
    base = public_pool_base.rstrip("/") + "/"
    url = base + asset
    write_target = cache_base / asset
    last_error: Exception | None = None
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            if opener is not None:
                wire = opener(url)
            else:
                req = Request(url, headers={"User-Agent": "moenotes-story-pack/1", "Accept": "*/*"})
                with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured public pool base
                    wire = resp.read()
            _verify_cas_wire(asset, wire)
            atomic_write_bytes(write_target, wire)
            return wire
        except HTTPError as error:
            last_error = error
            if error.code not in (403, 408, 425, 429) and not (500 <= error.code < 600):
                break
        except (URLError, TimeoutError, OSError, StoryPoolError) as error:
            last_error = error
        if attempt < max(1, max_attempts):
            time.sleep(min(1.0, 0.2 * attempt))
    raise PackError(f"failed to fetch verified blob {asset} from {url}: {last_error}")


def _fetch_verified_pack_from_cdn(
    pack_rel_path: str,
    expected_size: int,
    expected_sha256: str,
    public_pool_base: str,
    dest_path: Path,
    *,
    opener: Callable[[str], bytes] | None = None,
    timeout: float = 120.0,
    max_attempts: int = 3,
) -> Path:
    if not PACK_PATH_RE.fullmatch(pack_rel_path):
        raise PackError(f"invalid pack path: {pack_rel_path!r}")
    base = public_pool_base.rstrip("/") + "/"
    url = base + pack_rel_path
    last_error: Exception | None = None
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            if opener is not None:
                raw = opener(url)
            else:
                req = Request(url, headers={"User-Agent": "moenotes-story-pack/1", "Accept": "*/*"})
                with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured public pool base
                    raw = resp.read()
            if len(raw) != expected_size:
                raise PackError(f"pack size mismatch from {url}: got {len(raw)}, expected {expected_size}")
            digest = hashlib.sha256(raw).hexdigest()
            if digest != expected_sha256:
                raise PackError(f"pack SHA-256 mismatch from {url}: got {digest}, expected {expected_sha256}")
            parse_pack_header(raw, pack_size=expected_size)
            atomic_write_bytes(dest_path, raw)
            return dest_path
        except HTTPError as error:
            last_error = error
            if error.code not in (403, 408, 425, 429) and not (500 <= error.code < 600):
                break
        except (URLError, TimeoutError, OSError, PackError) as error:
            last_error = error
        if attempt < max(1, max_attempts):
            time.sleep(min(1.0, 0.2 * attempt))
    raise PackError(f"failed to fetch verified pack {pack_rel_path} from {url}: {last_error}")


def _build_existing_pack_index(
    all_media_maps: Iterable[Mapping[str, Any]],
) -> dict[str, tuple[str, int, str]]:
    """Map `assets/*` -> `(pack_rel_path, size, sha256)` from existing media-map pack manifests.

    Prefers smaller reusable pack layers (`shared` -> `template` -> `model` -> `story`) so
    incremental CI rebuilds can recover pruned loose blobs with minimal pack downloads.
    """
    priority = {"shared": 0, "template": 1, "model": 2, "story": 3}
    chosen: dict[str, tuple[int, str, int, str]] = {}
    for media_map in all_media_maps:
        packs = media_map.get("packs") if isinstance(media_map, Mapping) else None
        items = packs.get("items") if isinstance(packs, Mapping) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            kind = item.get("kind")
            path = item.get("path")
            size = item.get("size")
            sha256 = item.get("sha256")
            provides = item.get("provides")
            if kind not in priority or not isinstance(path, str) or not isinstance(sha256, str):
                continue
            match = PACK_PATH_RE.fullmatch(path)
            if not match or match.group(1) != sha256 or type(size) is not int or size <= 0:
                continue
            if not isinstance(provides, list):
                continue
            rank = priority[kind]
            for asset in provides:
                if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
                    continue
                prev = chosen.get(asset)
                if prev is None or rank < prev[0]:
                    chosen[asset] = (rank, path, size, sha256)
    return {asset: (path, size, sha) for asset, (_rank, path, size, sha) in chosen.items()}


class _BlobResolver:
    """Resolves pool assets to local `Path` sources, falling back to existing verified `.pack` files and CDN."""

    def __init__(
        self,
        story_root: Path,
        *,
        public_pool_base: str | None = None,
        opener: Callable[[str], bytes] | None = None,
        max_cdn_fetches: int = 2000,
        existing_pack_index: Mapping[str, tuple[str, int, str]] | None = None,
        scratch_dir: Path | None = None,
    ) -> None:
        self.story_root = story_root
        self.public_pool_base = public_pool_base
        self.opener = opener
        self.max_cdn_fetches = max_cdn_fetches
        self.existing_pack_index = dict(existing_pack_index) if existing_pack_index else {}
        self.scratch_dir = scratch_dir
        self.cdn_fetches = 0
        self.pack_fetches = 0
        self.missing: set[str] = set()
        self.cache: dict[str, Path | None] = {}
        self._pack_cache: dict[str, tuple[Path, PackHeader] | None] = {}

    def _open_existing_pack(self, pack_rel_path: str, expected_size: int, expected_sha256: str) -> tuple[Path, PackHeader] | None:
        if pack_rel_path in self._pack_cache:
            return self._pack_cache[pack_rel_path]
        local_candidates = [self.story_root / pack_rel_path]
        if self.scratch_dir is not None:
            local_candidates.append(self.scratch_dir / pack_rel_path)
        for cand in local_candidates:
            if cand.is_file() and not cand.is_symlink():
                try:
                    if cand.stat().st_size == expected_size:
                        header = parse_pack_header(cand, pack_size=expected_size)
                        self._pack_cache[pack_rel_path] = (cand, header)
                        return self._pack_cache[pack_rel_path]
                except (OSError, PackError):
                    pass
        if self.public_pool_base and self.cdn_fetches < self.max_cdn_fetches:
            dest_root = self.scratch_dir if self.scratch_dir is not None else self.story_root
            dest_path = dest_root / pack_rel_path
            try:
                self.cdn_fetches += 1
                self.pack_fetches += 1
                _fetch_verified_pack_from_cdn(
                    pack_rel_path,
                    expected_size,
                    expected_sha256,
                    self.public_pool_base,
                    dest_path,
                    opener=self.opener,
                )
                header = parse_pack_header(dest_path, pack_size=expected_size)
                self._pack_cache[pack_rel_path] = (dest_path, header)
                return self._pack_cache[pack_rel_path]
            except (PackError, OSError):
                pass
        self._pack_cache[pack_rel_path] = None
        return None

    def _extract_from_existing_pack(self, asset: str) -> Path | None:
        entry = self.existing_pack_index.get(asset)
        if entry is None:
            return None
        pack_rel_path, expected_size, expected_sha256 = entry
        opened = self._open_existing_pack(pack_rel_path, expected_size, expected_sha256)
        if opened is None:
            return None
        pack_path, header = opened
        if asset not in header.entries:
            return None
        try:
            wire = read_pack_entry(pack_path, asset, header)
            _verify_cas_wire(asset, wire)
            dest_root = self.scratch_dir if self.scratch_dir is not None else self.story_root
            dest_path = dest_root / asset
            atomic_write_bytes(dest_path, wire)
            return dest_path
        except (PackError, StoryPoolError, OSError):
            return None

    def local_size(self, asset: str) -> int | None:
        # Assets already published in an existing immutable pack have canonical wire bytes there;
        # prefer their span length over a freshly re-gzipped local loose file of different length.
        entry = self.existing_pack_index.get(asset)
        if entry is not None:
            pack_rel_path, expected_size, _sha = entry
            opened = self._pack_cache.get(pack_rel_path)
            if opened is None:
                local_candidates = [self.story_root / pack_rel_path]
                if self.scratch_dir is not None:
                    local_candidates.append(self.scratch_dir / pack_rel_path)
                for local_pack in local_candidates:
                    if local_pack.is_file() and not local_pack.is_symlink():
                        try:
                            if local_pack.stat().st_size == expected_size:
                                opened = (local_pack, parse_pack_header(local_pack, pack_size=expected_size))
                                self._pack_cache[pack_rel_path] = opened
                                break
                        except (OSError, PackError):
                            opened = None
            if opened is not None and asset in opened[1].entries:
                return opened[1].entries[asset][1]
        path = self.story_root / asset
        if path.is_file() and not path.is_symlink():
            return path.stat().st_size
        if self.scratch_dir is not None:
            scratch_path = self.scratch_dir / asset
            if scratch_path.is_file() and not scratch_path.is_symlink():
                return scratch_path.stat().st_size
        return None

    def path_for(self, asset: str) -> Path | None:
        if asset in self.cache:
            return self.cache[asset]
        if not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
            self.cache[asset] = None
            return None
        # Canonical existing pack bytes win over a locally rebuilt gzip stream of the same CAS
        # uncompressed content: old immutable packs never change on the server, so reconciling to
        # them is safe against `rsync --ignore-existing` and against shared model manifest reuse.
        if asset in self.existing_pack_index:
            from_pack = self._extract_from_existing_pack(asset)
            if from_pack is not None and from_pack.is_file():
                self.cache[asset] = from_pack
                return from_pack
        path = self.story_root / asset
        if path.is_file() and not path.is_symlink():
            self.cache[asset] = path
            return path
        if self.scratch_dir is not None:
            scratch_path = self.scratch_dir / asset
            if scratch_path.is_file() and not scratch_path.is_symlink():
                self.cache[asset] = scratch_path
                return scratch_path
        from_pack = self._extract_from_existing_pack(asset)
        if from_pack is not None and from_pack.is_file():
            self.cache[asset] = from_pack
            return from_pack
        if self.public_pool_base and self.cdn_fetches < self.max_cdn_fetches:
            cache_base = self.scratch_dir if self.scratch_dir is not None else self.story_root
            try:
                self.cdn_fetches += 1
                read_pool_blob_or_cdn(
                    self.story_root, asset, self.public_pool_base,
                    opener=self.opener, cache_root=cache_base,
                )
                cached = cache_base / asset
                self.cache[asset] = cached if cached.is_file() else None
                return self.cache[asset]
            except (PackError, StoryPoolError, OSError):
                pass
        self.missing.add(asset)
        self.cache[asset] = None
        return None


# ---------------------------------------------------------------------------
# Media-map discovery and Scheme Q layer builders
# ---------------------------------------------------------------------------


def _common_media_files(media_map: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    files = media_map.get("commonMediaFiles")
    return files if isinstance(files, dict) else {}


def compute_story_ref_counts(media_maps: Iterable[Mapping[str, Any]]) -> Counter[str]:
    """Count how many stories reference each non-video `commonMediaFiles` asset (per-story deduplicated)."""
    counts: Counter[str] = Counter()
    for media_map in media_maps:
        if not isinstance(media_map, Mapping):
            continue
        story_assets: set[str] = set()
        for desc in _common_media_files(media_map).values():
            try:
                blobs = iter_descriptor_blobs(desc)
            except StoryPoolError:
                continue
            for asset, _size, _stored in blobs:
                if isinstance(asset, str) and ASSET_PATH_RE.fullmatch(asset) and not is_video_asset(asset):
                    story_assets.add(asset)
        counts.update(story_assets)
    return counts


def _iter_map_paths(story_root: Path, subdir: str, regions: Iterable[str] | None, adv_ids: set[int] | None):
    base = story_root / subdir / "media-maps"
    if not base.is_dir():
        return
    region_dirs = []
    if regions is None:
        for entry in sorted(base.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                region_dirs.append(entry.name)
    else:
        region_dirs = [validate_region(r) for r in regions]
    for reg in region_dirs:
        validate_region(reg)
        reg_dir = base / reg
        if not reg_dir.is_dir():
            continue
        for file in sorted(reg_dir.glob("*.json")):
            if not file.stem.isdigit() or file.is_symlink():
                continue
            adv_id = int(file.stem)
            if adv_id <= 0:
                continue
            if adv_ids is not None and adv_id not in adv_ids:
                continue
            yield reg, adv_id, file


def _discover_media_map_files(
    story_root: Path,
    regions: Iterable[str] | None,
    adv_ids: set[int] | None,
    *,
    source: str = "preferred",
) -> dict[tuple[str, int], Path]:
    """Locate media-map JSONs. `source` is 'internal', 'meta', or 'preferred' (internal first, else meta)."""
    found: dict[tuple[str, int], Path] = {}
    if source in ("internal", "preferred"):
        for reg, adv_id, path in _iter_map_paths(story_root, "internal", regions, adv_ids):
            found[(reg, adv_id)] = path
    if source == "meta":
        for reg, adv_id, path in _iter_map_paths(story_root, "meta", regions, adv_ids):
            found[(reg, adv_id)] = path
    elif source == "preferred":
        for reg, adv_id, path in _iter_map_paths(story_root, "meta", regions, adv_ids):
            found.setdefault((reg, adv_id), path)
    return found


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise PackError(f"cannot read JSON {path}: {error}") from error


def _descriptor_wire_size(
    blobs: list[tuple[str, int | None, int | None]], resolver: _BlobResolver
) -> int:
    total = 0
    for asset, size, stored in blobs:
        local = resolver.local_size(asset)
        if local is not None:
            total += local
        else:
            hint = _wire_size_hint(size, stored, asset)
            if hint is not None:
                total += hint
    return total


def _pack_sources_from_assets(
    assets: Iterable[str], resolver: _BlobResolver
) -> dict[str, PackSource]:
    out: dict[str, PackSource] = {}
    for asset in sorted(set(assets)):
        if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
            continue
        path = resolver.path_for(asset)
        if path is not None:
            out[asset] = path
    return out


def _make_pack_item(result: PackResult, *, model_id: str | None = None, include_provides: bool = True) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": result.kind,
        "path": result.path,
        "size": result.size,
        "sha256": result.sha256,
    }
    if model_id is not None:
        item["modelId"] = model_id
    if include_provides:
        provides = sorted(key for key in result.entries if key.startswith("assets/"))
        item["provides"] = provides
    return item


def _build_template_items(
    story_root: Path, media_map: Mapping[str, Any], resolver: _BlobResolver,
    soft_limit: int, hard_limit: int,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    base_templates = media_map.get("baseTemplates") if isinstance(media_map.get("baseTemplates"), dict) else {}

    scene_assets: set[str] = set()
    if isinstance(base_templates.get("sceneBase"), dict):
        for asset, _s, _st in iter_descriptor_blobs(base_templates["sceneBase"]):
            scene_assets.add(asset)
    stages = media_map.get("stages") if isinstance(media_map.get("stages"), dict) else {}
    for desc in stages.values():
        if isinstance(desc, dict):
            for asset, _s, _st in iter_descriptor_blobs(desc):
                scene_assets.add(asset)

    ui_assets: set[str] = set()
    if isinstance(base_templates.get("uiBase"), dict):
        for asset, _s, _st in iter_descriptor_blobs(base_templates["uiBase"]):
            ui_assets.add(asset)
    overlay = media_map.get("overlay") if isinstance(media_map.get("overlay"), dict) else {}
    host_doc = overlay.get("hostDoc")
    if isinstance(host_doc, dict):
        host_blobs = iter_descriptor_blobs(host_doc)
        if _descriptor_wire_size(host_blobs, resolver) < HOST_DOC_MAX_BYTES:
            ui_assets.update(asset for asset, _s, _st in host_blobs)
    simple_ui = overlay.get("simpleUiByLang") if isinstance(overlay.get("simpleUiByLang"), dict) else {}
    for desc in simple_ui.values():
        if isinstance(desc, dict):
            for asset, _s, _st in iter_descriptor_blobs(desc):
                ui_assets.add(asset)

    for group_assets in (scene_assets, ui_assets):
        sources = _pack_sources_from_assets(group_assets, resolver)
        chunks, _oversized = split_pack_entries(sources, soft_limit=soft_limit, hard_limit=hard_limit)
        for chunk in chunks:
            if chunk:
                result = write_pack_file(chunk, "template", story_root / "packs")
                items.append(_make_pack_item(result, include_provides=True))

    # Fonts: leave single-asset fonts loose (1 IDB hit after first load); pack ONLY multi-part
    # fonts separately per language so zero bytes from other languages are ever downloaded.
    font_maps = [
        base_templates.get("fontsByLang"),
        overlay.get("simpleFontsByLang"),
    ]
    for font_map in font_maps:
        if not isinstance(font_map, dict):
            continue
        for lang in sorted(font_map):
            desc = font_map[lang]
            if not isinstance(desc, dict) or not isinstance(desc.get("parts"), list):
                continue
            if len(desc["parts"]) <= 1:
                continue
            font_assets = [asset for asset, _s, _st in iter_descriptor_blobs(desc)]
            sources = _pack_sources_from_assets(font_assets, resolver)
            chunks, _oversized = split_pack_entries(sources, soft_limit=soft_limit, hard_limit=hard_limit)
            for chunk in chunks:
                if chunk:
                    result = write_pack_file(chunk, "template", story_root / "packs")
                    items.append(_make_pack_item(result, include_provides=True))
    return items


def _collect_model_assets(media_map: Mapping[str, Any], model_id: str, mm: Mapping[str, Any]) -> set[str]:
    assets: set[str] = set()
    files = mm.get("files") if isinstance(mm.get("files"), dict) else {}
    for desc in files.values():
        if isinstance(desc, dict):
            for asset, _s, _st in iter_descriptor_blobs(desc):
                if isinstance(asset, str) and ASSET_PATH_RE.fullmatch(asset) and not is_video_asset(asset):
                    assets.add(asset)
    prefabs = media_map.get("modelPrefabs") if isinstance(media_map.get("modelPrefabs"), dict) else {}
    prefab = prefabs.get(model_id) if isinstance(prefabs.get(model_id), dict) else {}
    core_prefab = prefab.get("corePrefab") if isinstance(prefab.get("corePrefab"), dict) else {}
    if isinstance(core_prefab.get("asset"), str) and ASSET_PATH_RE.fullmatch(core_prefab["asset"]):
        if not is_video_asset(core_prefab["asset"]):
            assets.add(core_prefab["asset"])
    return assets


def _build_model_items_for_model(
    story_root: Path, model_id: str, media_map: Mapping[str, Any], resolver: _BlobResolver,
    soft_limit: int, hard_limit: int,
) -> list[dict[str, Any]]:
    if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
        return []
    manifest_rel = f"models/{model_id}.json"
    manifest_path = story_root / manifest_rel
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return []
    model_bytes = manifest_path.read_bytes()
    try:
        mm = json.loads(model_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return []
    if not isinstance(mm, dict):
        return []

    sources: dict[str, PackSource] = {manifest_rel: model_bytes}
    sources.update(_pack_sources_from_assets(_collect_model_assets(media_map, model_id, mm), resolver))

    chunks, _oversized = split_pack_entries(
        sources, soft_limit=soft_limit, hard_limit=hard_limit, priority_keys=[manifest_rel]
    )
    items: list[dict[str, Any]] = []
    for chunk in chunks:
        result = write_pack_file(chunk, "model", story_root / "packs")
        # Include `provides` on all shards (especially important for >=2 shards) listing assets in this shard;
        # browser also dynamically indexes every entry from the MNPK header and maps modelId -> manifest.
        items.append(_make_pack_item(result, model_id=model_id, include_provides=True))
    return items


def _story_candidate_assets(
    media_map: Mapping[str, Any], ref_counts: Counter[str], resolver: _BlobResolver
) -> dict[str, int]:
    candidates: dict[str, int] = {}
    for logical_key, desc in _common_media_files(media_map).items():
        if not isinstance(desc, dict):
            continue
        try:
            blobs = iter_descriptor_blobs(desc)
        except StoryPoolError:
            continue
        for asset, size, stored in blobs:
            if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
                continue
            wire_size = resolver.local_size(asset)
            if wire_size is None:
                wire_size = _wire_size_hint(size, stored, asset) or 0
            ref = ref_counts.get(asset, 1)
            include = False
            if is_audio_path(asset, logical_key if isinstance(logical_key, str) else ""):
                # Scheme Q: ALL non-video episode audio (voices AND shared BGM/SE + audio/*.json cue sheets).
                include = True
            elif ref == 1 and wire_size <= STORY_REF1_MAX_BYTES:
                # `ref == 1` small files; large CG textures stay loose (crisp packs).
                if is_texture_asset(asset) and wire_size > STORY_TEXTURE_MAX_BYTES:
                    include = False
                else:
                    include = True
            if include:
                candidates[asset] = wire_size
    return candidates


def _build_story_items(
    story_root: Path, media_map: Mapping[str, Any], ref_counts: Counter[str], resolver: _BlobResolver,
    soft_limit: int, hard_limit: int,
) -> tuple[list[dict[str, Any]], set[str]]:
    candidates = _story_candidate_assets(media_map, ref_counts, resolver)
    sources = _pack_sources_from_assets(candidates.keys(), resolver)
    chunks, _oversized = split_pack_entries(sources, soft_limit=soft_limit, hard_limit=hard_limit)
    items: list[dict[str, Any]] = []
    packed_keys: set[str] = set()
    for chunk in chunks:
        result = write_pack_file(chunk, "story", story_root / "packs")
        items.append(_make_pack_item(result, include_provides=True))
        packed_keys.update(chunk.keys())
    return items, packed_keys


def _collect_shared_candidates(
    story_root: Path, all_media_maps: Iterable[Mapping[str, Any]], ref_counts: Counter[str],
    resolver: _BlobResolver,
) -> set[str]:
    text_suffixes = (".glsl", ".glsl.gz", ".json", ".json.gz")
    candidates: set[str] = set()
    for media_map in all_media_maps:
        for logical_key, desc in _common_media_files(media_map).items():
            if not isinstance(logical_key, str) or logical_key.startswith("audio/") or not isinstance(desc, dict):
                continue
            try:
                blobs = iter_descriptor_blobs(desc)
            except StoryPoolError:
                continue
            for asset, size, stored in blobs:
                if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
                    continue
                if not asset.lower().endswith(text_suffixes):
                    continue
                if ref_counts.get(asset, 0) < 2:
                    continue
                wire_size = resolver.local_size(asset)
                if wire_size is None:
                    wire_size = _wire_size_hint(size, stored, asset)
                if wire_size is None or wire_size > SHARED_TEXT_MAX_BYTES:
                    continue
                candidates.add(asset)
    return candidates


def _build_global_shared_artifacts(
    story_root: Path, shared_candidates: set[str], resolver: _BlobResolver,
    soft_limit: int, hard_limit: int,
) -> list[PackResult]:
    sources = _pack_sources_from_assets(shared_candidates, resolver)
    chunks, _oversized = split_pack_entries(sources, soft_limit=soft_limit, hard_limit=hard_limit)
    return [write_pack_file(chunk, "shared", story_root / "packs") for chunk in chunks if chunk]


def _parse_csv_list(value: str | Iterable[str] | None) -> list[str]:
    if value is None:
        return []
    raw = value.split(",") if isinstance(value, str) else list(value)
    out: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            token = part.strip()
            if token:
                out.append(token)
    return out


def _parse_adv_ids(value: str | Iterable[str] | None) -> set[int] | None:
    tokens = _parse_csv_list(value)
    if not tokens:
        return None
    out: set[int] = set()
    for token in tokens:
        if not token.isdigit() or int(token) <= 0:
            raise PackError(f"invalid --adv-id value: {token!r}")
        out.add(int(token))
    return out


def _parse_only(value: str | Iterable[str] | None) -> set[str]:
    tokens = _parse_csv_list(value) if value is not None else list(VALID_PACK_KINDS)
    only = set(tokens)
    invalid = only - set(VALID_PACK_KINDS)
    if invalid or not only:
        raise PackError(f"invalid --only layers: {sorted(invalid)} (allowed: {list(VALID_PACK_KINDS)})")
    return only


def _sorted_pack_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {kind: idx for idx, kind in enumerate(VALID_PACK_KINDS)}
    return sorted(items, key=lambda item: (order.get(item.get("kind"), 99), item.get("path", ""), str(item.get("modelId", ""))))


def _compact_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _iter_media_map_descriptors(media_map: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Yield `(label, descriptor)` for every runtime descriptor location in a story media map."""
    found: list[tuple[str, dict[str, Any]]] = []

    def add(label: str, value: Any) -> None:
        if isinstance(value, dict) and ("asset" in value or "parts" in value):
            found.append((label, value))

    def add_map(label: str, value: Any) -> None:
        if isinstance(value, dict):
            for key in sorted(value):
                add(f"{label}.{key}", value[key])

    add_map("commonMediaFiles", media_map.get("commonMediaFiles"))
    add("episodeFile", media_map.get("episodeFile"))
    lang_files_by_lang = media_map.get("languageFilesByLang")
    if isinstance(lang_files_by_lang, dict):
        for lang in sorted(lang_files_by_lang):
            lang_map = lang_files_by_lang[lang]
            if isinstance(lang_map, dict):
                for key in sorted(lang_map):
                    add(f"languageFilesByLang.{lang}.{key}", lang_map[key])
    add_map("stages", media_map.get("stages"))
    base = media_map.get("baseTemplates")
    if isinstance(base, dict):
        add("baseTemplates.sceneBase", base.get("sceneBase"))
        add("baseTemplates.uiBase", base.get("uiBase"))
        add_map("baseTemplates.fontsByLang", base.get("fontsByLang"))
    overlay = media_map.get("overlay")
    if isinstance(overlay, dict):
        add("overlay.hostDoc", overlay.get("hostDoc"))
        add_map("overlay.simpleUiByLang", overlay.get("simpleUiByLang"))
        add_map("overlay.simpleFontsByLang", overlay.get("simpleFontsByLang"))
    prefabs = media_map.get("modelPrefabs")
    if isinstance(prefabs, dict):
        for key in sorted(prefabs):
            prefab = prefabs[key]
            if isinstance(prefab, dict):
                add(f"modelPrefabs.{key}.corePrefab", prefab.get("corePrefab"))
    return found


def _reconcile_descs_collect(
    pairs: Iterable[tuple[str, dict[str, Any]]],
    wire_sizes: Mapping[str, int],
    *,
    fill_missing: bool = False,
) -> tuple[int, dict[str, int | None], int]:
    """Reconcile descriptors in place; returns `(changed_desc_count, changed_assets, changed_blobs)`."""
    changed_descs = 0
    changed_assets: dict[str, int | None] = {}
    changed_blobs = 0
    for _label, desc in pairs:
        before = iter_descriptor_blobs(desc)
        if not reconcile_descriptor_stored(desc, wire_sizes, fill_missing=fill_missing):
            continue
        after = iter_descriptor_blobs(desc)
        changed_descs += 1
        for (asset, _size0, stored0), (_a1, _s1, stored1) in zip(before, after):
            if stored0 != stored1 and stored1 is not None:
                changed_blobs += 1
                changed_assets.setdefault(asset, next((sz for a, sz, _st in after if a == asset), None))
    return changed_descs, changed_assets, changed_blobs


def _deep_verify_cas_wire(asset: str, size: int | None, wire: bytes) -> None:
    try:
        StoryPoolIngester._decode_and_verify(wire, asset, size, check_wire=False, stored=None)
    except StoryPoolError as error:
        raise PackError(f"canonical wire verification failed for {asset}: {error}") from error


def _run_backfill(
    pool_dir: str | Path,
    *,
    regions: Iterable[str] | None = ("tw", "jp"),
    adv_ids: set[int] | None = None,
    only: set[str] | None = None,
    sync_meta: bool = False,
    max_pack_bytes: int | None = None,
    public_pool_base: str | None = None,
    opener: Callable[[str], bytes] | None = None,
    targets: list[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    story_root = _resolve_story_pool_root(pool_dir)
    packs_dir = story_root / "packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    only_set = set(only) if only is not None else set(VALID_PACK_KINDS)

    if max_pack_bytes is not None:
        if type(max_pack_bytes) is not int or max_pack_bytes <= 1024:
            raise PackError("max_pack_bytes must be an integer > 1024")
        soft_limit = min(DEFAULT_SOFT_PACK_BYTES, max_pack_bytes)
        hard_limit = max_pack_bytes
    else:
        soft_limit = DEFAULT_SOFT_PACK_BYTES
        hard_limit = DEFAULT_HARD_PACK_BYTES

    region_list = [validate_region(r) for r in _parse_csv_list(regions)] if regions is not None else None

    # Reference counts and global shared pack derive from ALL local media maps (every region) so
    # shared vs episode-unique classification never depends on --adv-id canary filtering.
    all_map_paths = _discover_media_map_files(story_root, None, None, source="preferred")
    all_media_maps: list[dict[str, Any]] = []
    for key in sorted(all_map_paths):
        try:
            doc = _read_json_file(all_map_paths[key])
        except PackError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("commonMediaFiles"), dict):
            all_media_maps.append(doc)
    ref_counts = compute_story_ref_counts(all_media_maps)
    existing_pack_index = _build_existing_pack_index(all_media_maps)

    with tempfile.TemporaryDirectory(prefix="moenotes-pack-scratch-") as tmp_scratch:
        resolver = _BlobResolver(
            story_root,
            public_pool_base=public_pool_base,
            opener=opener,
            existing_pack_index=existing_pack_index,
            scratch_dir=Path(tmp_scratch),
        )

        shared_artifacts: list[PackResult] = []
        if "shared" in only_set:
            shared_candidates = _collect_shared_candidates(story_root, all_media_maps, ref_counts, resolver)
            shared_artifacts = _build_global_shared_artifacts(story_root, shared_candidates, resolver, soft_limit, hard_limit)

        target_paths = _discover_media_map_files(story_root, region_list, adv_ids, source="preferred")
        if targets is not None:
            wanted = set(targets)
            target_paths = {key: path for key, path in target_paths.items() if key in wanted}
        if adv_ids is not None:
            found_ids = {adv_id for (_reg, adv_id) in target_paths}
            missing_ids = sorted(adv_ids - found_ids)
            if missing_ids:
                raise PackError(f"no media maps found locally for requested advIds: {missing_ids}")

        model_cache: dict[str, list[dict[str, Any]]] = {}
        models_reconciled_done: set[str] = set()
        updated: list[str] = []
        stored_descriptors_reconciled = 0
        model_manifests_reconciled = 0
        thin_manifests_reconciled = 0

        def canonical_wire_sizes_for(assets: Iterable[str]) -> tuple[dict[str, int], dict[str, Path]]:
            sizes: dict[str, int] = {}
            paths: dict[str, Path] = {}
            for asset in sorted(set(assets)):
                # Only `.gz` descriptors carry `stored`. For packed `.gz` assets resolve the
                # canonical existing pack slice (pack URL fetch only). For loose-only `.gz`
                # assets use local pool bytes when present without probing loose CDN URLs.
                if not isinstance(asset, str) or not asset.endswith(".gz") or not ASSET_PATH_RE.fullmatch(asset):
                    continue
                resolved: Path | None = None
                if asset in resolver.existing_pack_index or asset in resolver.cache:
                    resolved = resolver.path_for(asset)
                else:
                    local_cands = [story_root / asset]
                    if resolver.scratch_dir is not None:
                        local_cands.append(resolver.scratch_dir / asset)
                    for cand in local_cands:
                        if cand.is_file() and not cand.is_symlink():
                            resolved = cand
                            break
                if resolved is not None and resolved.is_file():
                    try:
                        sizes[asset] = resolved.stat().st_size
                        paths[asset] = resolved
                    except OSError:
                        continue
            return sizes, paths

        def verify_repaired_assets(
            changed_assets: Mapping[str, int | None], paths: Mapping[str, Path],
            verified: set[str],
        ) -> None:
            for asset, size in changed_assets.items():
                if asset in verified:
                    continue
                if asset not in paths:
                    raise PackError(f"cannot canonicalize stored for missing asset {asset}")
                _deep_verify_cas_wire(asset, size, paths[asset].read_bytes())
                verified.add(asset)

        # First pass: write ALL pack files and collect items before touching any media-map file.
        pending_updates: list[tuple[Path, dict[str, Any]]] = []
        story_errors: list[dict[str, str]] = []
        for (reg, adv_id) in sorted(target_paths):
            path = target_paths[(reg, adv_id)]
            try:
                raw_mm = _read_json_file(path)
                if not isinstance(raw_mm, dict) or raw_mm.get("format") != MEDIA_MAP_FORMAT:
                    raise PackError(f"{path} is not a {MEDIA_MAP_FORMAT} media map")
                media_map = copy.deepcopy(raw_mm)

                # Canonicalize `.gz` stored hints BEFORE building packs or model manifest entries.
                # Existing immutable pack entries are canonical (resolver is pack-first); loose
                # pool blobs are canonical for assets never packed. CAS sha256 + uncompressed size
                # are verified for every repaired asset before any JSON/pack is persisted.
                referenced_assets, _ = _collect_media_map_all_assets(story_root, media_map, {})
                thin_pairs: list[tuple[Path, dict[str, Any]]] = []
                for manifest_sub in ("internal", "meta"):
                    tpath = story_root / manifest_sub / "manifests" / reg / f"{adv_id}.json"
                    if tpath.is_file() and not tpath.is_symlink():
                        tdoc = _read_json_file(tpath)
                        if isinstance(tdoc, dict):
                            thin_pairs.append((tpath, tdoc))
                            for files_map in [tdoc.get("files"), *[
                                (g or {}).get("files") for g in (tdoc.get("languages") or {}).values()
                                if isinstance(g, dict)
                            ]]:
                                if isinstance(files_map, dict):
                                    for tdesc in files_map.values():
                                        for ta, _ts, _tst in _safe_blobs(tdesc):
                                            referenced_assets.add(ta)
                wire_sizes, wire_paths = canonical_wire_sizes_for(referenced_assets)
                verified_assets: set[str] = set()

                mm_c, mm_assets, _b = _reconcile_descs_collect(
                    _iter_media_map_descriptors(media_map), wire_sizes
                )
                verify_repaired_assets(mm_assets, wire_paths, verified_assets)
                stored_descriptors_reconciled += mm_c

                models_map = media_map.get("models") if isinstance(media_map.get("models"), dict) else {}
                for model_id in sorted(models_map):
                    if not MODEL_ID_RE.fullmatch(model_id) or model_id in models_reconciled_done:
                        continue
                    mpath = story_root / "models" / f"{model_id}.json"
                    if not mpath.is_file() or mpath.is_symlink():
                        continue
                    mdoc = _read_json_file(mpath)
                    if not isinstance(mdoc, dict):
                        continue
                    # Ensure model file blobs not in commonMediaFiles also have canonical sizes.
                    model_assets = {
                        asset for desc in (mdoc.get("files") or {}).values()
                        if isinstance(desc, dict)
                        for asset, _s, _st in _safe_blobs(desc)
                    }
                    extra_sizes, extra_paths = canonical_wire_sizes_for(model_assets)
                    merged_sizes = {**extra_sizes, **wire_sizes}
                    merged_paths = {**extra_paths, **wire_paths}
                    m_files = mdoc.get("files") if isinstance(mdoc.get("files"), dict) else {}
                    mc, m_assets, _mb = _reconcile_descs_collect(
                        [(str(k), v) for k, v in m_files.items() if isinstance(v, dict)], merged_sizes
                    )
                    verify_repaired_assets(m_assets, merged_paths, verified_assets)
                    if mc:
                        atomic_write_bytes(mpath, _compact_json_bytes(mdoc))
                        model_manifests_reconciled += 1
                        stored_descriptors_reconciled += mc
                    models_reconciled_done.add(model_id)

                for tpath, tdoc in thin_pairs:
                    tfiles = tdoc.get("files") if isinstance(tdoc.get("files"), dict) else {}
                    tgroups = tdoc.get("languages") if isinstance(tdoc.get("languages"), dict) else {}
                    tpairs: list[tuple[str, dict[str, Any]]] = [
                        (str(k), v) for k, v in tfiles.items() if isinstance(v, dict)
                    ]
                    for gname in sorted(tgroups):
                        group = tgroups[gname]
                        if isinstance(group, dict) and isinstance(group.get("files"), dict):
                            tpairs.extend(
                                (f"{gname}.{k}", v) for k, v in group["files"].items() if isinstance(v, dict)
                            )
                    tc, t_assets, _tb = _reconcile_descs_collect(tpairs, wire_sizes)
                    if tc:
                        verify_repaired_assets(t_assets, wire_paths, verified_assets)
                        atomic_write_bytes(tpath, _compact_json_bytes(tdoc))
                        thin_manifests_reconciled += 1
                        stored_descriptors_reconciled += tc

                new_items: list[dict[str, Any]] = []
                _populate_story_pack_items(
                    story_root, media_map, ref_counts, shared_artifacts, model_cache, resolver,
                    only_set, soft_limit, hard_limit, new_items,
                )
            except Exception as error:
                story_errors.append({"target": f"{reg}/{adv_id}", "error": str(error)[:500]})
                continue

            # Preserve existing pack items of kinds NOT selected by `only`.
            existing_packs = media_map.get("packs") if isinstance(media_map.get("packs"), dict) else {}
            preserved = [
                item for item in (existing_packs.get("items") or [])
                if isinstance(item, dict) and item.get("kind") in VALID_PACK_KINDS and item.get("kind") not in only_set
            ]
            merged = dict(media_map)
            merged["packs"] = {"version": PACKS_MANIFEST_VERSION, "items": _sorted_pack_items(preserved + new_items)}
            merged["format"] = MEDIA_MAP_FORMAT  # unchanged media-map format

            internal_target = story_root / "internal" / "media-maps" / reg / f"{adv_id}.json"
            pending_updates.append((internal_target, merged))
            if sync_meta:
                public_target = story_root / "meta" / "media-maps" / reg / f"{adv_id}.json"
                pending_updates.append((public_target, merged))
            updated.append(f"{reg}/{adv_id}")

        for target_path, merged in pending_updates:
            atomic_write_json(target_path, merged)

        unique_paths: set[str] = set()
        for _path, merged in pending_updates:
            for item in merged["packs"]["items"]:
                unique_paths.add(item["path"])

        return {
            "storiesUpdated": len(updated),
            "targets": updated,
            "storyErrors": story_errors,
            "packsReferenced": sum(len(merged["packs"]["items"]) for _path, merged in pending_updates),
            "uniquePacksReferenced": len(unique_paths),
            "sharedPacks": len(shared_artifacts),
            "packsDir": str(packs_dir),
            "cdnFetches": resolver.cdn_fetches,
            "packFetches": resolver.pack_fetches,
            "missingLocalBlobs": len(resolver.missing),
            "storedDescriptorsReconciled": stored_descriptors_reconciled,
            "modelManifestsReconciled": model_manifests_reconciled,
            "thinManifestsReconciled": thin_manifests_reconciled,
        }


def _populate_story_pack_items(
    story_root: Path, media_map: dict[str, Any], ref_counts: Counter[str],
    shared_artifacts: list[PackResult], model_cache: dict[str, list[dict[str, Any]]],
    resolver: _BlobResolver, only_set: set[str], soft_limit: int, hard_limit: int,
    out: list[dict[str, Any]],
) -> None:
    if "template" in only_set:
        out.extend(_build_template_items(story_root, media_map, resolver, soft_limit, hard_limit))
    if "model" in only_set:
        models = media_map.get("models") if isinstance(media_map.get("models"), dict) else {}
        for model_id in sorted(models):
            if model_id not in model_cache:
                model_cache[model_id] = _build_model_items_for_model(
                    story_root, model_id, media_map, resolver, soft_limit, hard_limit
                )
            out.extend(model_cache[model_id])
    if "story" in only_set:
        story_items, _packed = _build_story_items(story_root, media_map, ref_counts, resolver, soft_limit, hard_limit)
        out.extend(story_items)
    if "shared" in only_set:
        common_assets = {
            asset
            for desc in _common_media_files(media_map).values()
            if isinstance(desc, dict)
            for asset, _s, _st in _safe_blobs(desc)
            if not is_video_asset(asset)
        }
        for artifact in shared_artifacts:
            provides = sorted(common_assets.intersection(artifact.entries.keys()))
            if provides:
                item = _make_pack_item(artifact, include_provides=False)
                item["provides"] = provides
                out.append(item)


def _safe_blobs(desc: Any) -> list[tuple[str, int | None, int | None]]:
    try:
        return iter_descriptor_blobs(desc)
    except StoryPoolError:
        return []


def backfill_story_packs(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    only: str | Iterable[str] | None = None,
    sync_meta: bool = False,
    max_pack_bytes: int | None = None,
    public_pool_base: str | None = None,
    opener: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Offline 4-layer backfill from local `story-pool` contents; updates media-maps after packs are written."""
    region_list = _parse_csv_list(regions) if regions is not None else None
    return _run_backfill(
        pool_dir,
        regions=region_list,
        adv_ids=_parse_adv_ids(adv_ids),
        only=_parse_only(only),
        sync_meta=sync_meta,
        max_pack_bytes=max_pack_bytes,
        public_pool_base=public_pool_base,
        opener=opener,
    )


def pack_stories_incremental(
    pool_dir: str | Path,
    targets: Iterable[tuple[str, int]],
    *,
    public_pool_base: str | None = None,
    opener: Callable[[str], bytes] | None = None,
    publish_public_meta: bool = True,
) -> dict[str, Any]:
    """Producer hook: build Scheme Q packs for the given `(region, advId)` list after media-map extraction."""
    target_list = [(validate_region(reg), int(adv_id)) for reg, adv_id in targets]
    if not target_list:
        return {"storiesUpdated": 0, "targets": [], "uniquePacksReferenced": 0}
    return _run_backfill(
        pool_dir,
        regions=None,
        adv_ids=None,
        only=set(VALID_PACK_KINDS),
        sync_meta=publish_public_meta,
        public_pool_base=public_pool_base,
        opener=opener,
        targets=target_list,
    )


# ---------------------------------------------------------------------------
# Verify and rollback
# ---------------------------------------------------------------------------


def _validate_pack_item_manifest(item: Any) -> str:
    if not isinstance(item, dict):
        raise PackError("packs.items entries must be objects")
    kind = item.get("kind")
    if kind not in VALID_PACK_KINDS:
        raise PackError(f"invalid pack item kind: {kind!r}")
    path = item.get("path")
    if not isinstance(path, str):
        raise PackError(f"pack item path must be string: {path!r}")
    match = PACK_PATH_RE.fullmatch(path)
    if not match:
        raise PackError(f"invalid pack path: {path!r}")
    sha256 = item.get("sha256")
    if not isinstance(sha256, str) or sha256 != match.group(1):
        raise PackError(f"pack sha256 does not match path hash: {sha256!r} vs {path}")
    size = item.get("size")
    if type(size) is not int or size <= 0 or size > 64 * 1024 * 1024:
        raise PackError(f"invalid pack size in media map: {size!r}")
    if kind == "model":
        model_id = item.get("modelId")
        if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
            raise PackError(f"model pack item missing valid modelId: {item!r}")
    provides = item.get("provides")
    if kind != "model" or provides is not None:
        if not isinstance(provides, list) or (kind != "model" and not provides):
            raise PackError(f"pack item {kind} requires non-empty provides array")
        for asset in provides:
            if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
                raise PackError(f"invalid or video asset in provides: {asset!r}")
    return match.group(1)


_PACK_FETCH_PRIORITY = {"shared": 1, "template": 2, "story": 3, "model": 4}
# WireLoc = (actual_wire_byte_length, pack_path_or_None_for_loose, pack_header_or_None)
WireLoc = tuple[int, Path | None, PackHeader | None]


def _loose_wire_loc(story_root: Path, key: str) -> WireLoc | None:
    path = story_root / key
    if path.is_file() and not path.is_symlink():
        try:
            return (path.stat().st_size, None, None)
        except OSError:
            return None
    return None


def _wire_locs_from_pack_items(
    story_root: Path,
    items: Any,
    by_rel: dict[str, tuple[Path, PackHeader]],
    byte_loc_overrides: Mapping[str, WireLoc] | None = None,
) -> dict[str, WireLoc]:
    """Map pool asset keys to wire locations using the browser's pack-fetch priority rules.

    Mirrors `createStoryPackFetch` in `pack.ts`: items are applied in array order with
    `model (4) > story (3) > template (2) > shared (1)` and ties replaced (`>=`). Model packs
    also map every header entry (registered once a model pack is loaded) and their manifest.
    """
    mapping: dict[str, WireLoc] = {}
    priorities: dict[str, int] = {}
    if not isinstance(items, list):
        return mapping
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        prio = _PACK_FETCH_PRIORITY.get(kind)
        rel = item.get("path")
        if prio is None or not isinstance(rel, str) or rel not in by_rel:
            continue
        pack_path, header = by_rel[rel]
        if kind == "model":
            keys = sorted(header.entries.keys())
        else:
            keys = [k for k in (item.get("provides") or []) if isinstance(k, str)]
        for key in keys:
            if key not in header.entries:
                continue
            prev_prio = priorities.get(key)
            if prev_prio is None or prio >= prev_prio:
                length = header.entries[key][1]
                if byte_loc_overrides and key in byte_loc_overrides:
                    ov = byte_loc_overrides[key]
                    mapping[key] = (length, ov[1], ov[2])
                else:
                    mapping[key] = (length, pack_path, header)
                priorities[key] = prio
    return mapping


def _read_wire_at_loc(story_root: Path, asset: str, loc: WireLoc) -> bytes:
    length, pack_path, header = loc
    if pack_path is not None:
        if header is None:
            header = parse_pack_header(pack_path)
        wire = read_pack_entry(pack_path, asset, header)
    else:
        try:
            wire = (story_root / asset).read_bytes()
        except OSError as error:
            raise PackError(f"cannot read loose wire blob {asset}: {error}") from error
    if len(wire) != length:
        raise PackError(f"wire byte length changed for {asset}: read {len(wire)}, expected {length}")
    return wire


def _check_wire_size_invariants(
    label: str,
    descriptors: Iterable[tuple[str, dict[str, Any]]],
    story_root: Path,
    mapping: Mapping[str, WireLoc],
    errors: list[str],
    extra_fallback: Mapping[str, list[WireLoc]] | None = None,
) -> int:
    """Assert `.gz` stored and non-`.gz` size equal actual pack/loose wire byte lengths."""
    checked = 0
    for sublabel, desc in descriptors:
        try:
            blobs = iter_descriptor_blobs(desc)
        except StoryPoolError as error:
            errors.append(f"{label} {sublabel}: invalid descriptor: {error}")
            continue
        for asset, size, stored in blobs:
            loc = mapping.get(asset) or _loose_wire_loc(story_root, asset)
            if loc is None and extra_fallback is not None and asset in extra_fallback:
                loc = extra_fallback[asset][0]
            if loc is None:
                # Unpacked loose-only assets may be intentionally absent on a metadata-only GHA
                # staging runner (served from server loose CAS). Pack entries and loose files
                # present locally are always checked against `stored` / `size` above/below.
                continue
            actual = loc[0]
            if asset.endswith(".gz") and stored is not None and actual != stored:
                errors.append(
                    f"{label} {sublabel}: {asset}: stored mismatch (manifest stored={stored}, actual wire bytes={actual})"
                )
            elif not asset.endswith(".gz") and size is not None and actual != size:
                errors.append(
                    f"{label} {sublabel}: {asset}: uncompressed asset size mismatch (manifest size={size}, actual wire bytes={actual})"
                )
            checked += 1
    return checked


def _check_models_for_map(
    label: str,
    media_map: Mapping[str, Any],
    story_root: Path,
    mapping: Mapping[str, WireLoc],
    items: Any,
    by_rel: dict[str, tuple[Path, PackHeader]],
    errors: list[str],
    *,
    disk_model_cache: dict[str, tuple[bytes, dict[str, Any]]] | None = None,
    inpack_model_cache: dict[tuple[str, str], bytes] | None = None,
) -> int:
    """Check referenced disk `models/<id>.json` descriptors + byte equality with model packs."""
    checked = 0
    raw_models = media_map.get("models")
    model_ids: list[str] = []
    if isinstance(raw_models, dict):
        model_ids = [m for m in sorted(raw_models) if isinstance(m, str) and MODEL_ID_RE.fullmatch(m)]
    elif isinstance(raw_models, list):
        model_ids = [m for m in sorted(raw_models) if isinstance(m, str) and MODEL_ID_RE.fullmatch(m)]

    model_items_by_id: dict[str, list[dict[str, Any]]] = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("kind") == "model" and isinstance(item.get("modelId"), str):
                model_items_by_id.setdefault(item["modelId"], []).append(item)

    all_model_ids = list(dict.fromkeys([*model_ids, *sorted(model_items_by_id.keys())]))
    for model_id in all_model_ids:
        manifest_rel = f"models/{model_id}.json"
        manifest_path = story_root / manifest_rel
        if disk_model_cache is not None and model_id in disk_model_cache:
            disk_bytes, mdoc = disk_model_cache[model_id]
        else:
            if not manifest_path.is_file() or manifest_path.is_symlink():
                errors.append(f"{label}: model manifest missing on disk: {manifest_rel}")
                continue
            try:
                disk_bytes = manifest_path.read_bytes()
                mdoc = json.loads(disk_bytes.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as error:
                errors.append(f"{label}: cannot read model manifest {manifest_rel}: {error}")
                continue
            if not isinstance(mdoc, dict) or not isinstance(mdoc.get("files"), dict):
                errors.append(f"{label}: invalid model manifest {manifest_rel} (expected files object)")
                continue
            if disk_model_cache is not None:
                disk_model_cache[model_id] = (disk_bytes, mdoc)
        checked += _check_wire_size_invariants(
            f"{manifest_rel}", [(str(k), v) for k, v in mdoc["files"].items()], story_root, mapping, errors
        )

        # Also verify every model pack in this map holding this manifest agrees byte-for-byte
        # with disk and that its in-pack descriptors match the pack wire lengths.
        for item in model_items_by_id.get(model_id, []):
            rel = item.get("path")
            if not isinstance(rel, str) or rel not in by_rel:
                errors.append(f"{label}: model pack {rel} for {model_id} missing locally")
                continue
            pack_path, header = by_rel[rel]
            pack_items = [item]
            pack_mapping = _wire_locs_from_pack_items(story_root, pack_items, by_rel)
            if manifest_rel in header.entries:
                cache_k = (rel, manifest_rel)
                if inpack_model_cache is not None and cache_k in inpack_model_cache:
                    in_pack = inpack_model_cache[cache_k]
                else:
                    in_pack = read_pack_entry(pack_path, manifest_rel, header)
                    if inpack_model_cache is not None:
                        inpack_model_cache[cache_k] = in_pack
                if in_pack != disk_bytes:
                    errors.append(
                        f"{label}: in-pack {manifest_rel} differs byte-for-byte from disk {manifest_rel} in {rel}"
                    )
                try:
                    pdoc = json.loads(in_pack.decode("utf-8"))
                    pfiles = pdoc.get("files") if isinstance(pdoc, dict) else None
                    if isinstance(pfiles, dict):
                        checked += _check_wire_size_invariants(
                            f"{rel}:{manifest_rel}",
                            [(str(k), v) for k, v in pfiles.items()],
                            story_root, {**mapping, **pack_mapping}, errors,
                        )
                except (UnicodeDecodeError, ValueError) as error:
                    errors.append(f"{label}: invalid in-pack JSON {manifest_rel} in {rel}: {error}")
    return checked


def verify_story_packs(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    check_bytes: bool = False,
    require_packs: bool = False,
    allow_pruned_loose: bool = False,
) -> dict[str, Any]:
    """Verify referenced packs, descriptor `stored`/`size` invariants, and model manifest parity.

    Invariants enforced for every checked story and every `meta/media-maps` copy:
      - `.gz` descriptors with `stored is not None` MUST have `stored == actual wire bytes`
        (pack slice length for pack-mapped assets, loose file size otherwise).
      - non-`.gz` descriptors with `size is not None` MUST have `size == actual wire bytes`.
      - `models/<id>.json` inside model packs MUST byte-for-byte equal disk `models/<id>.json`,
        and all model `files` descriptors must satisfy the same wire invariants.

    When `allow_pruned_loose=True`, loose `assets/<sha>` entries that were pruned from disk are
    verified directly inside the pack against their embedded CAS SHA-256; `models/*.json` must still
    exist on disk. Raises `PackError` listing errors if any check fails.
    """
    story_root = _resolve_story_pool_root(pool_dir)
    region_list = _parse_csv_list(regions) if regions is not None else None
    adv_set = _parse_adv_ids(adv_ids)
    paths = _discover_media_map_files(story_root, region_list, adv_set, source="preferred")
    if adv_set is not None:
        found_ids = {adv_id for (_reg, adv_id) in paths}
        if adv_set - found_ids:
            raise PackError(f"no media maps found for advIds: {sorted(adv_set - found_ids)}")

    errors: list[str] = []
    header_cache: dict[str, tuple[int, PackHeader]] = {}
    by_rel: dict[str, tuple[Path, PackHeader]] = {}
    disk_model_cache: dict[str, tuple[bytes, dict[str, Any]]] = {}
    inpack_model_cache: dict[tuple[str, str], bytes] = {}
    verified_files: set[str] = set()
    cas_verified_entries: set[tuple[str, str]] = set()
    entries_checked = 0
    descriptors_checked = 0
    stories_with_packs = 0

    def verify_items_for_map(media_map: Mapping[str, Any], label: str, *, full_check: bool) -> None:
        nonlocal entries_checked
        packs = media_map.get("packs") if isinstance(media_map, dict) else None
        local_items: list = []
        local_by_rel: dict[str, tuple[Path, PackHeader]] = dict(by_rel)
        local_model_keys: dict[str, set[str]] = {}
        if packs is not None:
            if not isinstance(packs, dict) or packs.get("version") != PACKS_MANIFEST_VERSION:
                raise PackError(f"{label}: packs.version must be 1")
            items = packs.get("items")
            if not isinstance(items, list) or len(items) > 256:
                raise PackError(f"{label}: packs.items must be a list of <= 256 items")
            local_items = items
            for item in items:
                sha = _validate_pack_item_manifest(item)
                rel_path = item["path"]
                pack_path = story_root / rel_path
                if full_check:
                    if sha not in header_cache:
                        verify_pack_file(pack_path, expected_size=item["size"], expected_sha256=sha)
                        header = parse_pack_header(pack_path)
                        header_cache[sha] = (item["size"], header)
                        verified_files.add(rel_path)
                    else:
                        _size, header = header_cache[sha]
                        if header.kind != item["kind"]:
                            raise PackError(f"pack kind mismatch for {rel_path}: header={header.kind} item={item['kind']}")
                        if not pack_path.is_file() or pack_path.stat().st_size != item["size"]:
                            raise PackError(f"pack missing or size mismatch: {rel_path}")
                else:
                    if sha in header_cache:
                        cached_size, header = header_cache[sha]
                        if cached_size != item["size"] or header.kind != item["kind"]:
                            raise PackError(f"pack size/kind mismatch for {rel_path}")
                    else:
                        if not pack_path.is_file() or pack_path.is_symlink() or pack_path.stat().st_size != item["size"]:
                            raise PackError(f"pack missing or size mismatch: {rel_path}")
                        header = parse_pack_header(pack_path, pack_size=item["size"])
                        if header.kind != item["kind"]:
                            raise PackError(f"pack kind mismatch for {rel_path}")
                        header_cache[sha] = (item["size"], header)
                local_by_rel[rel_path] = (pack_path, header)
                by_rel[rel_path] = (pack_path, header)

                for asset in item.get("provides") or []:
                    if asset not in header.entries:
                        raise PackError(f"provides key {asset} missing from {rel_path}")

                if item["kind"] == "model":
                    model_id = item["modelId"]
                    local_model_keys.setdefault(model_id, set()).update(header.entries.keys())

                if not full_check:
                    continue
                for key in sorted(header.entries.keys()):
                    span = header.entries[key]
                    src = story_root / key
                    if src.is_file() and not src.is_symlink():
                        if src.stat().st_size != span[1]:
                            raise PackError(f"source blob length mismatch for {key} in {rel_path}")
                        if check_bytes and not _compare_entry_bytes(pack_path, header.data_base, span, src):
                            raise PackError(f"byte mismatch for {key} in {rel_path} vs {src}")
                    elif allow_pruned_loose and key.startswith("assets/"):
                        cache_key = (sha, key)
                        if cache_key not in cas_verified_entries:
                            wire = read_pack_entry(pack_path, key, header)
                            _verify_cas_wire(key, wire)
                            cas_verified_entries.add(cache_key)
                    else:
                        raise PackError(f"source blob missing or length mismatch for {key} in {rel_path}")
                    entries_checked += 1

            for model_id, keys in local_model_keys.items():
                if f"models/{model_id}.json" not in keys:
                    raise PackError(f"model {model_id} packs never contain models/{model_id}.json")

        mapping = _wire_locs_from_pack_items(story_root, local_items, local_by_rel)
        map_errors: list[str] = []
        descriptors_checked_local = _check_wire_size_invariants(
            label, _iter_media_map_descriptors(media_map), story_root, mapping, map_errors
        )
        descriptors_checked_local += _check_models_for_map(
            label,
            media_map,
            story_root,
            mapping,
            local_items,
            local_by_rel,
            map_errors,
            disk_model_cache=disk_model_cache,
            inpack_model_cache=inpack_model_cache,
        )
        return descriptors_checked_local, map_errors

    for (reg, adv_id), path in sorted(paths.items()):
        label = f"{reg}/{adv_id}"
        try:
            media_map = _read_json_file(path)
        except PackError as error:
            errors.append(str(error))
            continue
        packs = media_map.get("packs") if isinstance(media_map, dict) else None
        if packs is None and require_packs:
            errors.append(f"{label}: media-map has no 'packs' field")
        if packs is not None:
            stories_with_packs += 1
        try:
            dc, map_errors = verify_items_for_map(media_map, label, full_check=True)
            descriptors_checked += dc
            errors.extend(map_errors)
        except (PackError, StoryPoolError) as error:
            errors.append(f"{label}: {error}")

    # Explicitly verify `meta/media-maps/` copies too when an internal copy shadowed them above.
    meta_paths = _discover_media_map_files(story_root, region_list, adv_set, source="meta")
    meta_checked = 0
    for (reg, adv_id), meta_path in sorted(meta_paths.items()):
        preferred = paths.get((reg, adv_id))
        if preferred is not None and preferred == meta_path:
            continue
        label = f"meta {reg}/{adv_id}"
        try:
            mdoc = _read_json_file(meta_path)
            if not isinstance(mdoc, dict):
                raise PackError(f"{label}: media map is not a JSON object")
            dc, map_errors = verify_items_for_map(mdoc, label, full_check=False)
            descriptors_checked += dc
            meta_checked += 1
            errors.extend(map_errors)
        except (PackError, StoryPoolError) as error:
            errors.append(f"{label}: {error}")

    if errors:
        raise PackError("story pack verification failed:\n" + "\n".join(errors[:50]))
    return {
        "ok": True,
        "mediaMapsChecked": len(paths),
        "metaMediaMapsChecked": meta_checked,
        "storiesWithPacks": stories_with_packs,
        "uniquePackFilesVerified": len(verified_files),
        "entryChecks": entries_checked,
        "descriptorsChecked": descriptors_checked,
        "prunedEntriesCasVerified": len(cas_verified_entries),
        "allowPrunedLoose": bool(allow_pruned_loose),
        "checkBytes": bool(check_bytes),
    }


def _collect_media_map_all_assets(
    story_root: Path,
    media_map: Mapping[str, Any],
    model_assets_cache: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    """Return `(all_referenced_assets, audio_logical_assets)` for one media map across all layers."""
    referenced: set[str] = set()
    audio_logical: set[str] = set()

    def add_desc(desc: Any, *, is_audio_key: bool = False) -> None:
        if not isinstance(desc, dict):
            return
        for asset, _s, _st in _safe_blobs(desc):
            if isinstance(asset, str) and ASSET_PATH_RE.fullmatch(asset):
                referenced.add(asset)
                if is_audio_key or is_audio_path(asset):
                    audio_logical.add(asset)

    base_templates = media_map.get("baseTemplates")
    if isinstance(base_templates, dict):
        add_desc(base_templates.get("sceneBase"))
        add_desc(base_templates.get("uiBase"))
        add_desc(media_map.get("episodeFile"))
        fonts = base_templates.get("fontsByLang")
        if isinstance(fonts, dict):
            for desc in fonts.values():
                add_desc(desc)
    stages = media_map.get("stages")
    if isinstance(stages, dict):
        for desc in stages.values():
            add_desc(desc)
    overlay = media_map.get("overlay")
    if isinstance(overlay, dict):
        add_desc(overlay.get("hostDoc"))
        for key in ("simpleUiByLang", "simpleFontsByLang"):
            mapping = overlay.get(key)
            if isinstance(mapping, dict):
                for desc in mapping.values():
                    add_desc(desc)
    for logical_key, desc in _common_media_files(media_map).items():
        add_desc(desc, is_audio_key=isinstance(logical_key, str) and logical_key.startswith("audio/"))

    lang_files_by_lang = media_map.get("languageFilesByLang")
    if isinstance(lang_files_by_lang, dict):
        for files_map in lang_files_by_lang.values():
            if isinstance(files_map, dict):
                for logical_key, desc in files_map.items():
                    add_desc(desc, is_audio_key=isinstance(logical_key, str) and logical_key.startswith("audio/"))

    prefabs = media_map.get("modelPrefabs")
    if isinstance(prefabs, dict):
        for prefab in prefabs.values():
            if isinstance(prefab, dict):
                add_desc(prefab.get("corePrefab"))

    models = media_map.get("models")
    if isinstance(models, dict):
        for model_id in models:
            if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
                continue
            cached = model_assets_cache.get(model_id)
            if cached is None:
                cached = set()
                mpath = story_root / "models" / f"{model_id}.json"
                if mpath.is_file() and not mpath.is_symlink():
                    try:
                        mm = _read_json_file(mpath)
                    except PackError:
                        mm = {}
                    files = mm.get("files") if isinstance(mm, dict) else None
                    if isinstance(files, dict):
                        for desc in files.values():
                            if isinstance(desc, dict):
                                for asset, _s, _st in _safe_blobs(desc):
                                    if isinstance(asset, str) and ASSET_PATH_RE.fullmatch(asset):
                                        cached.add(asset)
                model_assets_cache[model_id] = cached
            referenced.update(cached)
    return referenced, audio_logical


def prune_loose_packed_assets(
    pool_dir: str | Path,
    *,
    scope: str = "l2d",
    keep_audio: bool = True,
    verify_packs: bool = True,
    apply: bool = False,
    allow_unpacked_stories: bool = False,
    allow_remote_pack_manifests: bool = False,
    only_assets: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Safely prune loose `assets/*` blobs proven 100% covered by verified packs across ALL stories.

    Safety invariants:
      - NEVER touches `models/*.json`, `packs/`, `meta/`, `internal/`, or video blobs (`.webm`/`.mp4`).
      - Keeps all loose audio blobs when `keep_audio=True` (default).
      - Refuses to prune any blob that ANY media-map in the pool still needs as a loose file
        (`uncovered_anywhere = union(referenced(m) - covered_by_packs(m))`).
      - Only prunes a blob if at least one locally present, verified pack matching `scope` contains it
        with matching byte length. Dry-run by default (`apply=False`).
    """
    if scope not in ("l2d", "non-audio"):
        raise PackError(f"invalid prune scope: {scope!r} (expected 'l2d' or 'non-audio')")
    allowed_kinds = {"model"} if scope == "l2d" else set(VALID_PACK_KINDS)

    story_root = _resolve_story_pool_root(pool_dir)
    all_paths = _discover_media_map_files(story_root, None, None, source="preferred")
    if not all_paths:
        raise PackError(f"no media maps found in {story_root}")

    header_cache: dict[str, PackHeader] = {}
    model_assets_cache: dict[str, set[str]] = {}
    uncovered_anywhere: set[str] = set()
    audio_assets: set[str] = set()
    eligible_len: dict[str, int] = {}
    unpacked_stories: list[str] = []

    for (reg, adv_id), path in sorted(all_paths.items()):
        media_map = _read_json_file(path)
        if not isinstance(media_map, dict) or media_map.get("format") != MEDIA_MAP_FORMAT:
            raise PackError(f"invalid media-map {path}")
        referenced, story_audio = _collect_media_map_all_assets(story_root, media_map, model_assets_cache)
        audio_assets.update(story_audio)

        packs = media_map.get("packs")
        if not isinstance(packs, dict) or packs.get("version") != PACKS_MANIFEST_VERSION or not isinstance(packs.get("items"), list):
            unpacked_stories.append(f"{reg}/{adv_id}")
            uncovered_anywhere.update(referenced)
            continue

        covered_by_story: set[str] = set()
        for item in packs["items"]:
            sha = _validate_pack_item_manifest(item)
            rel_path = item["path"]
            pack_path = story_root / rel_path
            if pack_path.is_file() and not pack_path.is_symlink():
                header = header_cache.get(sha)
                if header is None:
                    if verify_packs:
                        header = verify_pack_file(pack_path, expected_size=item["size"], expected_sha256=sha)
                    else:
                        if pack_path.stat().st_size != item["size"]:
                            raise PackError(f"pack size mismatch: {rel_path}")
                        header = parse_pack_header(pack_path, pack_size=item["size"])
                    header_cache[sha] = header
                if header.kind != item["kind"]:
                    raise PackError(f"pack kind mismatch for {rel_path}: header={header.kind} item={item['kind']}")
                covered_by_story.update(k for k in header.entries if k.startswith("assets/"))
                if item["kind"] in allowed_kinds:
                    for key, span in header.entries.items():
                        if key.startswith("assets/"):
                            prev = eligible_len.get(key)
                            if prev is not None and prev != span[1]:
                                raise PackError(f"conflicting entry length for {key}: {prev} vs {span[1]}")
                            eligible_len[key] = span[1]
            elif allow_remote_pack_manifests:
                # GHA incremental staging: remote old packs aren't on runner disk; use verified provides
                # only to track coverage of other stories, never to authorize pruning without a local pack.
                covered_by_story.update(a for a in (item.get("provides") or []) if isinstance(a, str))
            else:
                raise PackError(f"referenced pack missing on disk for {reg}/{adv_id}: {rel_path}")

        uncovered_anywhere.update(referenced - covered_by_story)

    if unpacked_stories and not allow_unpacked_stories:
        raise PackError(
            f"refusing to prune while {len(unpacked_stories)} stories lack packs (e.g. {', '.join(unpacked_stories[:5])})"
        )

    asset_filter = set(only_assets) if only_assets is not None else None
    candidates: list[tuple[str, Path, int]] = []
    skipped_missing = 0
    size_mismatches: list[str] = []
    protected_audio = 0
    protected_uncovered = 0

    for asset in sorted(eligible_len):
        if asset_filter is not None and asset not in asset_filter:
            continue
        if is_video_asset(asset):
            continue
        if keep_audio and (is_audio_path(asset) or asset in audio_assets):
            protected_audio += 1
            continue
        if asset in uncovered_anywhere:
            protected_uncovered += 1
            continue
        fp = story_root / asset
        if not fp.is_file() or fp.is_symlink():
            skipped_missing += 1
            continue
        actual_size = fp.stat().st_size
        if actual_size != eligible_len[asset]:
            size_mismatches.append(f"{asset}: disk={actual_size} pack={eligible_len[asset]}")
            continue
        candidates.append((asset, fp, actual_size))

    if size_mismatches:
        raise PackError("loose file size mismatch against pack header:\n" + "\n".join(size_mismatches[:20]))

    deleted_files = 0
    deleted_bytes = 0
    if apply:
        for _asset, fp, sz in candidates:
            fp.unlink()
            deleted_files += 1
            deleted_bytes += sz

    return {
        "scope": scope,
        "apply": bool(apply),
        "keepAudio": bool(keep_audio),
        "mediaMapsScanned": len(all_paths),
        "unpackedStories": len(unpacked_stories),
        "verifiedPacks": len(header_cache),
        "protectedAudio": protected_audio,
        "protectedUncovered": protected_uncovered,
        "candidateFiles": len(candidates),
        "candidateBytes": sum(sz for _a, _fp, sz in candidates),
        "deletedFiles": deleted_files,
        "deletedBytes": deleted_bytes,
        "skippedMissing": skipped_missing,
    }


def _scan_local_pack_headers(
    story_root: Path,
) -> tuple[dict[str, tuple[Path, PackHeader]], dict[str, list[WireLoc]]]:
    """Linear header-only scan of local `packs/*.pack` (never reads pack bodies here)."""
    by_rel: dict[str, tuple[Path, PackHeader]] = {}
    global_locs: dict[str, list[WireLoc]] = {}
    packs_dir = story_root / "packs"
    if packs_dir.is_dir():
        for pack_file in sorted(packs_dir.glob("*.pack")):
            if not pack_file.is_file() or pack_file.is_symlink():
                continue
            rel = f"packs/{pack_file.name}"
            if not PACK_PATH_RE.fullmatch(rel):
                continue
            header = parse_pack_header(pack_file)
            by_rel[rel] = (pack_file, header)
            for key, span in header.entries.items():
                global_locs.setdefault(key, []).append((span[1], pack_file, header))
    return by_rel, global_locs


def _model_expected_wire_hints(mdoc: Mapping[str, Any]) -> dict[str, int]:
    hints: dict[str, int] = {}
    files = mdoc.get("files") if isinstance(mdoc.get("files"), dict) else {}
    for desc in files.values():
        for asset, size, stored in _safe_blobs(desc):
            expected = stored if (asset.endswith(".gz") and stored is not None) else size
            if expected is not None:
                hints[asset] = expected
    return hints


def repair_stored_lengths(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = None,
    apply: bool = False,
    sync_meta: bool = False,
    check_gzip: bool = True,
) -> dict[str, Any]:
    """Idempotently repair `.gz` `stored` drift between descriptors and canonical pack/loose wires.

    Dry-run by default (`apply=False`): performs the full analysis and CAS/uncompressed-size
    verification without writing models, media maps, or `.pack` files. With `apply=True`:
      1. Rebuilds ONLY model pack files whose in-pack manifest or asset spans diverge, sourcing
         unchanged model blobs from existing `.pack` slices (works with pruned loose assets).
         New immutable packs are written atomically (0644); superseded old packs are kept on disk.
      2. Atomically rewrites changed `models/<id>.json` (0644) with canonical `stored` values.
      3. Updates `internal`/`meta` `media-maps` descriptors and `packs.items` references to the
         rebuilt model packs (deterministic path/size/sha256/provides). `sync_meta=True` also
         mirrors repaired internal media maps to `meta/media-maps/`.

    `regions=None` (default) repairs ALL regions; pass `"tw,jp"` or an iterable to restrict.
    `missingAssets` in the summary is a count (with `missingAssetPaths` listing the paths).
    Summary counts (`modelsRepaired`, `descriptorsRepaired`, `modelPacksRebuilt`) describe the
    detected repairs in both dry-run and apply modes; `applied` tells whether writes happened.
    """
    story_root = _resolve_story_pool_root(pool_dir)
    if regions is None or (isinstance(regions, str) and regions.strip().lower() in ("", "all", "*")):
        region_filter: set[str] | None = None
    else:
        region_list = [validate_region(r) for r in _parse_csv_list(regions)]
        region_filter = set(region_list) if region_list else None

    by_rel, global_locs = _scan_local_pack_headers(story_root)

    # Load every media map (all regions) so a model pack shared across regions is never left
    # pointing at stale in-pack manifest bytes after its disk model manifest is repaired.
    all_records: list[dict[str, Any]] = []
    for sub in ("internal", "meta"):
        for reg, adv_id, mpath in _iter_map_paths(story_root, sub, None, None):
            doc = _read_json_file(mpath)
            if not isinstance(doc, dict):
                raise PackError(f"media map is not a JSON object: {mpath}")
            all_records.append({"sub": sub, "reg": reg, "adv_id": adv_id, "path": mpath, "doc": doc})

    pack_ref_counts: Counter[str] = Counter()
    model_pack_map: dict[str, dict[str, tuple[Path, PackHeader]]] = {}
    for rec in all_records:
        packs = rec["doc"].get("packs")
        items = packs.get("items") if isinstance(packs, dict) and isinstance(packs.get("items"), list) else []
        for item in items:
            if not isinstance(item, dict) or item.get("kind") != "model":
                continue
            mid = item.get("modelId")
            rel = item.get("path")
            if not isinstance(mid, str) or not isinstance(rel, str):
                continue
            pack_ref_counts[rel] += 1
            if rel in by_rel:
                model_pack_map.setdefault(mid, {})[rel] = by_rel[rel]

    model_files: dict[str, Path] = {}
    models_dir = story_root / "models"
    if models_dir.is_dir():
        for mp in sorted(models_dir.glob("*.json")):
            if mp.is_file() and not mp.is_symlink() and MODEL_ID_RE.fullmatch(mp.stem):
                model_files[mp.stem] = mp

    models_scanned = 0
    models_repaired = 0
    model_info: dict[str, dict[str, Any]] = {}
    canon_loc_by_model: dict[str, dict[str, WireLoc]] = {}
    verified_gzip_assets: set[str] = set()
    missing_assets: set[str] = set()

    def verify_changed_gzip(changed: Mapping[str, int | None], locs: Mapping[str, WireLoc]) -> None:
        if not check_gzip:
            return
        for asset, size in changed.items():
            if asset in verified_gzip_assets or asset not in locs:
                continue
            wire = _read_wire_at_loc(story_root, asset, locs[asset])
            _deep_verify_cas_wire(asset, size, wire)
            verified_gzip_assets.add(asset)

    for mid, mpath in sorted(model_files.items()):
        orig_bytes = mpath.read_bytes()
        mdoc = json.loads(orig_bytes.decode("utf-8"))
        if not isinstance(mdoc, dict) or not isinstance(mdoc.get("files"), dict):
            raise PackError(f"model manifest {mpath} must be an object with a files object")
        models_scanned += 1

        # Canonical source priority per asset: most-referenced existing model pack slices for
        # this model, then canonical loose pool blob, then any local pack slice of the asset.
        pack_rels = sorted(
            model_pack_map.get(mid, {}).keys(),
            key=lambda r: (-pack_ref_counts.get(r, 0), r),
        )
        model_assets: set[str] = {
            asset for desc in mdoc["files"].values() if isinstance(desc, dict)
            for asset, _s, _st in _safe_blobs(desc)
        }
        for r in pack_rels:
            hdr = by_rel[r][1]
            model_assets.update(k for k in hdr.entries if k.startswith("assets/"))

        locs: dict[str, WireLoc] = {}
        for asset in sorted(model_assets):
            chosen: WireLoc | None = None
            for r in pack_rels:
                _pp, hdr = by_rel[r]
                if asset in hdr.entries:
                    chosen = (hdr.entries[asset][1], _pp, hdr)
                    break
            if chosen is None:
                chosen = _loose_wire_loc(story_root, asset)
            if chosen is None and asset in global_locs and global_locs[asset]:
                chosen = global_locs[asset][0]
            if chosen is not None:
                locs[asset] = chosen

        fdescs = [(str(k), v) for k, v in mdoc["files"].items() if isinstance(v, dict)]
        for asset, _size, _st in [b for _l, d in fdescs for b in _safe_blobs(d)]:
            if asset not in locs:
                missing_assets.add(asset)
        wire_sizes = {a: loc[0] for a, loc in locs.items()}
        mc, m_changed_assets, _mblobs = _reconcile_descs_collect(fdescs, wire_sizes, fill_missing=True)
        verify_changed_gzip(m_changed_assets, locs)
        new_mbytes = _compact_json_bytes(mdoc) if mc else orig_bytes
        if mc:
            models_repaired += 1
        model_info[mid] = {
            "path": mpath,
            "orig_bytes": orig_bytes,
            "bytes": new_mbytes,
            "desc_changed": bool(mc),
            "wire_hints": _model_expected_wire_hints(mdoc),
        }
        canon_loc_by_model[mid] = locs

    # Determine exactly which existing model pack files need rebuilding.
    packs_to_rebuild: dict[str, str] = {}  # old_rel -> model_id
    for mid, rel_map in sorted(model_pack_map.items()):
        if mid not in model_info:
            continue
        hints = model_info[mid]["wire_hints"]
        manifest_rel = f"models/{mid}.json"
        for rel in sorted(rel_map):
            old_path, old_header = by_rel[rel]
            rebuild = False
            if manifest_rel in old_header.entries:
                in_pack = read_pack_entry(old_path, manifest_rel, old_header)
                if in_pack != model_info[mid]["bytes"]:
                    rebuild = True
            if not rebuild:
                for key, span in old_header.entries.items():
                    if key.startswith("assets/") and key in hints and span[1] != hints[key]:
                        rebuild = True
                        break
            if rebuild:
                packs_to_rebuild[rel] = mid

    model_pack_replacement: dict[str, dict[str, Any]] = {}
    model_byte_overrides: dict[str, WireLoc] = {}
    superseded_paths: dict[str, int] = {}
    model_packs_rebuilt = 0

    for old_rel, mid in sorted(packs_to_rebuild.items()):
        old_path, old_header = by_rel[old_rel]
        info = model_info[mid]
        locs = canon_loc_by_model[mid]
        new_sources: dict[str, PackSource] = {}
        for key in old_header.entries:
            if key.startswith("models/"):
                new_sources[key] = info["bytes"]
            elif key in locs:
                new_sources[key] = _read_wire_at_loc(story_root, key, locs[key])
            else:
                new_sources[key] = read_pack_entry(old_path, key, old_header)

        preview_bytes = write_pack_bytes(new_sources, old_header.kind)
        new_sha = hashlib.sha256(preview_bytes).hexdigest()
        new_rel = f"packs/{new_sha}.pack"
        preview_header = parse_pack_header(preview_bytes)
        result = PackResult(
            kind=old_header.kind,
            path=new_rel,
            abs_path=story_root / new_rel,
            size=len(preview_bytes),
            sha256=new_sha,
            entries={k: list(v) for k, v in preview_header.entries.items()},
        )
        if apply:
            written = write_pack_file(new_sources, old_header.kind, story_root / "packs")
            if written.path != new_rel or written.size != result.size:
                raise PackError(f"deterministic pack preview mismatch for {old_rel}: {written.path} vs {new_rel}")
            by_rel[new_rel] = (written.abs_path, parse_pack_header(written.abs_path))
        else:
            # Keep preview header available for dry-run mapping; override read locations below.
            by_rel[new_rel] = (result.abs_path, preview_header)

        model_item = _make_pack_item(result, model_id=mid, include_provides=True)
        model_pack_replacement[old_rel] = model_item
        for key, loc in locs.items():
            if key in result.entries:
                model_byte_overrides[key] = loc
        if new_rel != old_rel:
            model_packs_rebuilt += 1
            old_size = old_path.stat().st_size
            superseded_paths[old_rel] = old_size

    # Update media maps (descriptor repair for selected regions; model pack item replacement
    # wherever rebuilt model packs are referenced, across all regions for global consistency).
    media_maps_scanned = 0
    repaired_story_keys: set[tuple[str, int]] = set()
    media_map_files_planned = 0
    model_desc_counts: dict[str, int] = {}

    # Recompute exact per-model descriptor counts cleanly from canonical wire sizes.
    for mid, info in model_info.items():
        if not info["desc_changed"]:
            model_desc_counts[mid] = 0
            continue
        fresh = json.loads(info["orig_bytes"].decode("utf-8"))
        locs = canon_loc_by_model[mid]
        c, _a, _b = _reconcile_descs_collect(
            [(str(k), v) for k, v in fresh["files"].items() if isinstance(v, dict)],
            {a: loc[0] for a, loc in locs.items()},
            fill_missing=True,
        )
        model_desc_counts[mid] = c
    descriptors_repaired = sum(model_desc_counts.values())

    writes: list[tuple[Path, bytes]] = []
    for rec in all_records:
        is_selected = region_filter is None or rec["reg"] in region_filter
        doc = rec["doc"]
        packs = doc.get("packs") if isinstance(doc.get("packs"), dict) else None
        old_items = packs.get("items") if isinstance(packs, dict) and isinstance(packs.get("items"), list) else None
        new_items = None
        items_changed = False
        if old_items is not None:
            replaced_items: list[Any] = []
            seen_replacements: set[str] = set()
            for item in old_items:
                if isinstance(item, dict) and item.get("kind") == "model" and item.get("path") in model_pack_replacement:
                    repl = model_pack_replacement[item["path"]]
                    marker = json.dumps(repl, sort_keys=True, separators=(",", ":"))
                    if marker not in seen_replacements:
                        seen_replacements.add(marker)
                        replaced_items.append(repl)
                else:
                    replaced_items.append(item)
            new_items = _sorted_pack_items(replaced_items) if replaced_items != old_items else old_items
            items_changed = new_items != old_items

        if not is_selected and not items_changed:
            continue
        if is_selected:
            media_maps_scanned += 1

        new_doc = copy.deepcopy(doc)
        if new_items is not None and isinstance(new_doc.get("packs"), dict):
            new_doc["packs"]["items"] = new_items

        desc_changed = 0
        if is_selected:
            mapping = _wire_locs_from_pack_items(
                story_root, new_items or [], by_rel, byte_loc_overrides=model_byte_overrides
            )
            loc_map: dict[str, WireLoc] = {}
            for _label, desc in _iter_media_map_descriptors(new_doc):
                for asset, _s, _st in _safe_blobs(desc):
                    loc = mapping.get(asset) or _loose_wire_loc(story_root, asset)
                    if loc is None and global_locs.get(asset):
                        loc = global_locs[asset][0]
                    if loc is not None:
                        loc_map[asset] = loc
                    else:
                        missing_assets.add(asset)
            wire_sizes = {a: loc[0] for a, loc in loc_map.items()}
            dc, d_assets, _db = _reconcile_descs_collect(
                _iter_media_map_descriptors(new_doc), wire_sizes, fill_missing=True
            )
            verify_changed_gzip(d_assets, loc_map)
            desc_changed = dc
            descriptors_repaired += dc

        serialized = _compact_json_bytes(new_doc)
        try:
            on_disk = rec["path"].read_bytes()
        except OSError:
            on_disk = b""
        if serialized != on_disk:
            media_map_files_planned += 1
            writes.append((rec["path"], serialized))
            if is_selected:
                repaired_story_keys.add((rec["reg"], rec["adv_id"]))

    # Optional explicit mirror of repaired internal maps to public meta (selected regions only).
    if sync_meta:
        write_map = dict(writes)
        for rec in all_records:
            if rec["sub"] != "internal" or (region_filter is not None and rec["reg"] not in region_filter):
                continue
            internal_bytes = write_map.get(rec["path"])
            if internal_bytes is None:
                internal_bytes = rec["path"].read_bytes()
            meta_target = story_root / "meta" / "media-maps" / rec["reg"] / f"{rec['adv_id']}.json"
            existing_meta = meta_target.read_bytes() if meta_target.is_file() else None
            if existing_meta != internal_bytes and meta_target not in write_map:
                write_map[meta_target] = internal_bytes
                repaired_story_keys.add((rec["reg"], rec["adv_id"]))
        writes = [(wp, write_map[wp]) for wp in sorted(write_map, key=str)]

    # Deduplicate any target paths so each file is written at most once.
    dedup_writes = {wp: wb for wp, wb in writes}
    writes = [(wp, dedup_writes[wp]) for wp in sorted(dedup_writes, key=str)]
    media_map_files_planned = len(writes)
    media_map_files_written = 0

    if apply:
        # Immutable new packs were already written above. Publish model manifests before media
        # maps so media maps never point at a new pack while loose manifests are still old.
        for mid, info in sorted(model_info.items()):
            if info["bytes"] != info["orig_bytes"]:
                atomic_write_bytes(info["path"], info["bytes"])
        for wp, wb in writes:
            atomic_write_bytes(wp, wb)
        media_map_files_written = len(writes)

    post_verify: dict[str, Any] | None = None
    if apply and not missing_assets:
        post_verify = verify_story_packs(
            pool_dir,
            regions=sorted(region_filter) if region_filter is not None else None,
            allow_pruned_loose=True,
        )

    superseded_sorted = sorted(superseded_paths.items())
    summary: dict[str, Any] = {
        "applied": bool(apply),
        "syncMeta": bool(sync_meta),
        "checkGzip": bool(check_gzip),
        "regions": sorted(region_filter) if region_filter is not None else "all",
        "modelsScanned": models_scanned,
        "modelsRepaired": models_repaired,
        "mediaMapsScanned": media_maps_scanned,
        "mediaMapsRepaired": len(repaired_story_keys),
        "mediaMapFilesPlanned": media_map_files_planned,
        "mediaMapFilesWritten": media_map_files_written,
        "descriptorsRepaired": descriptors_repaired,
        "modelPacksRebuilt": model_packs_rebuilt,
        "missingAssets": len(missing_assets),
        "missingAssetPaths": sorted(missing_assets),
        "gzipAssetsVerified": len(verified_gzip_assets),
        "oldSupersededPackFiles": len(superseded_sorted),
        "oldSupersededPackBytes": sum(size for _rel, size in superseded_sorted),
        "supersededPackPaths": [rel for rel, _size in superseded_sorted],
        "verified": post_verify is not None and bool(post_verify.get("ok")),
    }
    if post_verify is not None:
        summary["verifySummary"] = post_verify
    return summary


def _language_file_wire_locs(
    story_root: Path,
    needed_assets: set[str],
    packs_items: Any,
    by_rel_cache: dict[str, tuple[Path, PackHeader]],
) -> dict[str, WireLoc]:
    """Locate canonical wire bytes for `languageFilesByLang` assets without scanning all packs.

    Only packs listed in THIS story's `packs.items` whose JSON `provides` intersects `needed_assets`
    (plus model packs when an asset is absent loose) have their header opened. Loose `assets/*`
    blobs cover everything not mapped to a locally present pack.
    """
    locs: dict[str, WireLoc] = {}
    best_prio: dict[str, int] = {}
    missing_loose = {
        a for a in needed_assets if _loose_wire_loc(story_root, a) is None
    }
    if isinstance(packs_items, list):
        for item in packs_items:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            prio = _PACK_FETCH_PRIORITY.get(kind)
            rel = item.get("path")
            if prio is None or not isinstance(rel, str) or not PACK_PATH_RE.fullmatch(rel):
                continue
            if not missing_loose and kind != "model":
                # Everything exists loose; only override loose size when a non-model pack
                # explicitly advertises the asset via `provides`.
                provides = item.get("provides")
                if not (isinstance(provides, list) and any(k in needed_assets for k in provides)):
                    continue
            pack_path = story_root / rel
            if pack_path.is_symlink() or not pack_path.is_file():
                continue
            if rel not in by_rel_cache:
                try:
                    by_rel_cache[rel] = (pack_path, parse_pack_header(pack_path))
                except PackError:
                    continue
            _pp, header = by_rel_cache[rel]
            keys = [k for k in header.entries if k in needed_assets] if kind == "model" else [
                k for k in (item.get("provides") or []) if isinstance(k, str) and k in needed_assets and k in header.entries
            ]
            for key in keys:
                prev_prio = best_prio.get(key)
                if prev_prio is None or prio >= prev_prio:
                    locs[key] = (header.entries[key][1], pack_path, header)
                    best_prio[key] = prio

    for asset in needed_assets:
        if asset not in locs:
            loose = _loose_wire_loc(story_root, asset)
            if loose is not None:
                locs[asset] = loose
    return locs


def backfill_language_files(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    apply: bool = False,
    sync_meta: bool = False,
    check_gzip: bool = True,
) -> dict[str, Any]:
    """Restore `languageFilesByLang` in media maps from thin manifests without rebuilding `.pack` files.

    Idempotent and dry-run by default (`apply=False`). Reads `internal/manifests/<region>/<advId>.json`,
    extracts non-dynamic per-language descriptors with the exact `story_assembly` filter, reconciles
    `.gz` `stored` (and non-`.gz` `size`) against canonical in-pack / loose wire sizes, and deep-verifies
    CAS SHA-256 + uncompressed `size` for every descriptor whose metadata changed. Existing `packs`
    objects are never modified and no `.pack` file is created, rebuilt, or deleted. Writes are atomic
    (`0644` via `atomic_write_bytes`), with optional mirroring to `meta/media-maps/` when `sync_meta=True`.
    """
    story_root = _resolve_story_pool_root(pool_dir)
    if regions is None:
        region_list: list[str] | None = None
    else:
        region_list = [validate_region(r) for r in _parse_csv_list(regions)] or None
    adv_set = _parse_adv_ids(adv_ids)

    # Enumerate media maps under internal/media-maps for the selected regions.
    map_paths = _discover_media_map_files(story_root, region_list, adv_set, source="internal")
    by_rel_cache: dict[str, tuple[Path, PackHeader]] = {}
    pending_writes: dict[Path, bytes] = {}
    verified_wire_assets: set[str] = set()
    missing_assets: set[str] = set()

    media_maps_scanned = 0
    media_maps_updated = 0
    missing_manifests = 0
    language_files_restored = 0
    descriptors_reconciled = 0

    for (reg, adv_id), mm_path in sorted(map_paths.items()):
        manifest_path = story_root / "internal" / "manifests" / reg / f"{adv_id}.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            fallback = story_root / "meta" / "manifests" / reg / f"{adv_id}.json"
            if fallback.is_file() and not fallback.is_symlink():
                manifest_path = fallback
            else:
                missing_manifests += 1
                continue

        media_map = _read_json_file(mm_path)
        if not isinstance(media_map, dict) or media_map.get("format") != MEDIA_MAP_FORMAT:
            raise PackError(f"invalid media map: {mm_path}")
        manifest = _read_json_file(manifest_path)
        if not isinstance(manifest, dict):
            raise PackError(f"thin manifest must be an object: {manifest_path}")
        media_maps_scanned += 1

        groups = manifest.get("languages") if isinstance(manifest.get("languages"), dict) else {}
        lang_files = {
            lang: group["files"]
            for lang, group in groups.items()
            if isinstance(group, dict) and isinstance(group.get("files"), dict)
        }
        try:
            extracted = extract_language_files_by_lang(lang_files, media_map.get("commonMediaFiles"))
        except StoryPoolError as error:
            raise PackError(f"{reg}/{adv_id}: cannot extract language files: {error}") from error

        new_doc = copy.deepcopy(media_map)
        if extracted:
            new_doc["languageFilesByLang"] = extracted
        else:
            new_doc.pop("languageFilesByLang", None)

        lang_section = new_doc.get("languageFilesByLang") or {}
        pairs: list[tuple[str, dict[str, Any]]] = [
            (f"languageFilesByLang.{lang}.{key}", desc)
            for lang in sorted(lang_section)
            for key, desc in sorted(lang_section[lang].items())
            if isinstance(desc, dict)
        ]
        needed_assets: set[str] = {
            asset for _label, desc in pairs for asset, _s, _st in _safe_blobs(desc)
        }
        packs = media_map.get("packs") if isinstance(media_map.get("packs"), dict) else {}
        locs = _language_file_wire_locs(story_root, needed_assets, packs.get("items"), by_rel_cache)
        for asset in needed_assets:
            if asset not in locs:
                missing_assets.add(asset)
        wire_sizes = {asset: loc[0] for asset, loc in locs.items()}

        before_snap = copy.deepcopy(pairs)
        dc, _changed_assets, _changed_blobs = _reconcile_descs_collect(pairs, wire_sizes, fill_missing=True)
        # Also align non-`.gz` `size` if drifted from verified wire length so verify_story_packs passes.
        for _label, desc in pairs:
            for asset, size, _st in iter_descriptor_blobs(desc):
                if not asset.endswith(".gz") and size is not None and asset in wire_sizes and size != wire_sizes[asset]:
                    if "asset" in desc:
                        desc["size"] = wire_sizes[asset]
                    else:
                        for part in desc.get("parts") or []:
                            if isinstance(part, list) and len(part) >= 3 and part[1] == asset and part[2] != wire_sizes[asset]:
                                part[2] = wire_sizes[asset]
                    dc += 1
                    break

        if dc:
            descriptors_reconciled += dc
            changed_assets = set()
            for (_, d0), (_, d1) in zip(before_snap, pairs):
                if d0 != d1:
                    b0 = iter_descriptor_blobs(d0)
                    b1 = iter_descriptor_blobs(d1)
                    for (a0, s0, st0), (a1, s1, st1) in zip(b0, b1):
                        if (a0, s0, st0) != (a1, s1, st1) or len(b0) != len(b1):
                            changed_assets.add(a1)
            if check_gzip:
                for asset in sorted(changed_assets):
                    if asset in verified_wire_assets or asset not in locs:
                        continue
                    wire = _read_wire_at_loc(story_root, asset, locs[asset])
                    size_hint = next(
                        (sz for _lbl, d in pairs for a, sz, _st in iter_descriptor_blobs(d) if a == asset and sz is not None),
                        None,
                    )
                    try:
                        _deep_verify_cas_wire(asset, size_hint, wire)
                    except PackError as error:
                        raise PackError(f"{reg}/{adv_id}: {error}") from error
                    verified_wire_assets.add(asset)

        serialized = _compact_json_bytes(new_doc)
        internal_bytes = serialized if new_doc != media_map else mm_path.read_bytes()
        if new_doc != media_map:
            media_maps_updated += 1
            language_files_restored += sum(len(files) for files in lang_section.values())
            pending_writes[mm_path] = internal_bytes
        if sync_meta:
            meta_target = story_root / "meta" / "media-maps" / reg / f"{adv_id}.json"
            existing_meta = meta_target.read_bytes() if meta_target.is_file() and not meta_target.is_symlink() else None
            if existing_meta != internal_bytes:
                pending_writes[meta_target] = internal_bytes

    media_map_files_written = 0
    if apply:
        for target in sorted(pending_writes, key=str):
            atomic_write_bytes(target, pending_writes[target])
            media_map_files_written += 1

    return {
        "applied": bool(apply),
        "syncMeta": bool(sync_meta),
        "checkGzip": bool(check_gzip),
        "regions": region_list if region_list is not None else "all",
        "mediaMapsScanned": media_maps_scanned,
        "mediaMapsUpdated": media_maps_updated,
        "mediaMapFilesPlanned": len(pending_writes),
        "mediaMapFilesWritten": media_map_files_written,
        "languageFilesRestored": language_files_restored,
        "descriptorsReconciled": descriptors_reconciled,
        "wireAssetsVerified": len(verified_wire_assets),
        "missingAssets": len(missing_assets),
        "missingAssetPaths": sorted(missing_assets),
        "missingManifests": missing_manifests,
    }


def backfill_episode_files(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    apply: bool = False,
    sync_meta: bool = False,
    check_gzip: bool = True,
) -> dict[str, Any]:
    """Restore frozen Stage 1 `episodeFile` descriptors into media maps without rebuilding `.pack` files.

    Idempotent and dry-run by default. The frozen `episode.json` text table is the exact snapshot subsetted into
    `fontsByLang`, unlike mutable `releaseRoot` script tables. Existing `packs` objects are never modified.
    """
    story_root = _resolve_story_pool_root(pool_dir)
    region_list = [validate_region(r) for r in _parse_csv_list(regions)] or None if regions is not None else None
    adv_set = _parse_adv_ids(adv_ids)
    map_paths = _discover_media_map_files(story_root, region_list, adv_set, source="internal")
    by_rel_cache: dict[str, tuple[Path, PackHeader]] = {}
    pending_writes: dict[Path, bytes] = {}
    verified_wire_assets: set[str] = set()
    missing_assets: set[str] = set()
    media_maps_scanned = 0
    media_maps_updated = 0
    missing_manifests = 0

    for (reg, adv_id), mm_path in sorted(map_paths.items()):
        manifest_path = story_root / "internal" / "manifests" / reg / f"{adv_id}.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            fallback = story_root / "meta" / "manifests" / reg / f"{adv_id}.json"
            if fallback.is_file() and not fallback.is_symlink():
                manifest_path = fallback
            else:
                missing_manifests += 1
                continue
        media_map = _read_json_file(mm_path)
        if not isinstance(media_map, dict) or media_map.get("format") != MEDIA_MAP_FORMAT:
            raise PackError(f"invalid media map: {mm_path}")
        manifest = _read_json_file(manifest_path)
        files = manifest.get("files") if isinstance(manifest, dict) and isinstance(manifest.get("files"), dict) else {}
        ep_desc = files.get("episode.json")
        if not isinstance(ep_desc, dict) or ("asset" not in ep_desc and "parts" not in ep_desc):
            missing_manifests += 1
            continue
        media_maps_scanned += 1

        clean_desc = copy.deepcopy(ep_desc)
        pairs = [("episodeFile", clean_desc)]
        needed_assets = {asset for _lbl, d in pairs for asset, _s, _st in _safe_blobs(d)}
        packs = media_map.get("packs") if isinstance(media_map.get("packs"), dict) else {}
        locs = _language_file_wire_locs(story_root, needed_assets, packs.get("items"), by_rel_cache)
        story_missing = needed_assets - set(locs)
        for asset in story_missing:
            missing_assets.add(asset)
        if story_missing:
            continue

        wire_sizes = {asset: locs[asset][0] for asset in needed_assets}
        _reconcile_descs_collect(pairs, wire_sizes, fill_missing=True)
        if check_gzip:
            part_values: dict[str, Any] = {}
            for asset in sorted(needed_assets):
                wire = _read_wire_at_loc(story_root, asset, locs[asset])
                size_hint = next((sz for a, sz, _st in iter_descriptor_blobs(clean_desc) if a == asset and sz is not None), None)
                try:
                    if asset not in verified_wire_assets:
                        _deep_verify_cas_wire(asset, size_hint, wire)
                        verified_wire_assets.add(asset)
                    decoded = gzip.decompress(wire) if wire[:2] == b"\x1f\x8b" else wire
                    value = json.loads(decoded.decode("utf-8"))
                    if "asset" not in clean_desc:
                        part_key = next(str(part[0]) for part in clean_desc.get("parts") or [] if len(part) >= 2 and part[1] == asset)
                        part_values[part_key] = value
                    else:
                        part_values["__root__"] = value
                except (PackError, ValueError, OSError) as error:
                    raise PackError(f"{reg}/{adv_id}: episode.json verification failed: {error}") from error
            assembled = part_values.get("__root__") if "asset" in clean_desc else part_values
            if not isinstance(assembled, dict):
                raise PackError(f"{reg}/{adv_id}: reassembled episode.json root is not an object")

        new_doc = media_map if media_map.get("episodeFile") == clean_desc else {**media_map, "episodeFile": clean_desc}
        serialized = _compact_json_bytes(new_doc)
        internal_bytes = serialized if new_doc != media_map else mm_path.read_bytes()
        if new_doc != media_map:
            media_maps_updated += 1
            pending_writes[mm_path] = internal_bytes
        if sync_meta:
            meta_target = story_root / "meta" / "media-maps" / reg / f"{adv_id}.json"
            existing_meta = meta_target.read_bytes() if meta_target.is_file() and not meta_target.is_symlink() else None
            if existing_meta != internal_bytes:
                pending_writes[meta_target] = internal_bytes

    media_map_files_written = 0
    if apply:
        for target in sorted(pending_writes, key=str):
            atomic_write_bytes(target, pending_writes[target])
            media_map_files_written += 1

    return {
        "applied": bool(apply),
        "syncMeta": bool(sync_meta),
        "checkGzip": bool(check_gzip),
        "regions": region_list if region_list is not None else "all",
        "mediaMapsScanned": media_maps_scanned,
        "mediaMapsUpdated": media_maps_updated,
        "mediaMapFilesPlanned": len(pending_writes),
        "mediaMapFilesWritten": media_map_files_written,
        "wireAssetsVerified": len(verified_wire_assets),
        "missingAssets": len(missing_assets),
        "missingAssetPaths": sorted(missing_assets)[:20],
        "missingManifests": missing_manifests,
    }


def strip_story_packs(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    sync_meta: bool = False,
) -> dict[str, Any]:
    """Remove `packs` from selected media maps (internal + public meta) without deleting pack files."""
    story_root = _resolve_story_pool_root(pool_dir)
    region_list = _parse_csv_list(regions) if regions is not None else None
    adv_set = _parse_adv_ids(adv_ids)
    paths = _discover_media_map_files(story_root, region_list, adv_set, source="preferred")
    updated_internal = 0
    updated_meta = 0
    for (reg, adv_id) in sorted(paths):
        internal_path = story_root / "internal" / "media-maps" / reg / f"{adv_id}.json"
        meta_path = story_root / "meta" / "media-maps" / reg / f"{adv_id}.json"
        for target, is_meta in ((internal_path, False), (meta_path, True)):
            if not target.is_file() or target.is_symlink():
                continue
            doc = _read_json_file(target)
            if isinstance(doc, dict) and "packs" in doc:
                clean = {key: value for key, value in doc.items() if key != "packs"}
                atomic_write_json(target, clean)
                if is_meta:
                    updated_meta += 1
                else:
                    updated_internal += 1
    # Also strip meta-only maps not mirrored in internal if sync_meta requested a broader sync.
    if sync_meta:
        meta_only = _discover_media_map_files(story_root, region_list, adv_set, source="meta")
        for (reg, adv_id), meta_path in sorted(meta_only.items()):
            doc = _read_json_file(meta_path)
            if isinstance(doc, dict) and "packs" in doc:
                clean = {key: value for key, value in doc.items() if key != "packs"}
                atomic_write_json(meta_path, clean)
                updated_meta += 1
    return {"strippedInternal": updated_internal, "strippedMeta": updated_meta, "deletedPacks": 0}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MNPK/1 offline static story pre-packing (Scheme Q).")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pool-dir", required=True, type=Path, help="Pool root containing story-pool/")
    common.add_argument("--regions", default="tw,jp", help="Comma-separated regions (default: tw,jp)")
    common.add_argument("--adv-id", action="append", default=None,
                        help="Restrict rollout to specific advIds (repeatable or comma-separated)")

    backfill = sub.add_parser("backfill", parents=[common], help="Build 4-layer packs and update media maps")
    backfill.add_argument("--only", default=None, help="Comma-separated subset of template,model,story,shared")
    backfill.add_argument("--sync-meta", action="store_true", help="Also update public meta/media-maps/")
    backfill.add_argument("--max-pack-bytes", type=int, default=None, help="Override hard pack byte limit")
    backfill.add_argument("--public-pool-base", default=None, help="Public pool base URL for missing shared blobs")

    repair = sub.add_parser("repair-stored", help="Repair .gz descriptor stored lengths against canonical pack/loose wire bytes")
    repair.add_argument("--pool-dir", required=True, type=Path, help="Pool root containing story-pool/")
    repair.add_argument("--regions", default=None, help="Comma-separated regions (default: all regions)")
    repair.add_argument("--apply", action="store_true", help="Apply repairs and rebuild affected model packs (default: dry-run)")
    repair.add_argument("--sync-meta", action="store_true",
                        help="Mirror repaired internal media-maps into public meta/media-maps/")
    repair.add_argument("--check-gzip", dest="check_gzip", action="store_true", default=True,
                        help="Deep-verify CAS SHA-256 + uncompressed size of changed assets (default: True)")
    repair.add_argument("--no-check-gzip", dest="check_gzip", action="store_false",
                        help="Skip deep CAS SHA-256 + uncompressed size verification of repaired assets")

    verify = sub.add_parser("verify", parents=[common], help="Verify pack files and media-map pack references")
    verify.add_argument("--check-bytes", action="store_true", help="Byte-for-byte compare entries against CAS files")
    verify.add_argument("--require-packs", action="store_true", help="Fail if any selected media-map lacks packs")
    verify.add_argument("--allow-pruned-loose", action="store_true",
                        help="Verify pruned loose assets/* directly against CAS SHA-256 inside packs")

    prune = sub.add_parser("prune-loose", help="Safely prune verified packed non-audio loose assets/* blobs")
    prune.add_argument("--pool-dir", required=True, type=Path, help="Pool root containing story-pool/")
    prune.add_argument("--scope", choices=("l2d", "non-audio"), default="l2d",
                       help="Which verified packs authorize loose pruning (default: l2d)")
    prune.add_argument("--skip-pack-sha", action="store_true",
                       help="Verify pack size and MNPK header without re-hashing full pack SHA-256")
    prune.add_argument("--allow-unpacked-stories", action="store_true",
                       help="Still prune assets not referenced by any unpacked story")
    prune.add_argument("--apply", action="store_true", help="Actually unlink eligible loose files (default is dry-run)")

    backfill_lang = sub.add_parser(
        "backfill-lang-files", parents=[common],
        help="Restore languageFilesByLang from thin manifests without rebuilding .pack files",
    )
    backfill_lang.add_argument("--apply", action="store_true", help="Write media maps (default: dry-run)")
    backfill_lang.add_argument("--sync-meta", action="store_true", help="Also mirror to public meta/media-maps/")
    backfill_lang.add_argument("--no-check-gzip", dest="check_gzip", action="store_false", default=True,
                              help="Skip deep CAS SHA-256 + uncompressed size check on changed blobs")

    backfill_ep = sub.add_parser(
        "backfill-episode-files", parents=[common],
        help="Restore frozen episodeFile descriptors from thin manifests without rebuilding .pack files",
    )
    backfill_ep.add_argument("--apply", action="store_true", help="Write media maps (default: dry-run)")
    backfill_ep.add_argument("--sync-meta", action="store_true", help="Also mirror to public meta/media-maps/")
    backfill_ep.add_argument("--no-check-gzip", dest="check_gzip", action="store_false", default=True,
                             help="Skip deep CAS SHA-256 + uncompressed size check on episode blobs")

    strip = sub.add_parser("strip-packs", parents=[common], help="Rollback: remove 'packs' from media maps")
    strip.add_argument("--sync-meta", action="store_true", help="Also sync public meta copies")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        if args.command == "backfill":
            summary = backfill_story_packs(
                args.pool_dir,
                regions=args.regions,
                adv_ids=args.adv_id,
                only=args.only,
                sync_meta=args.sync_meta,
                max_pack_bytes=args.max_pack_bytes,
                public_pool_base=args.public_pool_base,
            )
        elif args.command == "verify":
            summary = verify_story_packs(
                args.pool_dir,
                regions=args.regions,
                adv_ids=args.adv_id,
                check_bytes=args.check_bytes,
                require_packs=args.require_packs,
                allow_pruned_loose=args.allow_pruned_loose,
            )
        elif args.command == "repair-stored":
            summary = repair_stored_lengths(
                args.pool_dir,
                regions=args.regions,
                apply=args.apply,
                sync_meta=args.sync_meta,
                check_gzip=args.check_gzip,
            )
        elif args.command == "backfill-episode-files":
            summary = backfill_episode_files(
                args.pool_dir,
                regions=args.regions,
                adv_ids=args.adv_id,
                apply=args.apply,
                sync_meta=args.sync_meta,
                check_gzip=args.check_gzip,
            )
        elif args.command == "prune-loose":
            summary = prune_loose_packed_assets(
                args.pool_dir,
                scope=args.scope,
                keep_audio=True,
                verify_packs=not args.skip_pack_sha,
                apply=args.apply,
                allow_unpacked_stories=args.allow_unpacked_stories,
            )
        elif args.command == "backfill-lang-files":
            summary = backfill_language_files(
                args.pool_dir,
                regions=args.regions,
                adv_ids=args.adv_id,
                apply=args.apply,
                sync_meta=args.sync_meta,
                check_gzip=args.check_gzip,
            )
        else:
            summary = strip_story_packs(
                args.pool_dir,
                regions=args.regions,
                adv_ids=args.adv_id,
                sync_meta=args.sync_meta,
            )
    except (PackError, StoryPoolError, OSError, ValueError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **summary}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
