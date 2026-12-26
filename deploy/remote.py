"""Validate and atomically publish a staged static release on the asset host."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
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
                           current_document, read_current, validate_release, write_manifest, _safe_path)
except ImportError:
    from protocol import (CURRENT_NAME, RELEASES_NAME, ManifestError, _atomic_write, _fsync_directory,
                          current_document, read_current, validate_release, write_manifest, _safe_path)


DEFAULT_ROOT = Path("/mnt/storage/moenotes-assets")
DEFAULT_KEEP = 3
DEFAULT_MAX_FILES = 500_000
DEFAULT_MAX_BYTES = 300 * 1024 * 1024 * 1024
CURRENT_LINK_NAME = "current"
LINKS_NAME = "links.json"
LINKS_FORMAT = "moenotes.site-links/1"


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
    want_chown = uid is not None or gid is not None or serve_gid is not None
    if frozen:
        target_uid = 0 if want_chown else -1
        target_gid = serve_gid if serve_gid is not None else (gid if gid is not None else -1)
    else:
        target_uid = uid if uid is not None else -1
        target_gid = gid if gid is not None else -1

    def fix_owner(path: Path, current: os.stat_result) -> None:
        if not want_chown:
            return
        if ((target_uid != -1 and current.st_uid != target_uid)
                or (target_gid != -1 and current.st_gid != target_gid)):
            os.chown(path, target_uid, target_gid)

    for path in files:
        current = path.lstat()
        fix_owner(path, current)
        # Hardlinked blobs shared with store-cache stay readable by both nginx (www-data) and store-pull.
        mode = (0o444 if current.st_nlink > 1 else 0o440) if frozen else 0o660
        if stat.S_IMODE(current.st_mode) != mode:
            path.chmod(mode)
    for path in reversed(directories + [root]):
        current = path.lstat()
        fix_owner(path, current)
        mode = 0o550 if frozen else 0o2770
        if stat.S_IMODE(current.st_mode) != mode:
            path.chmod(mode)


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


def _summary(root: Path, args: argparse.Namespace, revision: str,
             *, inode_cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> dict:
    return validate_release(root, expected_revision=revision, max_files=args.max_files,
                            max_bytes=args.max_bytes, inode_cache=inode_cache)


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


def _update_current_symlink(root: Path, revision: str) -> str | None:
    """Atomically point `<root>/current` at the active site directory (`versions/<rev>/<siteRoot>`)."""
    version = root / RELEASES_NAME / revision
    build_path = version / "build.json"
    if build_path.is_symlink() or not build_path.is_file():
        return None
    try:
        build = json.loads(build_path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    site_root = build.get("siteRoot") if isinstance(build, dict) else None
    if not isinstance(site_root, str) or not site_root:
        return None
    clean_site_root = _safe_path(site_root)
    target_dir = version.joinpath(*clean_site_root.split("/"))
    if target_dir.is_symlink() or not target_dir.is_dir():
        return None
    if not target_dir.resolve().is_relative_to(version.resolve()):
        raise ManifestError(f"Release siteRoot escapes version directory: {site_root}")
    rel_target = f"{RELEASES_NAME}/{revision}/{clean_site_root}"
    link_path = root / CURRENT_LINK_NAME
    tmp_path = root / f".{CURRENT_LINK_NAME}.tmp.{os.getpid()}"
    try:
        if tmp_path.is_symlink() or tmp_path.exists():
            tmp_path.unlink()
        os.symlink(rel_target, tmp_path)
        os.replace(tmp_path, link_path)
        _fsync_directory(root)
    except OSError:
        if tmp_path.is_symlink() or tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if os.name == "nt":
            return None
        raise
    return rel_target


def _publish_locked(root: Path, revision: str, args: argparse.Namespace,
                    *, inode_cache: dict[tuple[int, int], tuple[int, str]] | None = None) -> dict:
    current = read_current(root)
    staging = root / "incoming" / revision
    version = root / RELEASES_NAME / revision
    upload_frozen = False
    if _version_directory(version):
        summary = _summary(version, args, revision, inode_cache=inode_cache)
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
            summary = _summary(staging, args, revision, inode_cache=inode_cache)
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
        if not (root / CURRENT_LINK_NAME).is_symlink():
            _update_current_symlink(root, revision)
        return {"published": False, "revision": revision, "generation": current["generation"], "removed": []}
    generation = current["generation"] + 1 if current else 1
    pointer = current_document(summary, generation)
    _atomic_write(root / CURRENT_NAME, (json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n").encode())
    current_target = _update_current_symlink(root, revision)
    removed = _prune_versions(root, revision, args.keep)
    result = {"published": True, "revision": revision, "generation": generation, "removed": removed}
    if current_target is not None:
        result["current_target"] = current_target
    return result


def publish(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root, create=True)
    _real_directory(root / "incoming", create=True)
    _real_directory(root / RELEASES_NAME, create=True)
    revision = _revision(args.revision)
    with _publish_lock(root):
        return _publish_locked(root, revision, args)


def _staging_id(value: str) -> str:
    if not (16 <= len(value) <= 64) or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("invalid staging id")
    return value


_CONTENT_ADDRESSED_NAME = re.compile(r"([0-9a-f]{64})(?:\.[a-z0-9]+(?:\.[a-z0-9]+)?)?")


def _content_addressed_sha(path: Path) -> str | None:
    match = _CONTENT_ADDRESSED_NAME.fullmatch(path.name)
    if match and path.parent.name == match.group(1)[:2]:
        return match.group(1)
    return None


def _read_links(staging: Path) -> dict:
    links_path = staging / LINKS_NAME
    if links_path.is_symlink() or not links_path.is_file():
        raise ManifestError("Missing delta links.json")
    try:
        document = json.loads(links_path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError("Invalid delta links.json") from error
    if not isinstance(document, dict) or document.get("format") != LINKS_FORMAT or not isinstance(document.get("links"), dict):
        raise ManifestError("Invalid delta links.json")
    return document


def _read_delta_build(staging: Path) -> tuple[bytes, dict]:
    path = staging / "build.json"
    if path.is_symlink() or not path.is_file():
        raise ManifestError("Missing delta build.json")
    try:
        raw = path.read_bytes()
        document = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError("Invalid delta build.json") from error
    if not isinstance(document, dict) or not isinstance(document.get("siteRoot"), str) or not document["siteRoot"]:
        raise ManifestError("Invalid delta build.json")
    try:
        _safe_path(document["siteRoot"])
    except ManifestError as error:
        raise ManifestError("Invalid delta build.json") from error
    return raw, document


def _unchanged_delta(root: Path, staging: Path, current: dict, links_document: dict,
                     build_bytes: bytes, files: list[Path]) -> bool:
    version = root / current["version_path"]
    if version.is_symlink() or not version.is_dir():
        return False
    old_build = version / "build.json"
    if old_build.is_symlink() or not old_build.is_file():
        return False
    try:
        if old_build.read_bytes() != build_bytes:
            return False
    except OSError:
        return False
    nonlinks = []
    for path in files:
        relative = path.relative_to(staging).as_posix()
        if relative == LINKS_NAME:
            continue
        old_path = version.joinpath(*relative.split("/"))
        if old_path.is_symlink() or not old_path.is_file():
            return False
        try:
            if old_path.read_bytes() != path.read_bytes():
                return False
        except OSError:
            return False
        nonlinks.append(relative)
    links = links_document["links"]
    if len(links) + len(nonlinks) != current["file_count"]:
        return False
    site_root = json.loads(build_bytes)["siteRoot"]
    index_relative = f"{site_root}/index.json"
    if index_relative in nonlinks:
        try:
            index = json.loads((staging.joinpath(*index_relative.split("/"))).read_bytes())
            if not isinstance(index, dict):
                return False
            if "files" not in index:
                # Slim index.json omits per-path hashes; exact non-link bytes and file_count were checked above.
                return True
            file_hashes = index.get("files")
            if not isinstance(file_hashes, dict):
                return False
            expected = {f"{site_root}/{name}" for name in file_hashes}
            actual_links = set(links)
            if actual_links != expected - set(nonlinks):
                return False
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
            return False
    return True


def _assemble_links(root: Path, staging: Path, store_cache: Path, *,
                    document: dict | None = None) -> tuple[int, dict[tuple[int, int], tuple[int, str]]]:
    links_path = staging / LINKS_NAME
    if document is None:
        document = _read_links(staging)
    store_root = store_cache.resolve()
    staging_root = staging.resolve()
    linked = 0
    inode_cache: dict[tuple[int, int], tuple[int, str]] = {}
    for dest_rel, src_rel in sorted(document["links"].items()):
        dest_clean = _safe_path(dest_rel)
        src_clean = _safe_path(src_rel)
        if not src_clean.startswith("store/"):
            raise ManifestError(f"Delta link source must live under store/: {src_clean}")
        src = store_root.joinpath(*src_clean.split("/"))
        if src.is_symlink() or not src.is_file() or not src.resolve().is_relative_to(store_root):
            raise ManifestError(f"Missing store-cache blob for delta link: {src_clean}")
        dst = staging_root.joinpath(*dest_clean.split("/"))
        if not dst.resolve().is_relative_to(staging_root):
            raise ManifestError(f"Delta link destination escapes staging: {dest_clean}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_stat = src.stat()
        sha = _content_addressed_sha(src)
        if sha is not None and src_stat.st_ino != 0:
            inode_cache[(src_stat.st_dev, src_stat.st_ino)] = (src_stat.st_size, sha)
        if dst.exists():
            if dst.is_symlink() or not dst.is_file():
                raise ManifestError(f"Unexpected existing target at delta link: {dest_clean}")
            dst_stat = dst.stat()
            if dst_stat.st_ino != src_stat.st_ino or dst_stat.st_dev != src_stat.st_dev:
                raise ManifestError(f"Conflicting file at delta link: {dest_clean}")
            continue
        os.link(src, dst)
        linked += 1
    links_path.chmod(0o660)
    links_path.unlink()
    return linked, inode_cache


def publish_delta(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root, create=True)
    _real_directory(root / "incoming", create=True)
    _real_directory(root / RELEASES_NAME, create=True)
    store_cache = _real_directory(args.store_cache if args.store_cache else root / "store-cache")
    staging_id = _staging_id(args.revision)
    with _publish_lock(root):
        staging = root / "incoming" / staging_id
        if not _version_directory(staging):
            raise RuntimeError("missing staged delta release")
        _remove_store_lock(staging)
        links_document = _read_links(staging)
        build_bytes, _ = _read_delta_build(staging)
        current = read_current(root)
        if current is not None:
            _, staged_files = _tree(staging)
            if _unchanged_delta(root, staging, current, links_document, build_bytes, staged_files):
                _discard_upload(staging)
                return {"published": False, "unchanged": True, "revision": current["revision"],
                        "generation": current["generation"], "linked_files": 0, "removed": []}
        linked, inode_cache = _assemble_links(root, staging, store_cache, document=links_document)
        manifest = write_manifest(
            staging,
            source=args.source or "delta",
            entrypoint="build.json",
            max_files=args.max_files,
            max_bytes=args.max_bytes,
            inode_cache=inode_cache,
        )
        revision = manifest["revision"]
        target_staging = root / "incoming" / revision
        if target_staging != staging:
            if _version_directory(target_staging):
                _discard_upload(target_staging)
            os.replace(staging, target_staging)
        result = _publish_locked(root, revision, args, inode_cache=inode_cache)
        result["linked_files"] = linked
        return result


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
    parser.add_argument("command", choices=("publish", "publish-delta", "status", "prune"))
    parser.add_argument("revision", nargs="?", help="SHA-256 release revision for publish or staging id for publish-delta")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--store-cache", type=Path, default=None)
    parser.add_argument("--source", default="delta")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--upload-owner", default=None)
    parser.add_argument("--upload-group", default=None)
    parser.add_argument("--serve-group", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command in ("publish", "publish-delta") and args.revision is None:
        print(f"{args.command} requires a revision or staging id", file=sys.stderr)
        return 2
    try:
        if args.command == "publish":
            result = publish(args)
        elif args.command == "publish-delta":
            result = publish_delta(args)
        elif args.command == "status":
            result = status(args)
        else:
            result = prune(args)
    except (KeyError, ManifestError, OSError, RuntimeError, ValueError) as error:
        print(f"asset publication aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
