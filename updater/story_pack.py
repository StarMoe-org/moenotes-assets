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
  python -B -m updater.story_pack prune-loose --pool-dir <pool> [--scope l2d|non-audio] [--apply]
  python -B -m updater.story_pack strip-packs --pool-dir <pool> [--sync-meta]
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.story_pool import (  # noqa: E402
    ASSET_PATH_RE,
    MODEL_ID_RE,
    MODEL_PATH_RE,
    StoryPoolError,
    StoryPoolIngester,
    atomic_write_bytes,
    atomic_write_json,
    iter_descriptor_blobs as _iter_descriptor_blobs,
    validate_region,
)

PACK_MAGIC = b"MNPK0001"
PACK_FORMAT = "moenotes.static-pack/1"
MEDIA_MAP_FORMAT = "moenotes.story-media-map/1"
PACKS_MANIFEST_VERSION = 1

MIN_HEADER_PADDED_LEN = 64
MAX_ENTRIES = 20_000
FIXED_HEADER_SIZE = 16
IO_CHUNK_SIZE = 1024 * 1024

DEFAULT_SOFT_PACK_BYTES = 16 * 1024 * 1024
DEFAULT_HARD_PACK_BYTES = 24 * 1024 * 1024

HOST_DOC_MAX_BYTES = 1 * 1024 * 1024
SHARED_TEXT_MAX_BYTES = 64 * 1024
STORY_REF1_MAX_BYTES = 2 * 1024 * 1024
STORY_TEXTURE_MAX_BYTES = 1 * 1024 * 1024

VALID_PACK_KINDS = ("template", "model", "story", "shared")
PACK_PATH_RE = re.compile(r"^packs/([0-9a-f]{64})\.pack$")
_PACK_KIND_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_VIDEO_SUFFIXES = (".webm", ".mp4", ".webm.gz", ".mp4.gz")
_AUDIO_SUFFIXES = (".m4a", ".ogg", ".mp3", ".wav", ".m4a.gz", ".ogg.gz", ".mp3.gz", ".wav.gz")
_TEXTURE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".png.gz", ".jpg.gz", ".webp.gz")

PackSource = Path | bytes | bytearray | memoryview


class PackError(StoryPoolError):
    """Raised when a pack, pack entry, or media-map pack manifest is invalid."""


@dataclass(frozen=True)
class PackResult:
    kind: str
    path: str  # pool-relative: packs/<sha256>.pack
    abs_path: Path
    size: int
    sha256: str
    entries: dict[str, list[int]]


@dataclass(frozen=True)
class PackHeader:
    format: str
    kind: str
    entries: dict[str, list[int]]
    header_padded_len: int
    data_base: int
    file_size: int
    raw: dict[str, Any]


def align4(value: int) -> int:
    return (value + 3) & ~3


def is_video_asset(asset: Any) -> bool:
    if not isinstance(asset, str):
        return False
    lowered = asset.lower()
    return lowered.endswith(_VIDEO_SUFFIXES)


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


def validate_pack_key(key: Any) -> str:
    if not isinstance(key, str) or not key:
        raise PackError(f"pack entry key must be a non-empty string: {key!r}")
    if "\\" in key or "?" in key or "#" in key or "%" in key or key.startswith("/"):
        raise PackError(f"unsafe pack entry key: {key!r}")
    if any(part in ("", ".", "..") for part in key.split("/")):
        raise PackError(f"unsafe pack entry key: {key!r}")
    if is_video_asset(key):
        raise PackError(f"video files are never allowed inside packs: {key!r}")
    if not (ASSET_PATH_RE.fullmatch(key) or MODEL_PATH_RE.fullmatch(key)):
        raise PackError(f"pack entry key is not a pool asset or model path: {key!r}")
    return key


def _resolve_story_pool_root(pool_dir: str | Path) -> Path:
    root = Path(pool_dir)
    nested = root / "story-pool"
    if root.name == "story-pool" or (not nested.is_dir() and (root / "assets").is_dir()):
        return root
    return nested


def _source_size(source: PackSource) -> int:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return len(source)
    path = Path(source)
    if not path.is_file() or path.is_symlink():
        raise PackError(f"pack source file missing or not regular file: {path}")
    return path.stat().st_size


def _build_pack_plan(
    items: Mapping[str, PackSource], kind: str
) -> tuple[list[str], dict[str, list[int]], bytes, int, dict[str, int]]:
    if not isinstance(kind, str) or not _PACK_KIND_RE.fullmatch(kind):
        raise PackError(f"invalid pack kind: {kind!r}")
    if not isinstance(items, Mapping) or not items:
        raise PackError("a pack must contain at least one entry")
    if len(items) > MAX_ENTRIES:
        raise PackError(f"pack has {len(items)} entries, exceeding limit {MAX_ENTRIES}")

    keys = sorted(items.keys())
    sizes: dict[str, int] = {}
    spans: dict[str, list[int]] = {}
    cursor = 0
    for key in keys:
        validate_pack_key(key)
        size = _source_size(items[key])
        sizes[key] = size
        spans[key] = [cursor, size]
        cursor = align4(cursor + size)

    header_obj = {"format": PACK_FORMAT, "kind": kind, "entries": spans}
    raw_json = json.dumps(header_obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    padded_len = max(MIN_HEADER_PADDED_LEN, align4(len(raw_json)))
    header_block = PACK_MAGIC + struct.pack("<II", padded_len, len(keys)) + raw_json + b" " * (padded_len - len(raw_json))
    total_size = len(header_block) + cursor
    return keys, spans, header_block, total_size, sizes


class _HashingSink:
    def __init__(self, handle: Any) -> None:
        self.handle = handle
        self.hasher = hashlib.sha256()
        self.written = 0

    def write(self, data: bytes | memoryview) -> None:
        if data:
            self.handle.write(data)
            self.hasher.update(data)
            self.written += len(data)


def write_pack_file(
    items: Mapping[str, PackSource],
    kind: str,
    packs_dir: str | Path,
) -> PackResult:
    """Stream an `MNPK/1` pack to `packs_dir/<sha256>.pack` atomically with mode 0644.

    Existing content-addressed pack files with matching size are reused without rewriting.
    Peak memory stays O(chunk) + O(header) regardless of pack size.
    """
    out_dir = Path(packs_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    keys, spans, header_block, total_size, _sizes = _build_pack_plan(items, kind)

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".pack", dir=str(out_dir))
    tmp_path = Path(tmp_name)
    sha256_hex = ""
    try:
        with os.fdopen(fd, "wb") as raw_handle:
            sink = _HashingSink(raw_handle)
            sink.write(header_block)
            for key in keys:
                source = items[key]
                length = spans[key][1]
                if isinstance(source, (bytes, bytearray, memoryview)):
                    view = memoryview(source)
                    for pos in range(0, length, IO_CHUNK_SIZE):
                        sink.write(view[pos:pos + IO_CHUNK_SIZE])
                else:
                    path = Path(source)
                    remaining = length
                    with open(path, "rb") as src_handle:
                        while remaining > 0:
                            chunk = src_handle.read(min(IO_CHUNK_SIZE, remaining))
                            if not chunk:
                                raise PackError(f"source file shrank while packing {key}: {path}")
                            sink.write(chunk)
                            remaining -= len(chunk)
                        if src_handle.read(1):
                            raise PackError(f"source file grew while packing {key}: {path}")
                pad = align4(length) - length
                if pad:
                    sink.write(b"\x00" * pad)
            raw_handle.flush()
            os.fsync(raw_handle.fileno())
        sha256_hex = sink.hasher.hexdigest()
        if sink.written != total_size:
            raise PackError(f"pack byte count mismatch for {kind}: wrote {sink.written}, expected {total_size}")

        # Nginx www-data must be able to read every pack after rsync -rltp (matches 3663424).
        os.chmod(tmp_path, 0o644)
        target = out_dir / f"{sha256_hex}.pack"
        if target.is_file() and not target.is_symlink() and target.stat().st_size == total_size:
            if os.name == "posix":
                os.chmod(target, 0o644)
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return PackResult(
        kind=kind,
        path=f"packs/{sha256_hex}.pack",
        abs_path=out_dir / f"{sha256_hex}.pack",
        size=total_size,
        sha256=sha256_hex,
        entries=spans,
    )


def write_pack_bytes(items: Mapping[str, bytes], kind: str) -> bytes:
    """In-memory convenience wrapper (used by unit tests and small fixtures)."""
    keys, spans, header_block, total_size, _sizes = _build_pack_plan(items, kind)
    out = bytearray(header_block)
    for key in keys:
        payload = bytes(items[key])
        out.extend(payload)
        out.extend(b"\x00" * (align4(len(payload)) - len(payload)))
    if len(out) != total_size or {k: list(v) for k, v in spans.items()} != spans:
        raise PackError("internal pack assembly mismatch")
    return bytes(out)


def parse_pack_header(source: bytes | Path, *, pack_size: int | None = None) -> PackHeader:
    """Validate and decode an `MNPK/1` header from full bytes or from a `Path` on disk."""
    from_disk = isinstance(source, Path)
    if from_disk:
        path = Path(source)
        try:
            with open(path, "rb") as handle:
                prefix = handle.read(FIXED_HEADER_SIZE)
                if len(prefix) != FIXED_HEADER_SIZE:
                    raise PackError(f"truncated pack fixed header: {path}")
                padded_len = struct.unpack("<I", prefix[8:12])[0]
                if padded_len < MIN_HEADER_PADDED_LEN or padded_len % 4 != 0:
                    raise PackError(f"invalid headerPaddedLen {padded_len} in {path}")
                header_block = handle.read(padded_len)
            actual_file_size = path.stat().st_size
        except OSError as error:
            raise PackError(f"cannot read pack file {source}: {error}") from error
        if len(header_block) != padded_len:
            raise PackError(f"truncated pack JSON header in {path}")
        full = prefix + header_block
        size_for_bounds = pack_size if pack_size is not None else actual_file_size
    else:
        blob = bytes(source)
        if len(blob) < FIXED_HEADER_SIZE:
            raise PackError("pack buffer smaller than 16-byte fixed header")
        padded_len = struct.unpack("<I", blob[8:12])[0]
        if len(blob) < FIXED_HEADER_SIZE + padded_len:
            raise PackError("truncated pack JSON header in buffer")
        full = blob[:FIXED_HEADER_SIZE + padded_len]
        header_block = blob[FIXED_HEADER_SIZE:FIXED_HEADER_SIZE + padded_len]
        size_for_bounds = pack_size if pack_size is not None else len(blob)

    if full[:8] != PACK_MAGIC:
        raise PackError(f"bad pack magic: {full[:8]!r}")
    _magic, raw_h, entry_count = struct.unpack("<8sII", full[:16])
    if raw_h < MIN_HEADER_PADDED_LEN or raw_h % 4 != 0 or raw_h != padded_len:
        raise PackError(f"invalid headerPaddedLen: {raw_h}")
    if not (1 <= entry_count <= MAX_ENTRIES):
        raise PackError(f"invalid entryCount: {entry_count}")
    data_base = FIXED_HEADER_SIZE + raw_h
    if data_base > size_for_bounds:
        raise PackError("pack header exceeds file size")

    stripped = header_block.rstrip(b" ")
    if not stripped or header_block[len(stripped):] != b" " * (len(header_block) - len(stripped)):
        raise PackError("header padding must be ASCII space (0x20)")
    try:
        obj = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise PackError(f"invalid header JSON: {error}") from error
    if not isinstance(obj, dict) or obj.get("format") != PACK_FORMAT:
        raise PackError("header format must be moenotes.static-pack/1")
    kind = obj.get("kind")
    if not isinstance(kind, str) or not _PACK_KIND_RE.fullmatch(kind):
        raise PackError(f"invalid pack header kind: {kind!r}")
    entries = obj.get("entries")
    if not isinstance(entries, dict) or len(entries) != entry_count:
        raise PackError("header entries object does not match entryCount")
    canonical = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if canonical != stripped:
        raise PackError("header JSON is not canonical compact sorted serialization")

    payload_size = size_for_bounds - data_base
    cursor = 0
    clean_entries: dict[str, list[int]] = {}
    for key in sorted(entries.keys()):
        validate_pack_key(key)
        span = entries[key]
        if not isinstance(span, list) or len(span) != 2 or any(type(v) is not int for v in span):
            raise PackError(f"entry span must be [int, int]: {key} -> {span!r}")
        offset, length = span
        if offset < 0 or offset % 4 != 0 or length < 0:
            raise PackError(f"entry offset/length must be non-negative and offset 4-aligned: {key} -> {span}")
        if offset != cursor:
            raise PackError(f"entry offset not contiguous in sorted order: {key} -> {offset} (expected {cursor})")
        if offset + length > payload_size:
            raise PackError(f"entry exceeds pack payload bounds: {key} -> {span}")
        clean_entries[key] = [offset, length]
        cursor = align4(offset + length)
    if cursor > payload_size:
        raise PackError("pack truncated inside trailing entry alignment padding")

    return PackHeader(
        format=PACK_FORMAT,
        kind=kind,
        entries=clean_entries,
        header_padded_len=raw_h,
        data_base=data_base,
        file_size=size_for_bounds,
        raw=obj,
    )


def read_pack_entry(
    pack: Path | bytes,
    key: str,
    header: PackHeader | None = None,
) -> bytes:
    """Read one entry's exact wire bytes from a pack `Path` or in-memory pack bytes."""
    if header is None:
        header = parse_pack_header(pack)
    if key not in header.entries:
        raise PackError(f"entry {key!r} not found in {header.kind} pack")
    offset, length = header.entries[key]
    start = header.data_base + offset
    end = start + length
    if start < header.data_base or end > header.file_size:
        raise PackError(f"entry {key!r} out of bounds")
    try:
        if isinstance(pack, Path):
            with open(pack, "rb") as handle:
                handle.seek(start)
                data = handle.read(length)
        else:
            data = bytes(pack[start:end])
    except OSError as error:
        raise PackError(f"failed reading entry {key} from pack: {error}") from error
    if len(data) != length:
        raise PackError(f"short read for pack entry {key}: got {len(data)}, expected {length}")
    return data


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(IO_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_pack_file(
    path: str | Path,
    *,
    expected_size: int | None = None,
    expected_sha256: str | None = None,
    sources: Mapping[str, PackSource] | None = None,
    check_bytes: bool = False,
) -> PackHeader:
    """Verify a pack file's size, SHA-256 naming, MNPK header, and (optionally) source bytes."""
    pack_path = Path(path)
    if not pack_path.is_file() or pack_path.is_symlink():
        raise PackError(f"pack file missing or not regular: {pack_path}")
    actual_size = pack_path.stat().st_size
    if expected_size is not None and actual_size != expected_size:
        raise PackError(f"pack size mismatch for {pack_path}: got {actual_size}, expected {expected_size}")
    stem_match = PACK_PATH_RE.fullmatch(f"packs/{pack_path.name}")
    expected_hash = expected_sha256 or (stem_match.group(1) if stem_match else None)
    if expected_hash is not None:
        digest = _sha256_file(pack_path)
        if digest != expected_hash:
            raise PackError(f"pack SHA-256 mismatch for {pack_path}: got {digest}, expected {expected_hash}")

    header = parse_pack_header(pack_path)
    if sources is not None:
        for key, span in header.entries.items():
            if key not in sources:
                raise PackError(f"pack entry {key} missing from expected sources")
            if _source_size(sources[key]) != span[1]:
                raise PackError(f"pack entry length mismatch for {key}: header {span[1]}")
            if check_bytes and not _compare_entry_bytes(pack_path, header.data_base, span, sources[key]):
                raise PackError(f"pack entry bytes mismatch for {key}")
    return header


def _compare_entry_bytes(pack_path: Path, data_base: int, span: list[int], source: PackSource) -> bool:
    offset, length = span
    start = data_base + offset
    with open(pack_path, "rb") as handle:
        handle.seek(start)
        remaining = length
        if isinstance(source, (bytes, bytearray, memoryview)):
            src_bytes = bytes(source)
            if len(src_bytes) != length:
                return False
            pos = 0
            while remaining > 0:
                chunk = handle.read(min(IO_CHUNK_SIZE, remaining))
                if not chunk or chunk != src_bytes[pos:pos + len(chunk)]:
                    return False
                pos += len(chunk)
                remaining -= len(chunk)
            return True
        src_path = Path(source)
        if not src_path.is_file() or src_path.stat().st_size != length:
            return False
        with open(src_path, "rb") as src_handle:
            while remaining > 0:
                step = min(IO_CHUNK_SIZE, remaining)
                chunk = handle.read(step)
                src_chunk = src_handle.read(step)
                if not chunk or chunk != src_chunk or len(chunk) != len(src_chunk):
                    return False
                remaining -= len(chunk)
        return True


def split_pack_entries(
    items: Mapping[str, PackSource],
    *,
    soft_limit: int = DEFAULT_SOFT_PACK_BYTES,
    hard_limit: int = DEFAULT_HARD_PACK_BYTES,
    priority_keys: Iterable[str] = (),
) -> tuple[list[dict[str, PackSource]], list[str]]:
    """Deterministically split entries into chunks whose total MNPK size stays <= soft (and hard) limit.

    Individual entries larger than `hard_limit` (or oversized header overhead) are returned in the
    second list `oversized_keys` and left loose. Returns `(chunks, oversized_keys)`.
    """
    if soft_limit <= 0 or hard_limit <= 0 or soft_limit > hard_limit:
        raise PackError(f"invalid pack split limits: soft={soft_limit}, hard={hard_limit}")
    # Validate keys and reject videos up front.
    for key in items:
        validate_pack_key(key)
    prio = [key for key in priority_keys if key in items]
    prio_set = set(prio)
    ordered_keys = prio + sorted(key for key in items if key not in prio_set)

    overhead_per_entry = 96  # conservative JSON span + escaping budget; exact size checked below

    def exact_pack_size(chunk_items: Mapping[str, PackSource]) -> int:
        _k, _spans, header_block, total, _s = _build_pack_plan(chunk_items, "model")
        return total

    chunks: list[dict[str, PackSource]] = []
    oversized: list[str] = []
    current: dict[str, PackSource] = {}
    est_size = 128
    for key in ordered_keys:
        src = items[key]
        size = _source_size(src)
        entry_cost = size + len(key.encode("utf-8")) + overhead_per_entry
        if size > hard_limit or 128 + entry_cost > hard_limit:
            if current:
                chunks.append(current)
                current = {}
                est_size = 128
            oversized.append(key)
            continue
        if current and (est_size + entry_cost > soft_limit or est_size + entry_cost > hard_limit):
            chunks.append(current)
            current = {}
            est_size = 128
        current[key] = src
        est_size += entry_cost
        if exact_pack_size(current) > hard_limit:
            # Defensive hard-limit guard for pathological header expansion.
            del current[key]
            if current:
                chunks.append(current)
            current = {key: src} if exact_pack_size({key: src}) <= hard_limit else {}
            est_size = 128
            if not current:
                oversized.append(key)
    if current:
        chunks.append(current)
    return chunks, oversized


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
        path = self.story_root / asset
        if path.is_file() and not path.is_symlink():
            return path.stat().st_size
        if self.scratch_dir is not None:
            scratch_path = self.scratch_dir / asset
            if scratch_path.is_file() and not scratch_path.is_symlink():
                return scratch_path.stat().st_size
        entry = self.existing_pack_index.get(asset)
        if entry is not None:
            pack_rel_path, expected_size, _sha = entry
            opened = self._pack_cache.get(pack_rel_path)
            if opened is None:
                local_pack = self.story_root / pack_rel_path
                if local_pack.is_file() and not local_pack.is_symlink():
                    try:
                        if local_pack.stat().st_size == expected_size:
                            opened = (local_pack, parse_pack_header(local_pack, pack_size=expected_size))
                            self._pack_cache[pack_rel_path] = opened
                    except (OSError, PackError):
                        opened = None
            if opened is not None and asset in opened[1].entries:
                return opened[1].entries[asset][1]
        return None

    def path_for(self, asset: str) -> Path | None:
        if asset in self.cache:
            return self.cache[asset]
        if not ASSET_PATH_RE.fullmatch(asset) or is_video_asset(asset):
            self.cache[asset] = None
            return None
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
        updated: list[str] = []

        # First pass: write ALL pack files and collect items before touching any media-map file.
        pending_updates: list[tuple[Path, dict[str, Any]]] = []
        story_errors: list[dict[str, str]] = []
        for (reg, adv_id) in sorted(target_paths):
            path = target_paths[(reg, adv_id)]
            try:
                media_map = _read_json_file(path)
                if not isinstance(media_map, dict) or media_map.get("format") != MEDIA_MAP_FORMAT:
                    raise PackError(f"{path} is not a {MEDIA_MAP_FORMAT} media map")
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


def verify_story_packs(
    pool_dir: str | Path,
    *,
    regions: str | Iterable[str] | None = ("tw", "jp"),
    adv_ids: str | Iterable[str] | None = None,
    check_bytes: bool = False,
    require_packs: bool = False,
    allow_pruned_loose: bool = False,
) -> dict[str, Any]:
    """Verify referenced packs exist, match size/SHA-256/MNPK header, and contain valid source bytes.

    When `allow_pruned_loose=True`, loose `assets/<sha>` entries that were pruned from disk are
    verified directly inside the pack against their embedded CAS SHA-256; `models/*.json` must still
    exist on disk. Raises `PackError` listing every error if any check fails.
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
    verified_files: set[str] = set()
    cas_verified_entries: set[tuple[str, str]] = set()
    entries_checked = 0
    stories_with_packs = 0

    for (reg, adv_id), path in sorted(paths.items()):
        try:
            media_map = _read_json_file(path)
        except PackError as error:
            errors.append(str(error))
            continue
        packs = media_map.get("packs") if isinstance(media_map, dict) else None
        if packs is None:
            if require_packs:
                errors.append(f"{reg}/{adv_id}: media-map has no 'packs' field")
            continue
        try:
            if not isinstance(packs, dict) or packs.get("version") != PACKS_MANIFEST_VERSION:
                raise PackError("packs.version must be 1")
            items = packs.get("items")
            if not isinstance(items, list) or len(items) > 256:
                raise PackError("packs.items must be a list of <= 256 items")
            stories_with_packs += 1

            model_manifest_keys: dict[str, set[str]] = {}
            for item in items:
                sha = _validate_pack_item_manifest(item)
                rel_path = item["path"]
                pack_path = story_root / rel_path
                if sha not in header_cache:
                    verify_pack_file(pack_path, expected_size=item["size"], expected_sha256=sha)
                    header = parse_pack_header(pack_path)
                    header_cache[sha] = (item["size"], header)
                    verified_files.add(rel_path)
                else:
                    _size, header = header_cache[sha]
                    if header.kind != item["kind"]:
                        raise PackError(f"pack kind mismatch for {rel_path}: header={header.kind} item={item['kind']}")
                    # Still verify size/sha cheaply on cached header metadata via file stat.
                    if not pack_path.is_file() or pack_path.stat().st_size != item["size"]:
                        raise PackError(f"pack missing or size mismatch: {rel_path}")

                for asset in item.get("provides") or []:
                    if asset not in header.entries:
                        raise PackError(f"provides key {asset} missing from {rel_path}")

                if item["kind"] == "model":
                    model_id = item["modelId"]
                    model_manifest_keys.setdefault(model_id, set()).update(header.entries.keys())

                # Source length / byte equality checks for every packed entry (assets + model manifest).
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

            for model_id, keys in model_manifest_keys.items():
                if f"models/{model_id}.json" not in keys:
                    raise PackError(f"model {model_id} packs never contain models/{model_id}.json")
        except (PackError, StoryPoolError) as error:
            errors.append(f"{reg}/{adv_id}: {error}")

    if errors:
        raise PackError("story pack verification failed:\n" + "\n".join(errors[:50]))
    return {
        "ok": True,
        "mediaMapsChecked": len(paths),
        "storiesWithPacks": stories_with_packs,
        "uniquePackFilesVerified": len(verified_files),
        "entryChecks": entries_checked,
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
        elif args.command == "prune-loose":
            summary = prune_loose_packed_assets(
                args.pool_dir,
                scope=args.scope,
                keep_audio=True,
                verify_packs=not args.skip_pack_sha,
                apply=args.apply,
                allow_unpacked_stories=args.allow_unpacked_stories,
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
