"""Publish a staged link-manifest delta in place on the asset host."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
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
    from .protocol import (CURRENT_NAME, MANIFEST_NAME, ManifestError, _atomic_write, _fsync_directory,
                           _safe_path, delta_digest, read_current)
except ImportError:
    from protocol import (CURRENT_NAME, MANIFEST_NAME, ManifestError, _atomic_write, _fsync_directory,
                          _safe_path, delta_digest, read_current)


DEFAULT_ROOT = Path("/mnt/storage/moenotes-assets")
DEFAULT_MAX_FILES = 2_000_000
DEFAULT_MAX_BYTES = 300 * 1024 * 1024 * 1024
CURRENT_LINK_NAME = "current"
LINKS_NAME = "links.json"
LINKS_FORMAT = "moenotes.site-links/1"


def _real_directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError(f"expected directory: {path}")
    return path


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


def _staging_id(value: str) -> str:
    if not (16 <= len(value) <= 64) or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("invalid staging id")
    return value


def _parse_links(raw: bytes) -> dict:
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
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


LIVE_DIR_NAME = "current"
LIVE_BUILD_NAME = "site-build.json"
LIVE_STATE_NAME = ".publish-state.json"


def _live_identity(owner: str | None, group: str | None, serve_group: str | None) -> tuple[int | None, int | None, int | None]:
    uid = pwd.getpwnam(owner).pw_uid if owner and pwd else None
    gid = grp.getgrnam(group).gr_gid if group and grp else None
    sgid = grp.getgrnam(serve_group).gr_gid if serve_group and grp else None
    return uid, gid, sgid


def _apply_live_perm(target: Path, directory: bool, ids: tuple[int | None, int | None, int | None]) -> None:
    uid, gid, sgid = ids
    st = target.lstat()
    # Files hardlinked from store-cache share their inode with the persistent store: keep that inode in
    # upload_owner:upload_group (never move its gid to serve_group) while 0644 still lets nginx read via other.
    shared_inode = not directory and st.st_nlink > 1
    want_mode = 0o2755 if directory else 0o644
    if stat.S_IMODE(st.st_mode) != want_mode:
        target.chmod(want_mode)
    if getattr(os, "geteuid", lambda: -1)() == 0 and (uid is not None or gid is not None or sgid is not None):
        want_uid = uid if uid is not None else -1
        want_gid = gid if shared_inode else (sgid if sgid is not None else gid)
        want_gid = want_gid if want_gid is not None else -1
        if (want_uid != -1 and st.st_uid != want_uid) or (want_gid != -1 and st.st_gid != want_gid):
            os.chown(target, want_uid, want_gid)


def _live_mkdir(target: Path, root: Path, ids: tuple[int | None, int | None, int | None]) -> None:
    missing = []
    cursor = target
    while cursor != root and not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    target.mkdir(parents=True, exist_ok=True)
    for path in reversed(missing):
        _apply_live_perm(path, True, ids)


def _load_live_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        document = json.loads(path.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return document if isinstance(document, dict) else {}


def _publish_live_delta(root: Path, staging: Path, store_cache: Path, args: argparse.Namespace) -> dict:
    """Update the single current/ directory in place from links.json without version snapshots."""
    build_raw, build_doc = _read_delta_build(staging)
    links_path = staging / LINKS_NAME
    if links_path.is_symlink() or not links_path.is_file():
        raise ManifestError("Missing delta links.json")
    try:
        links_raw = links_path.read_bytes()
    except OSError as error:
        raise ManifestError("Invalid delta links.json") from error
    links_document = _parse_links(links_raw)
    site_root = _safe_path(build_doc["siteRoot"])
    site_prefix = site_root + "/"
    links = {}
    for dest_rel, src_rel in links_document["links"].items():
        dest_clean = _safe_path(dest_rel)
        src_clean = _safe_path(src_rel)
        if not src_clean.startswith("store/"):
            raise ManifestError(f"Delta link source must live under store/: {src_clean}")
        if not dest_clean.startswith(site_prefix):
            raise ManifestError(f"Delta link is outside siteRoot: {dest_clean}")
        links[dest_clean[len(site_prefix):]] = src_clean
    nonlinks = {}
    for path in sorted(staging.rglob("*")):
        if path.is_symlink():
            raise ManifestError("Symlinks are not allowed in delta staging")
        if not path.is_file():
            continue
        rel = path.relative_to(staging).as_posix()
        if rel in (LINKS_NAME, "build.json", ".storage.lock"):
            continue
        clean = _safe_path(rel)
        if not clean.startswith(site_prefix):
            raise ManifestError(f"Non-link file outside siteRoot: {clean}")
        nonlinks[clean[len(site_prefix):]] = path
    nonlink_bytes = {rel: path.read_bytes() for rel, path in nonlinks.items()}
    total_files = len(links) + len(nonlinks)
    if total_files < 1 or total_files > args.max_files:
        raise ManifestError("Live release exceeds file budget")

    if links.keys() & nonlinks.keys():
        raise ManifestError("Overlapping link and metadata destinations")
    release_fingerprint = delta_digest(build_raw, links_raw, nonlink_bytes)
    if len(staging.name) == 64 and staging.name != release_fingerprint:
        raise ManifestError("Delta digest mismatch")
    pending = root / ".publish-pending.json"
    journal = json.loads(pending.read_bytes()) if pending.exists() else None
    if journal is not None and journal["revision"] != release_fingerprint:
        raise ManifestError("Resume pending delta before publishing another revision")

    ids = _live_identity(args.upload_owner, args.upload_group, args.serve_group)
    current_dir = root / CURRENT_LINK_NAME
    state_path = root / LIVE_STATE_NAME
    legacy_state_path = current_dir / LIVE_STATE_NAME
    legacy_state_migrated = False
    if state_path.is_file():
        prev_state = _load_live_state(state_path)
    elif legacy_state_path.is_file():
        prev_state = _load_live_state(legacy_state_path)
        legacy_state_migrated = True
    else:
        prev_state = {}
    raw_prev_paths = prev_state.get("paths", [])
    if not isinstance(raw_prev_paths, list) or not all(isinstance(item, str) for item in raw_prev_paths):
        raw_prev_paths = []
    prev_paths = set(raw_prev_paths)

    try:
        previous = read_current(root)
    except ManifestError:
        previous = None
    current_paths = set(links) | set(nonlinks)

    if (journal is None and args.command != "repair-delta" and previous is not None
            and previous["revision"] == release_fingerprint and previous["version_path"] == "current"
            and not legacy_state_migrated and state_path.is_file()
            and current_dir.is_dir() and not current_dir.is_symlink()
            and prev_state.get("fingerprint") == release_fingerprint
            and prev_paths == current_paths):
        outer_build = root / LIVE_BUILD_NAME
        build_ok = False
        if outer_build.is_file() and not outer_build.is_symlink():
            try:
                build_ok = outer_build.read_bytes() == build_raw
            except OSError:
                build_ok = False
        if build_ok:
            nonlinks_ok = True
            for rel, data in nonlink_bytes.items():
                target = current_dir.joinpath(*rel.split("/"))
                try:
                    st_dst = os.lstat(target)
                    if not stat.S_ISREG(st_dst.st_mode) or target.read_bytes() != data:
                        nonlinks_ok = False
                        break
                except OSError:
                    nonlinks_ok = False
                    break
            if nonlinks_ok:
                shutil.rmtree(staging, ignore_errors=True)
                return {"published": False, "unchanged": True, "revision": previous["revision"],
                        "generation": previous["generation"], "linked_files": 0,
                        "unchanged_files": len(links), "removed": 0}

    store_root = store_cache.resolve()
    src_info: dict[str, tuple[Path, os.stat_result]] = {}
    for src_clean in sorted(set(links.values())):
        src = store_root.joinpath(*src_clean.split("/"))
        try:
            st_src = os.lstat(src)
        except OSError as error:
            raise ManifestError(f"Missing store-cache blob for delta link: {src_clean}") from error
        if stat.S_ISLNK(st_src.st_mode) or not stat.S_ISREG(st_src.st_mode):
            raise ManifestError(f"Missing store-cache blob for delta link: {src_clean}")
        if not src.resolve().is_relative_to(store_root):
            raise ManifestError(f"Missing store-cache blob for delta link: {src_clean}")
        src_info[src_clean] = (src, st_src)

    total_bytes = (sum(src_info[src][1].st_size for src in links.values())
                   + sum(map(len, nonlink_bytes.values())))
    if total_bytes > args.max_bytes:
        raise ManifestError("Live release exceeds byte budget")
    device = root.stat().st_dev
    if any(st.st_dev != device for _, st in src_info.values()):
        raise ManifestError("Store and live site must share a filesystem")
    if journal is None:
        if shutil.disk_usage(root).free < sum(map(len, nonlink_bytes.values())) + len(links_raw):
            raise ManifestError("Insufficient space for publication metadata")
        journal = {"revision": release_fingerprint, "previous": previous,
                   "generation": previous["generation"] + 1 if previous else 1,
                   "remove": sorted(prev_paths - current_paths), "staging": staging.name}
        _atomic_write(pending, json.dumps(journal, sort_keys=True).encode())
    live = current_dir
    if live.is_symlink() or not live.exists() and (root / ".publish-migration").exists():
        # Build alongside the old release. Never move or mutate the rollback tree.
        current_dir = root / ".publish-migration"
    _real_directory(current_dir, create=True)
    _apply_live_perm(current_dir, True, ids)

    linked_new = 0
    unchanged = 0
    replaced_meta = 0
    for rel, src_clean in links.items():
        src, st_src = src_info[src_clean]
        dst = current_dir.joinpath(*rel.split("/"))
        try:
            st_dst = os.lstat(dst)
        except FileNotFoundError:
            st_dst = None
        if (st_dst is not None and not stat.S_ISLNK(st_dst.st_mode)
                and st_dst.st_ino == st_src.st_ino and st_dst.st_dev == st_src.st_dev):
            unchanged += 1
            continue
        _live_mkdir(dst.parent, current_dir, ids)
        tmp = dst.with_name(f".tmp-link-{os.getpid()}-{hash(rel) & 0xffffffff:x}")
        tmp.unlink(missing_ok=True)
        os.link(src, tmp)
        if os.name == "nt" and dst.exists():
            dst.chmod(0o666)
        _apply_live_perm(tmp, False, ids)
        os.replace(tmp, dst)
        linked_new += 1

    for rel in sorted(nonlink_bytes, key=lambda path: path == "index.json"):
        data = nonlink_bytes[rel]
        dst = current_dir.joinpath(*rel.split("/"))
        if dst.exists() and not dst.is_symlink() and dst.read_bytes() == data:
            continue
        _live_mkdir(dst.parent, current_dir, ids)
        _atomic_write(dst, data)
        _apply_live_perm(dst, False, ids)
        replaced_meta += 1

    outer_build = root / LIVE_BUILD_NAME
    build_changed = (outer_build.is_symlink() or not outer_build.is_file()
                     or outer_build.read_bytes() != build_raw)
    if build_changed:
        tmp = root / f".tmp-site-build-{os.getpid()}"
        tmp.unlink(missing_ok=True)
        tmp.write_bytes(build_raw)
        _apply_live_perm(tmp, False, ids)
        if os.name == "nt" and outer_build.exists():
            outer_build.chmod(0o666)
        os.replace(tmp, outer_build)

    if current_dir != live:
        if live.is_symlink():
            live.unlink()
        os.rename(current_dir, live)
        _fsync_directory(root)
    current_dir = live
    removed = 0
    need_state = (
        linked_new > 0 or replaced_meta > 0 or removed > 0 or build_changed
        or not state_path.is_file() or legacy_state_migrated
        or prev_state.get("fingerprint") != release_fingerprint
        or prev_paths != current_paths
    )
    if need_state:
        _atomic_write(state_path, json.dumps({
            "siteRoot": site_root,
            "fingerprint": release_fingerprint,
            "paths": sorted(current_paths),
        }, sort_keys=True).encode())
        if legacy_state_migrated:
            try:
                if legacy_state_path.is_file() or legacy_state_path.is_symlink():
                    if os.name == "nt":
                        legacy_state_path.chmod(0o666)
                    legacy_state_path.unlink()
            except OSError:
                pass

    if (previous is not None and previous.get("version_path") == "current"
            and previous["revision"] == release_fingerprint and not journal["remove"]
            and not build_changed and linked_new == 0 and replaced_meta == 0 and removed == 0):
        pending.unlink()
        shutil.rmtree(staging, ignore_errors=True)
        return {"published": False, "unchanged": True, "revision": previous["revision"],
                "generation": previous["generation"], "linked_files": 0,
                "unchanged_files": unchanged, "removed": 0}
    generation = journal["generation"]
    revision = release_fingerprint
    if "index.json" in nonlink_bytes:
        manifest_path = "current/index.json"
        manifest_sha = hashlib.sha256(nonlink_bytes["index.json"]).hexdigest()
    else:
        manifest_path = LIVE_BUILD_NAME
        manifest_sha = hashlib.sha256(build_raw).hexdigest()
    pointer = {
        "format": "moenotes.static-current/1",
        "revision": revision,
        "generation": generation,
        "version_path": "current",
        "manifest_path": manifest_path,
        "manifest_sha256": manifest_sha,
        "file_count": total_files,
        "total_bytes": total_bytes,
    }
    _atomic_write(root / CURRENT_NAME, (json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n").encode())
    for old_rel in journal["remove"]:
        if _is_safe_live_rel(old_rel) and old_rel not in current_paths:
            target = current_dir / old_rel
            if target.is_file() and not target.is_symlink():
                target.unlink()
                removed += 1
                cursor = target.parent
                while cursor != current_dir:
                    try:
                        cursor.rmdir()
                    except OSError:
                        break
                    cursor = cursor.parent
    pending.unlink()
    _fsync_directory(root)
    shutil.rmtree(staging, ignore_errors=True)
    return {"published": True, "revision": revision, "generation": generation,
            "linked_files": linked_new, "unchanged_files": unchanged, "updated_metadata": replaced_meta, "removed": removed}


def _is_safe_live_rel(rel: str) -> bool:
    try:
        _safe_path(rel)
        return rel != LIVE_STATE_NAME
    except ManifestError:
        return False


def publish_delta(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root, create=True)
    _real_directory(root / "incoming", create=True)
    with _publish_lock(root):
        pending = root / ".publish-pending.json"
        if pending.exists():
            journal = json.loads(pending.read_bytes())
            if journal["revision"] != args.revision and journal["staging"] != args.revision:
                interrupted = root / "incoming" / _staging_id(journal["staging"])
                _publish_live_delta(root, _real_directory(interrupted),
                                    _real_directory(args.store_cache or root / "store-cache"), args)
        staging = root / "incoming" / _staging_id(args.revision)
        if not staging.is_dir() or staging.is_symlink():
            raise RuntimeError("missing staged delta release")
        return _publish_live_delta(root, staging, _real_directory(args.store_cache or root / "store-cache"), args)


def status(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root)
    with _publish_lock(root):
        if (root / ".publish-pending.json").exists():
            return {"published": False, "valid": False, "pending": True}
        current = read_current(root)
        if current is None:
            return {"published": False, "revision": None}
        if current["version_path"] in ("current", "live"):
            live = root / "current"
            if not live.is_dir() or not ((live / "index.json").is_file()
                                         or (root / LIVE_BUILD_NAME).is_file()
                                         or (live / "build.json").is_file()):
                return {"published": False, **current, "valid": False}
            return {"published": True, **current, "valid": True}
        # Legacy read compatibility: old current.json points at versions/<rev>/manifest.json.
        version = root / current["version_path"]
        if version.is_symlink() or not version.is_dir():
            return {"published": False, **current, "valid": False}
        manifest = version / MANIFEST_NAME
        if manifest.is_symlink() or not manifest.is_file():
            return {"published": False, **current, "valid": False}
        try:
            raw = manifest.read_bytes()
            document = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"published": False, **current, "valid": False}
        if not isinstance(document, dict) or document.get("revision") != current["revision"]:
            return {"published": False, **current, "valid": False}
        file_count, total_bytes = document.get("file_count"), document.get("total_bytes")
        if (type(file_count) is not int or type(total_bytes) is not int or file_count < 1 or total_bytes < 0
                or file_count > getattr(args, "max_files", DEFAULT_MAX_FILES)
                or total_bytes > getattr(args, "max_bytes", DEFAULT_MAX_BYTES)):
            return {"published": False, **current, "valid": False}
        if hashlib.sha256(raw).hexdigest() != current["manifest_sha256"]:
            raise ManifestError("Current manifest digest mismatch")
        return {"published": True, **current, "valid": True}


def check_delta(args: argparse.Namespace) -> dict:
    root = _real_directory(args.root)
    with _publish_lock(root):
        pointer = read_current(root)
        if (pointer and pointer["version_path"] == "current" and pointer["revision"] == args.revision
                and not (root / ".publish-pending.json").exists() and (root / LIVE_STATE_NAME).is_file()
                and not (root / "current").is_symlink() and (root / LIVE_BUILD_NAME).is_file()):
            index = root / pointer["manifest_path"]
            if (index.is_file() and hashlib.sha256(index.read_bytes()).hexdigest() == pointer["manifest_sha256"]
                    and _load_live_state(root / LIVE_STATE_NAME).get("fingerprint") == args.revision):
                return {"unchanged": True, "published": False, "revision": args.revision,
                        "generation": pointer["generation"]}
        return {"unchanged": False}


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("publish-delta", "repair-delta", "check-delta", "status"))
    parser.add_argument("revision", nargs="?", help="SHA-256 staging id or revision for publish-delta")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--store-cache", type=Path, default=None)
    parser.add_argument("--source", default="delta")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--upload-owner", default=None)
    parser.add_argument("--upload-group", default=None)
    parser.add_argument("--serve-group", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command != "status" and args.revision is None:
        print(f"{args.command} requires a revision or staging id", file=sys.stderr)
        return 2
    try:
        if args.command in ("publish-delta", "repair-delta"):
            result = publish_delta(args)
        elif args.command == "status":
            result = status(args)
        else:
            result = check_delta(args)
    except (KeyError, ManifestError, OSError, RuntimeError, ValueError) as error:
        print(f"asset publication aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
