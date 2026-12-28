"""Manifest and filesystem primitives for static release deployment."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import tempfile
from pathlib import Path
from typing import Iterator


MANIFEST_NAME = "manifest.json"
CURRENT_NAME = "current.json"
RELEASES_NAME = "versions"
MANIFEST_FORMAT = "moenotes.static-release/1"
CURRENT_FORMAT = "moenotes.static-current/1"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = _SHA256
_MAX_SOURCE_LENGTH = 128
_MAX_MANIFEST_BYTES = 128 * 1024 * 1024
_IGNORED_FILES = {".storage.lock", MANIFEST_NAME}


class ManifestError(ValueError):
    """The release manifest or its files are invalid."""


class PublicationConflict(RuntimeError):
    """The requested publication conflicts with the current pointer."""


def encode(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_directory(path: Path) -> None:
    try:
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        fd = os.open(path, flags)
    except (AttributeError, OSError):
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, 0o644)
        os.replace(name, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass
        raise


def delta_digest(build: bytes, links: bytes, metadata: dict[str, bytes]) -> str:
    import hashlib
    digest = hashlib.sha256()
    for raw in (build, links):
        digest.update(hashlib.sha256(raw).digest())
    digest.update(json.dumps([[path, hashlib.sha256(data).hexdigest()]
                              for path, data in sorted(metadata.items())], separators=(",", ":")).encode())
    return digest.hexdigest()


def _safe_path(value: object) -> str:
    if (not isinstance(value, str) or not value or value.startswith("/") or "\\" in value
            or len(value.encode("utf-8")) > 512):
        raise ManifestError("Invalid release path")
    parts = value.split("/")
    if any(not part or part in (".", "..") for part in parts):
        raise ManifestError("Invalid release path")
    for part in parts:
        if (len(part.encode("utf-8")) > 255 or part[0] in " ." or part.endswith((".", " "))
                or "%" in part or re.search(r'[<>:"|?*\x00-\x1f\x7f]', part)
                or ntpath.isreserved(part)):
            raise ManifestError("Invalid release path")
    return value


def _safe_revision(value: object) -> str:
    if not isinstance(value, str) or not _REVISION.fullmatch(value):
        raise ManifestError("Invalid release revision")
    return value


def _hash_file(path: Path, cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> tuple[int, str]:
    if cache is not None:
        st = path.stat()
        if st.st_ino != 0:
            key = (st.st_dev, st.st_ino)
            cached = cache.get(key)
            if cached is not None and cached[0] == st.st_size:
                return cached
            total = 0
            hasher = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    total += len(chunk)
                    hasher.update(chunk)
            result = (total, hasher.hexdigest())
            cache[key] = result
            return result
    total = 0
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            total += len(chunk)
            hasher.update(chunk)
    return total, hasher.hexdigest()


def _iter_files(root: Path) -> Iterator[tuple[str, Path]]:
    root = root.absolute()
    if any(entry.is_symlink() or getattr(entry, "is_junction", lambda: False)()
           for entry in (*reversed(root.parents), root)) or not root.is_dir():
        raise ManifestError("Release root must be a real directory")
    for current, directories, names in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        directories.sort()
        names.sort()
        for name in directories:
            path = current_path / name
            if path.is_symlink():
                raise ManifestError(f"Symlink in release: {path.relative_to(root).as_posix()}")
        for name in names:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise ManifestError(f"Symlink in release: {relative}")
            if relative in _IGNORED_FILES:
                continue
            if not path.is_file():
                raise ManifestError(f"Invalid release file: {relative}")
            yield _safe_path(relative), path


def _manifest_without_revision(document: dict) -> dict:
    unsigned = dict(document)
    unsigned.pop("revision", None)
    return unsigned


def _validate_manifest_document(document: object) -> dict:
    if not isinstance(document, dict) or document.get("format") != MANIFEST_FORMAT:
        raise ManifestError("Invalid release manifest format")
    required = {"format", "revision", "entrypoint", "file_count", "total_bytes", "files", "source"}
    if set(document) != required:
        raise ManifestError("Invalid release manifest fields")
    revision = _safe_revision(document["revision"])
    entrypoint = _safe_path(document["entrypoint"])
    source = document["source"]
    if (not isinstance(source, str) or not source or len(source) > _MAX_SOURCE_LENGTH
            or any(ord(char) < 32 or ord(char) == 127 for char in source)):
        raise ManifestError("Invalid release source")
    file_count = document["file_count"]
    total_bytes = document["total_bytes"]
    files = document["files"]
    if type(file_count) is not int or file_count < 1 or type(total_bytes) is not int or total_bytes < 0 or not isinstance(files, list):
        raise ManifestError("Invalid release manifest totals")
    if file_count != len(files):
        raise ManifestError("Release file count mismatch")
    previous = None
    paths = set()
    normalized_paths = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "bytes", "sha256"}:
            raise ManifestError("Invalid release file record")
        path = _safe_path(item["path"])
        normalized = path.casefold()
        if (path == MANIFEST_NAME or path in paths or normalized in normalized_paths
                or (previous is not None and path <= previous)):
            raise ManifestError("Release files are not unique and sorted")
        size = item["bytes"]
        checksum = item["sha256"]
        if type(size) is not int or size < 0 or not isinstance(checksum, str) or not _SHA256.fullmatch(checksum):
            raise ManifestError("Invalid release file digest")
        previous = path
        paths.add(path)
        normalized_paths.add(normalized)
    if entrypoint not in paths:
        raise ManifestError("Release entrypoint is missing")
    if sum(item["bytes"] for item in files) != total_bytes:
        raise ManifestError("Release byte count mismatch")
    unsigned = _manifest_without_revision(document)
    if digest(encode(unsigned)) != revision:
        raise ManifestError("Release revision mismatch")
    return document


def build_manifest(root: Path, *, source: str = "combined", entrypoint: str = "build.json",
                   max_files: int | None = None, max_bytes: int | None = None,
                   inode_cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> dict:
    entrypoint = _safe_path(entrypoint)
    files = []
    total_bytes = 0
    cache = inode_cache if inode_cache is not None else {}
    for relative, path in _iter_files(root):
        size, checksum = _hash_file(path, cache)
        files.append({"path": relative, "bytes": size, "sha256": checksum})
        total_bytes += size
        if max_files is not None and len(files) > max_files:
            raise ManifestError("Release has too many files")
        if max_bytes is not None and total_bytes > max_bytes:
            raise ManifestError("Release is too large")
    document = {
        "format": MANIFEST_FORMAT,
        "entrypoint": entrypoint,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "files": files,
        "source": source,
    }
    if not files:
        raise ManifestError("Release contains no files")
    files.sort(key=lambda item: item["path"])
    document["revision"] = digest(encode(document))
    return _validate_manifest_document(document)


def write_manifest(root: Path, *, source: str = "combined", entrypoint: str = "build.json",
                   max_files: int | None = None, max_bytes: int | None = None,
                   inode_cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> dict:
    document = build_manifest(root, source=source, entrypoint=entrypoint, max_files=max_files,
                              max_bytes=max_bytes, inode_cache=inode_cache)
    _atomic_write(root / MANIFEST_NAME, encode(document))
    return document


def read_manifest(root: Path) -> dict:
    path = root / MANIFEST_NAME
    if path.is_symlink() or not path.is_file():
        raise ManifestError("Missing release manifest")
    if path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ManifestError("Release manifest exceeds size limit")
    try:
        document = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError("Unreadable release manifest") from error
    return _validate_manifest_document(document)


def validate_release(root: Path, *, expected_revision: str | None = None, max_files: int | None = None,
                     max_bytes: int | None = None,
                     inode_cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> dict:
    root = root.absolute()
    document = read_manifest(root)
    revision = document["revision"]
    if expected_revision is not None and revision != _safe_revision(expected_revision):
        raise ManifestError("Staging revision does not match its job")
    if max_files is not None and document["file_count"] > max_files:
        raise ManifestError("Release has too many files")
    if max_bytes is not None and document["total_bytes"] > max_bytes:
        raise ManifestError("Release is too large")
    expected = {item["path"]: item for item in document["files"]}
    actual = {}
    for path, file in _iter_files(root):
        if path not in expected:
            raise ManifestError(f"Unexpected release file: {path}")
        actual[path] = file
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        raise ManifestError(f"Missing release file: {missing[0]}")
    if extra:
        raise ManifestError(f"Unexpected release file: {extra[0]}")
    cache = inode_cache if inode_cache is not None else {}
    for path, item in expected.items():
        size, checksum = _hash_file(actual[path], cache)
        if size != item["bytes"] or checksum != item["sha256"]:
            raise ManifestError(f"Release file checksum mismatch: {path}")
    return {
        "format": document["format"],
        "revision": revision,
        "manifest_sha256": digest((root / MANIFEST_NAME).read_bytes()),
        "entrypoint": document["entrypoint"],
        "file_count": document["file_count"],
        "total_bytes": document["total_bytes"],
        "source": document["source"],
    }


def read_current(base: Path) -> dict | None:
    path = base / CURRENT_NAME
    if path.is_symlink():
        raise ManifestError("Invalid current pointer")
    if not path.exists():
        return None
    if not path.is_file():
        raise ManifestError("Invalid current pointer")
    if path.stat().st_size > 65536:
        raise ManifestError("Current pointer exceeds size limit")
    try:
        document = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError("Unreadable current pointer") from error
    if not isinstance(document, dict) or set(document) != {
        "format", "revision", "generation", "version_path", "manifest_path", "manifest_sha256", "file_count", "total_bytes"
    }:
        raise ManifestError("Invalid current pointer fields")
    if document["format"] != CURRENT_FORMAT:
        raise ManifestError("Invalid current pointer format")
    revision = _safe_revision(document["revision"])
    if document["version_path"] in ("current", "live"):
        _safe_path(document["manifest_path"])
    elif document["version_path"] != f"{RELEASES_NAME}/{revision}" or document["manifest_path"] != f"{RELEASES_NAME}/{revision}/{MANIFEST_NAME}":
        raise ManifestError("Invalid current pointer path")
    if type(document["generation"]) is not int or document["generation"] < 1:
        raise ManifestError("Invalid current generation")
    if type(document["file_count"]) is not int or document["file_count"] < 1:
        raise ManifestError("Invalid current file count")
    if type(document["total_bytes"]) is not int or document["total_bytes"] < 0:
        raise ManifestError("Invalid current byte count")
    if not isinstance(document["manifest_sha256"], str) or not _SHA256.fullmatch(document["manifest_sha256"]):
        raise ManifestError("Invalid current manifest digest")
    return document


def current_document(summary: dict, generation: int) -> dict:
    revision = _safe_revision(summary["revision"])
    return {
        "format": CURRENT_FORMAT,
        "revision": revision,
        "generation": generation,
        "version_path": f"{RELEASES_NAME}/{revision}",
        "manifest_path": f"{RELEASES_NAME}/{revision}/{MANIFEST_NAME}",
        "manifest_sha256": summary["manifest_sha256"],
        "file_count": summary["file_count"],
        "total_bytes": summary["total_bytes"],
    }


__all__ = [
    "CURRENT_NAME",
    "CURRENT_FORMAT",
    "MANIFEST_FORMAT",
    "MANIFEST_NAME",
    "ManifestError",
    "PublicationConflict",
    "RELEASES_NAME",
    "build_manifest",
    "current_document",
    "digest",
    "encode",
    "read_current",
    "read_manifest",
    "validate_release",
    "write_manifest",
]
