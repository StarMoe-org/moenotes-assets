"""Pull and push the persistent content-addressed updater store cache on the storage host."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _is_valid_known_hosts_line(line: str, host: str) -> bool:
    parts = line.split()
    if len(parts) < 3 or host not in parts[0].split(","):
        return False
    if parts[1] not in ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"):
        return False
    try:
        blob = base64.b64decode(parts[2], validate=True)
    except Exception:
        return False
    return parts[1].encode("ascii") in blob[:32]


def normalize_known_hosts(path: Path, host: str) -> None:
    """Normalize CNB dotenv-imported known_hosts and validate OpenSSH key structure."""
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1].strip()
    if raw and " " not in raw and "\t" not in raw:
        try:
            decoded = base64.b64decode(raw, validate=True).decode("utf-8", errors="strict").strip()
            if "ssh-" in decoded or "ecdsa-" in decoded:
                raw = decoded
        except Exception:
            pass
    lines = []
    for line in raw.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if len(item) >= 2 and item[0] == item[-1] and item[0] in ("'", '"'):
            item = item[1:-1].strip()
        if item.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")):
            item = f"{host} {item}"
        if _is_valid_known_hosts_line(item, host):
            lines.append(item)
        else:
            parts = item.split()
            print(f"[store-cache] ignoring malformed known_hosts line: parts={len(parts)} "
                  f"host={parts[0] if parts else '?'} type={parts[1] if len(parts) > 1 else '?'} "
                  f"key_len={len(parts[2]) if len(parts) > 2 else 0}", file=sys.stderr, flush=True)
    if not lines:
        pinned = os.environ.get("MOENOTES_ASSET_DEPLOY_HOST_KEY", "").strip()
        if pinned and _is_valid_known_hosts_line(pinned, host):
            lines.append(pinned)
            print("[store-cache] using pinned MOENOTES_ASSET_DEPLOY_HOST_KEY", file=sys.stderr, flush=True)
    if lines:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        os.chmod(path, 0o600)
        parts = lines[0].split()
        print(f"[store-cache] known_hosts entries={len(lines)} first_host={parts[0]} "
              f"key_type={parts[1]} key_len={len(parts[2])}", file=sys.stderr, flush=True)


def _direct_store_access() -> bool:
    """Use unrestricted root rsync directly instead of the store-pull/store-push forced commands."""
    return os.environ.get("MOENOTES_STORE_RSYNC_DIRECT") == "1"


def _pull_rsarg() -> list[str]:
    return [] if _direct_store_access() else ["--rsync-path=store-pull"]


def _push_rsarg() -> list[str]:
    return [] if _direct_store_access() else ["--rsync-path=store-push"]


def _remote_target(args: argparse.Namespace, rel: str) -> str:
    if _direct_store_access():
        base = os.environ.get("MOENOTES_STORE_REMOTE_ROOT", "/mnt/storage/moenotes-assets/store-cache").rstrip("/")
        return f"{args.user}@{args.host}:{base}/{rel.lstrip('./')}" if rel not in ("./", "") else f"{args.user}@{args.host}:{base}/"
    return f"{args.user}@{args.host}:{rel}"


def _ssh_cmd(args: argparse.Namespace) -> str:
    parts = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes"]
    if args.identity:
        parts += ["-i", str(args.identity)]
    if args.known_hosts:
        parts += ["-o", f"UserKnownHostsFile={args.known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null"]
    if args.port != 22:
        parts += ["-p", str(args.port)]
    return " ".join(shlex.quote(p) for p in parts)


def _run(command: list[str]) -> None:
    started = time.monotonic()
    result = subprocess.run(command, check=False)
    elapsed = int(time.monotonic() - started)
    if result.returncode != 0:
        raise RuntimeError(f"rsync failed (exit={result.returncode}, elapsed_s={elapsed})")
    print(f"[store-cache] rsync ok elapsed_s={elapsed}", file=sys.stderr, flush=True)


def pull(args: argparse.Namespace) -> None:
    store = args.store.resolve()
    store.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rsync",
        "-rltp",
        "--partial",
        "--info=stats2",
        *_pull_rsarg(),
        "-e",
        _ssh_cmd(args),
        _remote_target(args, "./"),
        str(store) + os.sep,
    ]
    print(f"[store-cache] pulling persistent store from {args.host} -> {store}", file=sys.stderr, flush=True)
    _run(cmd)


_MEDIA_EXT = {
    "image/png": "png",
    "image/webp": "webp",
    "application/x-moenotes-rgba-delta-v1": "rgba.z",
    "application/json": "json",
    "application/gzip": "gz",
    "text/plain; charset=utf-8": "sus",
    "application/x-cri-acb": "acb",
    "text/javascript": "js",
    "application/wasm": "wasm",
    "audio/mp4": "m4a",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "application/octet-stream": "bin",
}


def _blob_relpath(ref: object) -> str | None:
    if not isinstance(ref, dict):
        return None
    sha = ref.get("sha256")
    ext = _MEDIA_EXT.get(ref.get("media_type"))
    if isinstance(sha, str) and len(sha) == 64 and ext:
        return f"store/{sha[:2]}/{sha}.{ext}"
    return None


def _collect_meta_blobs(store: Path) -> list[str]:
    """Collect the exact small store blobs needed for music/site generation (~85 MB) without scanning store/."""
    needed: set[str] = set()

    def add_ref(ref: object) -> None:
        rel = _blob_relpath(ref)
        if rel is not None:
            needed.add(rel)

    jackets_ptr = store / "published" / "jackets" / "current.json"
    if jackets_ptr.is_file():
        rev = json.loads(jackets_ptr.read_bytes()).get("revision")
        rev_file = store / "published" / "jackets" / "versions" / f"{rev}.json" if rev else None
        if rev_file and rev_file.is_file():
            doc = json.loads(rev_file.read_bytes())
            for scope in doc.get("languages", {}).values():
                for entry in scope.get("entries", {}).values():
                    music = entry.get("music")
                    if isinstance(music, dict):
                        add_ref(music.get("file"))

    scores_ptr = store / "published" / "scores" / "current.json"
    if scores_ptr.is_file():
        rev = json.loads(scores_ptr.read_bytes()).get("revision")
        rev_file = store / "published" / "scores" / "versions" / f"{rev}.json" if rev else None
        if rev_file and rev_file.is_file():
            doc = json.loads(rev_file.read_bytes())
            for scope in doc.get("languages", {}).values():
                document = scope.get("document")
                if isinstance(document, dict):
                    add_ref(document.get("file"))
                    for ref in (document.get("replay_files") or {}).values():
                        add_ref(ref)
                for fact in (scope.get("facts") or {}).values():
                    if isinstance(fact, dict):
                        add_ref(fact.get("file"))
                for entry in (scope.get("entries") or {}).values():
                    asset = entry.get("asset") if isinstance(entry, dict) else None
                    if isinstance(asset, dict):
                        add_ref(asset.get("raw"))
                        for ref in (asset.get("files") or {}).values():
                            add_ref(ref)

    deck_state = store / "state" / "deck"
    if deck_state.is_dir():
        for path in sorted(deck_state.rglob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                doc = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict):
                record = doc.get("record") if isinstance(doc.get("record"), dict) else doc
                add_ref(record.get("file"))

    return sorted(rel for rel in needed if not (store / rel).is_file())


def _collect_recognition_blobs(store: Path) -> list[str]:
    """Collect the store blobs of the published Member/Snap card thumbnails (no store/ scan)."""
    pointer = store / "published" / "assets" / "current.json"
    if not pointer.is_file():
        return []
    try:
        revision = json.loads(pointer.read_bytes()).get("revision")
    except (OSError, ValueError):
        raise RuntimeError("published assets pointer is unreadable") from None
    if not isinstance(revision, str) or len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
        raise RuntimeError("published assets pointer is invalid")
    version_file = store / "published" / "assets" / "versions" / f"{revision}.json"
    if not version_file.is_file():
        raise RuntimeError(f"published assets version is missing: {revision}")
    try:
        raw = version_file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != revision:
            raise RuntimeError("published assets version digest mismatch")
        document = json.loads(raw)
    except (OSError, ValueError):
        raise RuntimeError("published assets version is unreadable") from None
    languages = document.get("languages")
    if not isinstance(languages, dict):
        raise RuntimeError("published assets version has no languages")
    needed: set[str] = set()
    targets = {"MemberCard": ("member_thumbnail", "square.webp"),
               "SupportCard": ("snap_thumbnail", "snap_thumbnail.webp")}
    for scope in languages.values():
        if not isinstance(scope, dict) or not isinstance(scope.get("entries"), dict):
            continue
        for key, entry in scope["entries"].items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            parts = key.split("/")
            if len(parts) != 3 or parts[0] not in targets or parts[2] != targets[parts[0]][0]:
                continue
            files = entry.get("files")
            if not isinstance(files, dict):
                continue
            rel = _blob_relpath(files.get(targets[parts[0]][1]))
            if rel is not None and rel.startswith("store/") and rel not in needed and not (store / rel).is_file():
                needed.add(rel)
    return sorted(needed)


_HEAVY_COMPANION_SUFFIXES = {
    "m4a", "webm", "mp4", "png", "jpg", "jpeg", "webp", "moc3", "motion3",
    "physics3", "pose3", "onnx", "wasm", "bin", "gz", "br",
}


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _active_companions_revision(store: Path) -> str | None:
    pointer = store / "published" / "companions" / "current.json"
    if pointer.is_file():
        try:
            document = json.loads(pointer.read_bytes())
            revision = document.get("revision") if isinstance(document, dict) else None
        except (OSError, ValueError):
            raise RuntimeError("published companions pointer is unreadable") from None
        if not _valid_sha(revision):
            raise RuntimeError("published companions pointer is invalid")
        return revision
    root_pointer = store / "published" / "root" / "current.json"
    if not root_pointer.is_file():
        return None
    try:
        pointer_doc = json.loads(root_pointer.read_bytes())
        revision = pointer_doc.get("revision") if isinstance(pointer_doc, dict) else None
        if not _valid_sha(revision):
            raise RuntimeError("published root pointer is invalid")
        version_file = store / "published" / "root" / "versions" / f"{revision}.json"
        raw = version_file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != revision:
            raise RuntimeError("published root version digest mismatch")
        version_doc = json.loads(raw)
        collections = version_doc.get("collections") if isinstance(version_doc, dict) else None
        if not isinstance(collections, dict):
            raise RuntimeError("published root version is invalid")
        companions = collections.get("companions")
        if companions is None:
            return None
        if not _valid_sha(companions):
            raise RuntimeError("published root companions revision is invalid")
        return companions
    except (OSError, ValueError):
        raise RuntimeError("published root pointer is unreadable") from None


def _companion_metadata_selected(name: str, size: int | None) -> bool:
    base = name[:-3] if name.endswith((".gz", ".br")) else name
    leaf = base.rsplit("/", 1)[-1]
    suffix = leaf.rsplit(".", 1)[-1].lower() if "." in leaf else ""
    rel = base[3:] if base.startswith("jp/") else base
    if rel.startswith("assets/"):
        if suffix not in {"json", "glsl", "txt", "css", "js", "mjs", "map", "svg"}:
            return False
        return size is None or size <= 2_000_000
    if rel in {"stories.json", "models.json", "charts.json"} or name in {"build.json", "recognition/current.json"}:
        return True
    if rel.startswith(("stories/", "models/")) or name.startswith("songs/"):
        return True
    if suffix in _HEAVY_COMPANION_SUFFIXES:
        return False
    return size is None or size <= 2_000_000


def _collect_companion_meta_blobs(store: Path) -> list[str]:
    """Collect only lightweight companion manifests/models/pages via --files-from.

    Companion media blobs stay remote: incremental story staging carries them by SHA-256 reference and
    publish-delta hardlinks them straight from the remote store-cache.
    """
    revision = _active_companions_revision(store)
    if revision is None:
        return []
    version_file = store / "published" / "companions" / "versions" / f"{revision}.json"
    if not version_file.is_file():
        raise RuntimeError(f"published companions version is missing: {revision}")
    try:
        raw = version_file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != revision:
            raise RuntimeError("published companions version digest mismatch")
        document = json.loads(raw)
    except (OSError, ValueError):
        raise RuntimeError("published companions version is unreadable") from None
    if not isinstance(document, dict) or document.get("format") != "moenotes.companions/1":
        raise RuntimeError("published companions version has an unsupported format")
    files = document.get("files")
    if not isinstance(files, dict):
        raise RuntimeError("published companions version has no file map")
    sizes = document.get("sizes")
    if sizes is not None and (not isinstance(sizes, dict) or set(sizes) != set(files)):
        raise RuntimeError("published companions version has an invalid size map")
    needed: set[str] = set()
    for name, sha in files.items():
        if not isinstance(name, str) or not _valid_sha(sha):
            raise RuntimeError("published companions version has an invalid file entry")
        size = sizes.get(name) if sizes is not None else None
        if size is not None and (type(size) is not int or size < 0):
            raise RuntimeError("published companions version has an invalid file size")
        if not _companion_metadata_selected(name, size):
            continue
        rel = f"store/companions/{sha[:2]}/{sha}"
        if not (store / rel).is_file():
            needed.add(rel)
    return sorted(needed)


# Store directly in store-cache root: restricted rrsync does not create non-existent parent directories.
_ARCHIVE_REL = "state-archive.tar.gz"
_ARCHIVE_PTR_REL = "state-archive.json"
_STATE_MEMBER_RE = re.compile(r"^state/(?:[a-z]+/[0-9a-f]{64}|player-build-fingerprint)\.json$")


def _build_state_archive(store: Path, dest: Path) -> tuple[str, int]:
    """Write all immutable state checkpoints and player fingerprint into a gzip tar archive."""
    import io
    import tarfile
    members = sorted(store.glob("state/*/*.json")) + [store / "state" / "player-build-fingerprint.json"]
    state_root = (store / "state").resolve()
    with tarfile.open(dest, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for path in members:
            if not path.is_file() or path.is_symlink():
                continue
            name = path.relative_to(store).as_posix()
            if not _STATE_MEMBER_RE.match(name):
                continue
            if not path.resolve().is_relative_to(state_root):
                continue
            data = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            import io
            archive.addfile(info, io.BytesIO(data))
    raw = dest.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _unpack_state_archive(store: Path, archive_path: Path, expected_sha256: str, expected_bytes: int) -> int:
    """Verify the downloaded archive and extract missing immutable checkpoints into state/."""
    import tarfile
    raw_sha = hashlib.sha256()
    total_bytes = 0
    with open(archive_path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            raw_sha.update(chunk)
            total_bytes += len(chunk)
    if raw_sha.hexdigest() != expected_sha256 or total_bytes != expected_bytes:
        raise RuntimeError("state archive sha256/size mismatch")
    extracted = 0
    state_root = (store / "state").resolve()
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            if not member.isfile() or not _STATE_MEMBER_RE.match(member.name):
                continue
            parts = member.name.split("/")
            target = (store / parts[0] / parts[1] / parts[2]) if parts[1] != "player-build-fingerprint.json" else (store / "state" / parts[1])
            target_resolved = target.resolve()
            if not target_resolved.is_relative_to(state_root):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = archive.extractfile(member)
            if src is None:
                continue
            data = src.read(member.size)
            is_fingerprint = parts[1] == "player-build-fingerprint.json"
            if not is_fingerprint and target.is_file():
                continue
            tmp = target.with_name(target.name + f".tmp{os.getpid()}")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            extracted += 1
    return extracted


def _rsync_file_run(command: list[str]) -> bool:
    """Run an rsync single-file command without raising, returning whether it succeeded."""
    result = subprocess.run(command, check=False, capture_output=True)
    return result.returncode == 0


def _try_pull_state_archive(store: Path, args: argparse.Namespace, ssh: str, work_dir: Path) -> bool:
    """Fetch the archived state bundle if present. Returns True when local state/ is populated from it."""
    work_dir.mkdir(parents=True, exist_ok=True)
    ptr_local = work_dir / "state-archive.json"
    ptr_cmd = [
        "rsync", "-rltp", *_pull_rsarg(), "-e", ssh,
        _remote_target(args, _ARCHIVE_PTR_REL), str(ptr_local),
    ]
    if not _rsync_file_run(ptr_cmd) or not ptr_local.is_file():
        return False
    try:
        ptr = json.loads(ptr_local.read_bytes())
        sha = ptr["sha256"]
        size = int(ptr["bytes"])
        if not isinstance(sha, str) or len(sha) != 64 or size <= 0 or size > 8 * (1 << 30):
            return False
    except Exception:
        return False
    archive_local = work_dir / "state-archive.tar.gz"
    archive_local.unlink(missing_ok=True)
    arc_cmd = [
        "rsync", "-rltp", "--partial", *_pull_rsarg(), "-e", ssh,
        _remote_target(args, _ARCHIVE_REL), str(archive_local),
    ]
    if not _rsync_file_run(arc_cmd) or not archive_local.is_file():
        return False
    count = _unpack_state_archive(store, archive_local, sha, size)
    print(f"[store-cache] restored {count} state checkpoints from archive ({size} bytes)", file=sys.stderr, flush=True)
    return True


def _push_state_archive(store: Path, args: argparse.Namespace, ssh: str) -> None:
    """Merge remote state archive into local state/, then publish a fresh archive plus its pointer."""
    with tempfile.TemporaryDirectory(prefix="store-state-archive-") as tmp:
        tmp_dir = Path(tmp)
        # Merge checkpoints already published by another concurrent runner so our archive does not drop them.
        try:
            remote_ptr = tmp_dir / "remote-state-archive.json"
            ptr_cmd = ["rsync", "-rltp", *_pull_rsarg(), "-e", ssh,
                       _remote_target(args, _ARCHIVE_PTR_REL), str(remote_ptr)]
            remote_arc = tmp_dir / "remote-state-archive.tar.gz"
            arc_cmd = ["rsync", "-rltp", "--partial", *_pull_rsarg(), "-e", ssh,
                       _remote_target(args, _ARCHIVE_REL), str(remote_arc)]
            if _rsync_file_run(ptr_cmd) and remote_ptr.is_file():
                ptr = json.loads(remote_ptr.read_bytes())
                if _rsync_file_run(arc_cmd) and remote_arc.is_file():
                    _unpack_state_archive(store, remote_arc, str(ptr["sha256"]), int(ptr["bytes"]))
        except Exception as error:
            print(f"[store-cache] could not merge previous state archive ({type(error).__name__}); continuing with local state", file=sys.stderr, flush=True)
        archive_local = tmp_dir / "state-archive.tar.gz"
        sha, size = _build_state_archive(store, archive_local)
        ptr_local = tmp_dir / "state-archive.json"
        ptr_local.write_text(json.dumps({"sha256": sha, "bytes": size}, sort_keys=True) + "\n", encoding="utf-8")
        stage = tmp_dir / "upload"
        (stage / "metadata").mkdir(parents=True)
        shutil.copyfile(archive_local, stage / _ARCHIVE_REL)
        shutil.copyfile(ptr_local, stage / _ARCHIVE_PTR_REL)
        # Upload archive first, then pointer so readers never see a pointer without its archive bytes.
        arc_cmd = [
            "rsync", "-rltp", "--partial", "--checksum", *_push_rsarg(), "-e", ssh,
            str(archive_local), _remote_target(args, _ARCHIVE_REL),
        ]
        _run(arc_cmd)
        ptr_cmd = [
            "rsync", "-rltp", "--checksum", *_push_rsarg(), "-e", ssh,
            str(ptr_local), _remote_target(args, _ARCHIVE_PTR_REL),
        ]
        _run(ptr_cmd)


def pull_meta(args: argparse.Namespace) -> None:
    """Pull only lightweight metadata: published/, archived (or loose) state/, and referenced small store blobs."""
    store = args.store.resolve()
    store.mkdir(parents=True, exist_ok=True)
    ssh = _ssh_cmd(args)
    used_archive = False
    if os.environ.get("MOENOTES_STORE_CACHE_NO_ARCHIVE") != "1":
        with tempfile.TemporaryDirectory(prefix="pull-state-arc-") as probe:
            try:
                used_archive = _try_pull_state_archive(store, args, ssh, Path(probe))
            except Exception as error:
                print(f"[store-cache] state archive pull failed ({type(error).__name__}), falling back to loose state", file=sys.stderr, flush=True)
                used_archive = False
    # Step 1: pull published/ (and loose state/ only when no state archive was applied).
    meta_cmd = [
        "rsync",
        "-rltpz",
        "--partial",
        "--info=stats2",
        *_pull_rsarg(),
        "--include=published/***",
    ]
    if not used_archive:
        meta_cmd.append("--include=state/***")
    meta_cmd += [
        "--exclude=*",
        "-e",
        ssh,
        _remote_target(args, "./"),
        str(store) + os.sep,
    ]
    print(f"[store-cache] pulling lightweight metadata (published{' + state' if not used_archive else ''}) from {args.host} -> {store}", file=sys.stderr, flush=True)
    _run(meta_cmd)
    # Step 2: pull the exact referenced music/replay/facts/score/jacket-thumb (and optionally
    # recognition card-thumbnail) blobs via --files-from (no store/ scan).
    missing = set(_collect_meta_blobs(store))
    missing.update(_collect_companion_meta_blobs(store))
    if getattr(args, "include_recognition_thumbs", False):
        missing.update(_collect_recognition_blobs(store))
    missing = sorted(rel for rel in missing if not (store / rel).is_file())
    if not missing:
        return
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as flist:
        flist.write("\n".join(missing) + "\n")
        flist_path = flist.name
    try:
        blobs_cmd = [
            "rsync",
            "-rltpz",
            "--partial",
            "--info=stats2",
            *_pull_rsarg(),
            f"--files-from={flist_path}",
            "-e",
            ssh,
            _remote_target(args, "./"),
            str(store) + os.sep,
        ]
        print(f"[store-cache] pulling {len(missing)} referenced metadata/thumbnail blobs from {args.host}", file=sys.stderr, flush=True)
        _run(blobs_cmd)
    finally:
        os.unlink(flist_path)


def push(args: argparse.Namespace) -> None:
    store = args.store.resolve()
    if not store.is_dir():
        raise RuntimeError(f"Store directory does not exist: {store}")
    ssh = _ssh_cmd(args)
    target = _remote_target(args, "./")
    use_archive = os.environ.get("MOENOTES_STORE_CACHE_NO_ARCHIVE") != "1"
    # Phase 1: push immutable store blobs first (skip already-present immutable files).
    # When pushing state via archive, exclude loose state/ so neither side walks 50k+ tiny checkpoint files on HDD.
    immutable_cmd = [
        "rsync",
        "-rltp",
        "--partial",
        "--ignore-existing",
        "--exclude=published/",
        "--exclude=tmp/",
        "--exclude=state/player-build-fingerprint.json",
    ]
    if use_archive:
        immutable_cmd.append("--exclude=state/")
    immutable_cmd += [
        "--info=stats2",
        *_push_rsarg(),
        "-e",
        ssh,
        str(store) + os.sep,
        target,
    ]
    print(f"[store-cache] pushing immutable store objects to {args.host}", file=sys.stderr, flush=True)
    _run(immutable_cmd)
    # Phase 2: push mutable pointers under published/ (and mutable player fingerprint state)
    # only after all referenced immutable objects exist remotely.
    fingerprint = store / "state" / "player-build-fingerprint.json"
    if fingerprint.is_file() and not fingerprint.is_symlink() and not use_archive:
        fp_cmd = [
            "rsync",
            "-rltp",
            "--checksum",
            "--include=player-build-fingerprint.json",
            "--exclude=*",
            "--info=stats2",
            *_push_rsarg(),
            "-e",
            ssh,
            str(fingerprint.parent) + os.sep,
            _remote_target(args, "state/"),
        ]
        print(f"[store-cache] pushing player fingerprint state to {args.host}", file=sys.stderr, flush=True)
        _run(fp_cmd)
    published = store / "published"
    if published.is_dir():
        ptr_cmd = [
            "rsync",
            "-rltp",
            "--checksum",
            "--info=stats2",
            *_push_rsarg(),
            "-e",
            ssh,
            str(published) + os.sep,
            _remote_target(args, "published/"),
        ]
        print(f"[store-cache] pushing published pointers to {args.host}", file=sys.stderr, flush=True)
        _run(ptr_cmd)
    if use_archive:
        print(f"[store-cache] pushing state checkpoint archive to {args.host}", file=sys.stderr, flush=True)
        _push_state_archive(store, args, ssh)
    # Always push loose mutable fingerprint so non-archive legacy readers also see fresh player state.
    fingerprint = store / "state" / "player-build-fingerprint.json"
    if fingerprint.is_file() and not fingerprint.is_symlink() and use_archive:
        fp_cmd = [
            "rsync", "-rltp", "--checksum", *_push_rsarg(), "-e", ssh,
            str(fingerprint), _remote_target(args, "state/player-build-fingerprint.json"),
        ]
        _run(fp_cmd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    commands = {}
    for name in ("pull", "pull-meta", "push"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--store", required=True, type=Path)
        cmd.add_argument("--host", required=True)
        cmd.add_argument("--user", default="moenotes-assets-deploy")
        cmd.add_argument("--port", type=int, default=22)
        cmd.add_argument("--identity", required=True, type=Path)
        cmd.add_argument("--known-hosts", required=True, type=Path)
        commands[name] = cmd
    commands["pull-meta"].add_argument(
        "--include-recognition-thumbs", action="store_true",
        help="also pull the exact MemberCard/*/square.webp and SupportCard/*/snap_thumbnail.webp store blobs")
    args = parser.parse_args(argv)
    if shutil.which("rsync") is None or shutil.which("ssh") is None:
        print("[store-cache] rsync and ssh are required", file=sys.stderr)
        return 2
    try:
        normalize_known_hosts(args.known_hosts, args.host)
        if args.command == "pull":
            pull(args)
        elif args.command == "pull-meta":
            pull_meta(args)
        else:
            push(args)
    except Exception as error:
        print(f"[store-cache] {args.command} failed: {error}", file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
