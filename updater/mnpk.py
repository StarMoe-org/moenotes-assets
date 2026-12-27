"""Shared `MNPK/1` (`moenotes.static-pack/1`) binary container format primitives.

Format-only module extracted verbatim from `updater/story_pack.py` so both story-pool
packs and chart-site / Live2D model packs share the exact same container writer,
parser, verifier and splitter without code duplication. `story_pack` re-exports
every symbol here unchanged for backward compatibility.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import tempfile
from typing import Any, Iterable, Mapping

from updater.story_pool import ASSET_PATH_RE, MODEL_PATH_RE, StoryPoolError

PACK_MAGIC = b"MNPK0001"
PACK_FORMAT = "moenotes.static-pack/1"

MIN_HEADER_PADDED_LEN = 64
MAX_ENTRIES = 20_000
FIXED_HEADER_SIZE = 16
IO_CHUNK_SIZE = 1024 * 1024

DEFAULT_SOFT_PACK_BYTES = 16 * 1024 * 1024
DEFAULT_HARD_PACK_BYTES = 24 * 1024 * 1024

PACK_PATH_RE = re.compile(r"^packs/([0-9a-f]{64})\.pack$")
_PACK_KIND_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_VIDEO_SUFFIXES = (".webm", ".mp4", ".webm.gz", ".mp4.gz")

PackSource = Path | bytes | bytearray | memoryview


class PackError(StoryPoolError):
    """Raised when a pack, pack entry, or pack manifest is invalid."""


@dataclass(frozen=True)
class PackResult:
    kind: str
    path: str  # root-relative: packs/<sha256>.pack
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

        # Nginx www-data must be able to read every pack after rsync -rltp.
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
