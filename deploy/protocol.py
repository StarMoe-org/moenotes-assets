"""Current-pointer and delta primitives for in-place static site deployment."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import tempfile
from pathlib import Path


CURRENT_NAME = "current.json"
CURRENT_FORMAT = "moenotes.static-current/1"
# Legacy read compatibility: older current.json pointers still reference versions/<rev>/manifest.json.
RELEASES_NAME = "versions"
MANIFEST_NAME = "manifest.json"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = _SHA256


class ManifestError(ValueError):
    """The release manifest or its files are invalid."""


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


__all__ = [
    "CURRENT_NAME",
    "CURRENT_FORMAT",
    "MANIFEST_NAME",
    "ManifestError",
    "RELEASES_NAME",
    "delta_digest",
    "read_current",
]
