"""Validate and atomically publish a staged static release on the asset host."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import grp
    import pwd
except ImportError:
    grp = pwd = None

try:
    from .protocol import (CURRENT_NAME, RELEASES_NAME, ManifestError, _atomic_write, _fsync_directory,
                           current_document, read_current, validate_release, _safe_path)
except ImportError:
    from protocol import (CURRENT_NAME, RELEASES_NAME, ManifestError, _atomic_write, _fsync_directory,
                          current_document, read_current, validate_release, _safe_path)


DEFAULT_ROOT = Path("/mnt/storage/moenotes-assets")
DEFAULT_KEEP = 3
DEFAULT_MAX_FILES = 100_000
DEFAULT_MAX_BYTES = 150 * 1024 * 1024 * 1024


def _revision(value: str) -> str:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("invalid revision")
    return value


def _real_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError(f"expected directory: {path}")
    return path


def _tree(root: Path) -> tuple[list[Path], list[Path]]:
    directories, files = [], []
    for current, names, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        names.sort()
        filenames.sort()
        for name in names:
            path = base / name
            if path.is_symlink() or not path.is_dir():
                raise ManifestError("Invalid link or directory in staging")
            directories.append(path)
        for name in filenames:
            path = base / name
            if path.is_symlink() or not path.is_file():
                raise ManifestError("Invalid link or file in staging")
            files.append(path)
    return directories, files


def _identities(owner: str | None, group: str | None, serve_group: str | None = None) -> tuple[int | None, int | None, int | None]:
    if (owner or group or serve_group) and (pwd is None or grp is None):
        raise RuntimeError("upload ownership options require a Unix host")
    uid = pwd.getpwnam(owner).pw_uid if owner else None
    gid = grp.getgrnam(group).gr_gid if group else None
    serve_gid = grp.getgrnam(serve_group).gr_gid if serve_group else None
    return uid, gid, serve_gid


def _set_tree(root: Path, *, frozen: bool, owner: str | None, group: str | None,
              serve_group: str | None) -> None:
    directories, files = _tree(root)
    uid, gid, serve_gid = _identities(owner, group, serve_group)
    if frozen and (uid is not None or gid is not None or serve_gid is not None) and (not hasattr(os, "geteuid") or os.geteuid() != 0):
        raise RuntimeError("publisher must run as root to freeze immutable versions")
    for path in files + directories + [root]:
        if uid is not None or gid is not None or serve_gid is not None:
            os.chown(path, 0 if frozen else (uid if uid is not None else -1),
                     (serve_gid if serve_gid is not None else gid) if frozen else (gid if gid is not None else -1))
    for path in files:
        path.chmod(0o440 if frozen else 0o660)
    for path in reversed(directories + [root]):
        path.chmod(0o550 if frozen else 0o2770)


def _discard_upload(staging: Path) -> None:
    directories, files = _tree(staging)
    for path in files:
        path.chmod(0o660)
    for path in reversed(directories + [staging]):
        path.chmod(0o2770)
    shutil.rmtree(staging)


def _remove_store_lock(staging: Path) -> None:
    lock = staging / ".storage.lock"
    if lock.is_symlink():
        raise ManifestError("Storage lock must not be a symlink")
    if lock.exists():
        if not lock.is_file():
            raise ManifestError("Storage lock must be a regular file")
        lock.chmod(0o660)
        lock.unlink()


@contextmanager
def _publish_lock(root: Path):
    path = root / ".publish.lock"
    if path.is_symlink():
        raise RuntimeError("publish lock is a symlink")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _summary(root: Path, args: argparse.Namespace, revision: str) -> dict:
    return validate_release(root, expected_revision=revision, max_files=args.max_files, max_bytes=args.max_bytes)


def _repair_failed_upload(staging: Path, error: BaseException) -> None:
    if not isinstance(error, ManifestError):
        return
    message = str(error)
    if message in ("Missing release manifest", "Unreadable release manifest", "Release manifest exceeds size limit") or message.startswith((
        "Invalid release manifest", "Invalid release file record", "Invalid release file digest",
        "Invalid release path", "Invalid release source", "Invalid release totals",
        "Release revision mismatch", "Release file count mismatch", "Release byte count mismatch",
        "Release entrypoint is missing", "Release files are not unique and sorted",
    )):
        manifest = staging / "manifest.json"
        if manifest.exists() and not manifest.is_symlink():
            manifest.chmod(0o660)
            manifest.unlink()
        return
    prefix = None
    if message.startswith("Release file checksum mismatch: "):
        prefix = "Release file checksum mismatch: "
    elif message.startswith("Unexpected release file: "):
        prefix = "Unexpected release file: "
    if prefix is None:
        return
    relative = _safe_path(message[len(prefix):])
    damaged = staging.joinpath(*relative.split("/"))
    if damaged.is_file() and not damaged.is_symlink():
        damaged.chmod(0o660)
        damaged.unlink()


def _prune_versions(root: Path, current_revision: str, keep: int) -> list[str]:
    if keep < 1:
        raise ValueError("keep must be positive")
    versions = _real_directory(root / RELEASES_NAME, create=True)
    candidates = []
    for path in versions.iterdir():
        if path.is_symlink() or not path.is_dir() or len(path.name) != 64 or any(c not in "0123456789abcdef" for c in path.name):
            continue
        candidates.append(path)
    candidates.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    retained = {current_revision}
    for path in candidates:
        if len(retained) >= keep:
            break
        retained.add(path.name)
    removed = []
    for path in candidates:
        if path.name in retained:
            continue
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


def _version_directory(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    import stat
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise RuntimeError("immutable version path is not a real directory")
    return True


def _publish_locked(root: Path, revision: str, args: argparse.Namespace) -> dict:
    current = read_current(root)
    staging = root / "incoming" / revision
    version = root / RELEASES_NAME / revision
    upload_frozen = False
    if _version_directory(version):
        summary = _summary(version, args, revision)
        if _version_directory(staging):
            _discard_upload(staging)
    else:
        if not _version_directory(staging):
            raise RuntimeError("missing staged release")
        try:
            _remove_store_lock(staging)
            upload_frozen = True
            _set_tree(staging, frozen=True, owner=args.upload_owner, group=args.upload_group,
                      serve_group=args.serve_group)
            summary = _summary(staging, args, revision)
            os.replace(staging, version)
            upload_frozen = False
            _fsync_directory(root / RELEASES_NAME)
        except BaseException as error:
            if staging.exists() and upload_frozen:
                try:
                    _repair_failed_upload(staging, error)
                except (ManifestError, OSError):
                    pass
                try:
                    _set_tree(staging, frozen=False, owner=args.upload_owner, group=args.upload_group,
                              serve_group=args.serve_group)
                except (ManifestError, OSError):
                    pass
            raise
    if current and current["revision"] == revision:
        if current["manifest_sha256"] != summary["manifest_sha256"]:
            raise ManifestError("Current manifest digest mismatch")
        return {"published": False, "revision": revision, "generation": current["generation"], "removed": []}
    generation = current["generation"] + 1 if current else 1
    pointer = current_document(summary, generation)
    _atomic_write(root / CURRENT_NAME, (json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n").encode())
    removed = _prune_versions(root, revision, args.keep)
    return {"published": True, "revision": revision, "generation": generation, "removed": removed}


def publish(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root, create=True)
    _real_directory(root / "incoming", create=True)
    _real_directory(root / RELEASES_NAME, create=True)
    revision = _revision(args.revision)
    with _publish_lock(root):
        return _publish_locked(root, revision, args)


def status(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root)
    with _publish_lock(root):
        current = read_current(root)
        if current is None:
            return {"published": False, "revision": None}
        version = root / current["version_path"]
        summary = validate_release(version, expected_revision=current["revision"], max_files=args.max_files,
                                  max_bytes=args.max_bytes)
        if summary["manifest_sha256"] != current["manifest_sha256"]:
            raise ManifestError("Current manifest digest mismatch")
        return {"published": True, **current, "valid": True}


def prune(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root)
    with _publish_lock(root):
        current = read_current(root)
        if current is None:
            return {"removed": []}
        return {"removed": _prune_versions(root, current["revision"], args.keep), "revision": current["revision"]}


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("publish", "status", "prune"))
    parser.add_argument("revision", nargs="?", help="SHA-256 release revision for publish")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--upload-owner", default=None)
    parser.add_argument("--upload-group", default=None)
    parser.add_argument("--serve-group", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "publish" and args.revision is None:
        print("publish requires a revision", file=sys.stderr)
        return 2
    try:
        result = publish(args) if args.command == "publish" else status(args) if args.command == "status" else prune(args)
    except (KeyError, ManifestError, OSError, RuntimeError, ValueError) as error:
        print(f"asset publication aborted ({type(error).__name__})", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
