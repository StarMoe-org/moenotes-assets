"""Pull and push the persistent content-addressed updater store cache on the storage host."""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from collections.abc import Iterable, Mapping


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
    """Normalize CI-provided known_hosts and validate OpenSSH key structure."""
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
    parts = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]
    if args.identity:
        parts += ["-i", str(args.identity)]
    if args.known_hosts:
        parts += ["-o", f"UserKnownHostsFile={args.known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null"]
    if args.port != 22:
        parts += ["-p", str(args.port)]
    return " ".join(shlex.quote(p) for p in parts)


def _with_timeout(command: list[str]) -> list[str]:
    """Ensure every rsync invocation carries one --timeout=180 idle-I/O guard."""
    if not command or command[0] != "rsync" or "--timeout=180" in command:
        return command
    return [command[0], "--timeout=180", *command[1:]]


def _run(command: list[str]) -> None:
    started = time.monotonic()
    result = subprocess.run(_with_timeout(command), check=False)
    elapsed = int(time.monotonic() - started)
    if result.returncode != 0:
        raise RuntimeError(f"rsync failed (exit={result.returncode}, elapsed_s={elapsed})")
    print(f"[store-cache] rsync ok elapsed_s={elapsed}", file=sys.stderr, flush=True)


def pull(args: argparse.Namespace) -> None:
    store = args.store.resolve()
    store.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rsync",
        "-rltO",
        "--timeout=180",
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


def _tracker_file(store: Path, name: str) -> Path:
    return store / "tmp" / name


def _read_tracker(path: Path) -> set[str]:
    try:
        return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}
    except FileNotFoundError:
        return set()


def _write_tracker(path: Path, entries) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    values = sorted({entry for entry in entries if entry})
    path.write_text("\n".join(values) + ("\n" if values else ""), encoding="utf-8", newline="\n")


def _write_last_archive_sha(store: Path, sha: str) -> None:
    _write_tracker(_tracker_file(store, ".last-state-archive-sha256"), [sha])


def _read_last_archive_sha(store: Path) -> str | None:
    values = _read_tracker(_tracker_file(store, ".last-state-archive-sha256"))
    return next(iter(values)) if len(values) == 1 else None


def _active_published_versions(store: Path) -> set[str]:
    """Return relative paths of version manifests referenced by local published pointers."""
    active: set[str] = set()
    published = store / "published"
    root_rev: str | None = None
    root_ptr = published / "root" / "current.json"
    if root_ptr.is_file():
        try:
            doc = json.loads(root_ptr.read_bytes())
            rev = doc.get("revision") if isinstance(doc, dict) else None
            if _valid_sha(rev):
                root_rev = rev
                active.add(f"published/root/versions/{rev}.json")
        except (OSError, ValueError):
            pass
    if published.is_dir():
        for ptr in sorted(published.glob("*/current.json")):
            try:
                doc = json.loads(ptr.read_bytes())
                rev = doc.get("revision") if isinstance(doc, dict) else None
            except (OSError, ValueError):
                continue
            if _valid_sha(rev):
                active.add(f"published/{ptr.parent.name}/versions/{rev}.json")
    if root_rev is not None:
        root_ver = published / "root" / "versions" / f"{root_rev}.json"
        if root_ver.is_file():
            try:
                doc = json.loads(root_ver.read_bytes())
                collections = doc.get("collections") if isinstance(doc, dict) else None
            except (OSError, ValueError):
                collections = None
            if isinstance(collections, dict):
                for col, rev in collections.items():
                    if (isinstance(col, str) and col and "/" not in col and "\\" not in col
                            and col not in (".", "..") and _valid_sha(rev)):
                        active.add(f"published/{col}/versions/{rev}.json")
    return active


def _collect_active_published_versions(store: Path) -> list[str]:
    """Return active published version manifests that are not yet present locally."""
    return sorted(rel for rel in _active_published_versions(store) if not (store / rel).is_file())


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
_ARCHIVE_ALT_REL = "state-archive-next.tar.gz"
_ARCHIVE_PTR_REL = "state-archive.json"
_STATE_MEMBER_RE = re.compile(r"^state/(?:(?:[a-z]+|music-validation)/[0-9a-f]{64}|player-build-fingerprint)\.json$")


def _build_state_archive(store: Path, dest: Path) -> tuple[str, int]:
    """Write all immutable state checkpoints and player fingerprint into a gzip tar archive."""
    import gzip
    import io
    import tarfile
    members = sorted(store.glob("state/*/*.json")) + [store / "state" / "player-build-fingerprint.json"]
    state_root = (store / "state").resolve()
    with open(dest, "wb") as raw_fh:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
            with tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as archive:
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
    restored_fingerprint = False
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
            restored_fingerprint |= is_fingerprint
    print(f"[store-cache] archive_player_fingerprint_restored={restored_fingerprint}", file=sys.stderr, flush=True)
    return extracted


def _rsync_file_run(command: list[str]) -> bool:
    """Only a positively missing pointer is a valid bootstrap, never an SSH error."""
    pointer = command[-2].endswith(_ARCHIVE_PTR_REL)
    stage = "archive-pointer" if pointer else "archive-payload"
    started = time.monotonic()
    print(f"[store-cache] {stage} start", file=sys.stderr, flush=True)
    # rsync timeout limits idle I/O, not the duration of an active transfer.
    result = subprocess.run(_with_timeout(command), check=False, capture_output=True)
    elapsed = time.monotonic() - started
    detail = f"stage={stage}, elapsed_s={elapsed:.2f}"
    if result.returncode == 0:
        print(f"[store-cache] rsync ok {detail}", file=sys.stderr, flush=True)
        return True
    stderr = result.stderr.lower()
    if (result.returncode == 23 and pointer and _ARCHIVE_PTR_REL.encode() in stderr
            and b"no such file or directory" in stderr and b"permission denied" not in stderr):
        print(f"[store-cache] missing {detail}", file=sys.stderr, flush=True)
        return False
    # Only fixed labels are logged; stderr can contain identities, paths and host details.
    categories = (
        (b"permission denied", "permission-denied"),
        (b"host key verification failed", "host-key"),
        (b"remote host identification has changed", "host-key"),
        (b"could not resolve hostname", "dns"),
        (b"connection refused", "connection-refused"),
        (b"connection reset", "connection-reset"),
        (b"broken pipe", "broken-pipe"),
        (b"timeout", "timeout"),
        (b"timed out", "timeout"),
        (b"connection closed", "connection-closed"),
        (b"no such file or directory", "missing-file"),
    )
    reason = next((label for pattern, label in categories if pattern in stderr),
                  {30: "timeout", 255: "ssh-transport"}.get(result.returncode, "rsync"))
    raise RuntimeError(f"state archive rsync failed (exit={result.returncode}, {detail}, reason={reason})")


def _archive_pointer(path: Path) -> tuple[str, int, str]:
    ptr = json.loads(path.read_bytes())
    if not isinstance(ptr, dict):
        raise RuntimeError("invalid state archive pointer")
    sha, size = ptr.get("sha256"), ptr.get("bytes")
    slot = ptr.get("file", _ARCHIVE_REL)
    if (not _valid_sha(sha) or type(size) is not int or not 0 < size <= 8 * (1 << 30)
            or slot not in (_ARCHIVE_REL, _ARCHIVE_ALT_REL)):
        raise RuntimeError("invalid state archive pointer")
    return sha, size, slot


def _try_pull_state_archive(store: Path, args: argparse.Namespace, ssh: str, work_dir: Path) -> bool:
    """Fetch the archived state bundle if present. Returns True when local state/ is populated from it."""
    work_dir.mkdir(parents=True, exist_ok=True)
    ptr_local = work_dir / "state-archive.json"
    ptr_cmd = [
        "rsync", "-rltO", "--timeout=180", *_pull_rsarg(), "-e", ssh,
        _remote_target(args, _ARCHIVE_PTR_REL), str(ptr_local),
    ]
    if not _rsync_file_run(ptr_cmd) or not ptr_local.is_file():
        return False
    sha, size, slot = _archive_pointer(ptr_local)
    archive_local = work_dir / "state-archive.tar.gz"
    archive_local.unlink(missing_ok=True)
    arc_cmd = [
        "rsync", "-rltO", "--timeout=180", "--partial", *_pull_rsarg(), "-e", ssh,
        _remote_target(args, slot), str(archive_local),
    ]
    if not _rsync_file_run(arc_cmd) or not archive_local.is_file():
        raise RuntimeError("referenced state archive unavailable")
    count = _unpack_state_archive(store, archive_local, sha, size)
    _write_last_archive_sha(store, sha)
    print(f"[store-cache] restored {count} state checkpoints from archive ({size} bytes)", file=sys.stderr, flush=True)
    return True


def _push_state_archive(store: Path, args: argparse.Namespace, ssh: str) -> None:
    """Merge remote state archive into local state/, then publish a fresh archive plus its pointer."""
    with tempfile.TemporaryDirectory(prefix="store-state-archive-") as tmp:
        tmp_dir = Path(tmp)
        remote_ptr = tmp_dir / "remote-state-archive.json"
        remote_sha: str | None = None
        remote_size: int | None = None
        ptr_pull_cmd = [
            "rsync", "-rltO", "--timeout=180", *_pull_rsarg(), "-e", ssh,
            _remote_target(args, _ARCHIVE_PTR_REL), str(remote_ptr),
        ]
        slot = _ARCHIVE_ALT_REL
        last_sha = _read_last_archive_sha(store)
        if _rsync_file_run(ptr_pull_cmd):
            remote_sha, remote_size, slot = _archive_pointer(remote_ptr)
            if remote_sha != last_sha:
                remote_arc = tmp_dir / "remote-state-archive.tar.gz"
                arc_pull_cmd = [
                    "rsync", "-rltO", "--timeout=180", "--partial", *_pull_rsarg(), "-e", ssh,
                    _remote_target(args, slot), str(remote_arc),
                ]
                if not _rsync_file_run(arc_pull_cmd):
                    raise RuntimeError("cannot merge remote state archive")
                _unpack_state_archive(store, remote_arc, remote_sha, remote_size)
        elif last_sha:
            raise RuntimeError("state archive pointer disappeared after pull")
        # Single writer: preserve the previous slot if interrupted before pointer rename.
        next_slot = _ARCHIVE_ALT_REL if slot == _ARCHIVE_REL else _ARCHIVE_REL
        archive_local = tmp_dir / next_slot
        sha, size = _build_state_archive(store, archive_local)
        if remote_sha == sha and remote_size == size:
            _write_last_archive_sha(store, sha)
            print("[store-cache] state archive unchanged; skipping upload", file=sys.stderr, flush=True)
            return
        ptr_local = tmp_dir / _ARCHIVE_PTR_REL
        ptr_local.write_text(json.dumps({"sha256": sha, "bytes": size, "file": next_slot}, sort_keys=True) + "\n", encoding="utf-8")
        # Upload archive first, then pointer so readers never see a pointer without its archive bytes.
        # Target the store-cache root directory (./) rather than an existing single-file destination:
        # rsync 3.5+'s rrsync inode-pins existing file targets to /proc/self/fd/N, which cannot be unlinked.
        arc_cmd = [
            "rsync", "-rltO", "--timeout=180", "-I", "-W", *_push_rsarg(), "-e", ssh,
            str(archive_local), _remote_target(args, "./"),
        ]
        _run(arc_cmd)
        ptr_cmd = [
            "rsync", "-rltO", "--timeout=180", "-I", *_push_rsarg(), "-e", ssh,
            str(ptr_local), _remote_target(args, "./"),
        ]
        _run(ptr_cmd)
        _write_last_archive_sha(store, sha)


def _pull_exact_files(store: Path, args: argparse.Namespace, ssh: str, paths: list[str], *, compress: bool) -> None:
    if not paths:
        return
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as flist:
        flist.write("\n".join(paths) + "\n")
        flist_path = flist.name
    try:
        cmd = [
            "rsync",
            "-rltOz" if compress else "-rltO",
            "--timeout=180",
            "--partial",
            "--info=stats2",
            *_pull_rsarg(),
            f"--files-from={flist_path}",
            "-e",
            ssh,
            _remote_target(args, "./"),
            str(store) + os.sep,
        ]
        _run(cmd)
    finally:
        os.unlink(flist_path)


PUBLIC_CDN_WORKERS = 8
PUBLIC_CDN_TIMEOUT = 30
PUBLIC_CDN_MAX_BYTES = 256 << 20
PUBLIC_CDN_USER_AGENT = "moenotes-assets-updater/1"


def _public_cdn_base() -> str | None:
    value = os.environ.get("MOENOTES_PUBLIC_CDN_BASE")
    if value is None or not value.strip():
        return None
    value = value.strip()
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("MOENOTES_PUBLIC_CDN_BASE must be an https:// URL")
    return value.rstrip("/")


def _safe_public_relpath(value: object) -> str | None:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value or ".." in value:
        return None
    if "://" in value or value.startswith("//") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value):
        return None
    if any(char in value for char in "?#"):
        return None
    parts = value.lstrip("/").split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _download_public_blob(cdn_base: str, rel: str, expected_sha: str) -> bytes | None:
    url = f"{cdn_base.rstrip('/')}/{rel.lstrip('/')}"
    request = urllib.request.Request(url, headers={"User-Agent": PUBLIC_CDN_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=PUBLIC_CDN_TIMEOUT) as response:
            status = getattr(response, "status", None)
            if status is not None and status != 200:
                return None
            data = response.read(PUBLIC_CDN_MAX_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return None
    if len(data) > PUBLIC_CDN_MAX_BYTES:
        return None
    if hashlib.sha256(data).hexdigest() != expected_sha:
        return None
    return data


def _write_public_blob(root: Path, key: str, data: bytes) -> None:
    target = root / key
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _fetch_public_blobs(root: Path, missing: list[str], expected: dict[str, str],
                        cdn_base: str, public_urls: Mapping[str, str] | None) -> dict[str, int]:
    """Download eligible missing keys over HTTPS; return key -> bytes for verified hits."""
    tasks = []
    for key in missing:
        rel = _safe_public_relpath((public_urls or {}).get(key))
        if rel is not None:
            tasks.append((key, rel))
    downloaded: dict[str, int] = {}
    if not tasks:
        return downloaded
    with ThreadPoolExecutor(max_workers=PUBLIC_CDN_WORKERS) as pool:
        futures = {pool.submit(_download_public_blob, cdn_base, rel, expected[key]): key for key, rel in tasks}
        for future in as_completed(futures):
            key = futures[future]
            try:
                data = future.result()
            except Exception:
                data = None
            if data is None:
                continue
            _write_public_blob(root, key, data)
            downloaded[key] = len(data)
    return downloaded


def ensure_blobs(store: Path, paths: Iterable[str], group: str, *,
                 public_urls: Mapping[str, str] | None = None) -> None:
    """Fetch only explicitly requested missing content keys on an opted-in CI runner."""
    if os.environ.get("MOENOTES_LAZY_STORE") != "1":
        return
    started = time.monotonic()
    root = Path(store).resolve()
    if root != Path(os.environ["MOENOTES_LAZY_ROOT"]).resolve():
        raise ValueError("lazy store root mismatch")
    requested = sorted(set(paths))
    missing = []
    expected: dict[str, str] = {}
    for key in requested:
        match = re.fullmatch(r"store/(?:[a-z][a-z0-9_-]*/)?([0-9a-f]{2})/([0-9a-f]{64})(?:\.[a-zA-Z0-9.]+)?", key)
        if not match or not match[2].startswith(match[1]) or (root / key).resolve() != root / key:
            raise ValueError("invalid lazy store content key")
        expected[key] = match[2]
        if not (root / key).is_file():
            missing.append(key)
    cdn_downloaded = cdn_bytes = hdd_downloaded = hdd_bytes = 0
    if missing:
        cdn_base = _public_cdn_base()
        cdn_hits = (_fetch_public_blobs(root, missing, expected, cdn_base, public_urls)
                    if cdn_base else {})
        for key, size in cdn_hits.items():
            cdn_downloaded += 1
            cdn_bytes += size
        remaining = [key for key in missing if key not in cdn_hits]
        if remaining:
            args = argparse.Namespace(host=os.environ["MOENOTES_ASSET_DEPLOY_HOST"], user="moenotes-assets-deploy",
                                      identity=Path(os.environ["MOENOTES_LAZY_KEY"]), port=22,
                                      known_hosts=Path(os.environ["MOENOTES_LAZY_HOSTS"]))
            print(f"[store-cache] source=historical-body group={group} reason=consumer-requires-bytes requested={len(requested)} missing={len(missing)}", file=sys.stderr, flush=True)
            _pull_exact_files(root, args, _ssh_cmd(args), remaining, compress=False)
            for key in remaining:
                path = root / key
                if not path.is_file() or path.resolve() != path:
                    raise RuntimeError("missing requested store object")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected[key]:
                        raise RuntimeError("downloaded store object digest mismatch")
                hdd_downloaded += 1
                hdd_bytes += path.stat().st_size
        tracker = _tracker_file(root, ".synced-store-blobs.txt")
        _write_tracker(tracker, _read_tracker(tracker) | set(missing))
    print(f"[store-cache] source=historical-body group={group} local={len(requested)-len(missing)} requested={len(requested)} downloaded={len(missing)} bytes={cdn_bytes + hdd_bytes} "
          f"cdn_downloaded={cdn_downloaded} cdn_bytes={cdn_bytes} hdd_downloaded={hdd_downloaded} hdd_bytes={hdd_bytes} "
          f"elapsed_s={time.monotonic() - started:.2f}", file=sys.stderr, flush=True)


def _local_store_blobs(store: Path) -> list[str]:
    root = store / "store"
    if root.is_symlink() or not root.is_dir():
        return []
    blobs: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = [name for name in dirnames if not (base / name).is_symlink()]
        for name in filenames:
            path = base / name
            if path.is_symlink() or not path.is_file():
                continue
            blobs.append(path.relative_to(store).as_posix())
    return sorted(blobs)


def _local_published_versions(store: Path) -> list[str]:
    published = store / "published"
    if published.is_symlink() or not published.is_dir():
        return []
    versions: list[str] = []
    for collection in published.iterdir():
        if collection.is_symlink() or not collection.is_dir():
            continue
        version_dir = collection / "versions"
        if version_dir.is_symlink() or not version_dir.is_dir():
            continue
        for path in version_dir.iterdir():
            if path.name.endswith(".json") and not path.is_symlink() and path.is_file():
                versions.append(path.relative_to(store).as_posix())
    return sorted(versions)


def pull_meta(args: argparse.Namespace) -> None:
    """Pull only lightweight metadata: published pointers, active versions, archived state/, and referenced blobs."""
    store = args.store.resolve()
    store.mkdir(parents=True, exist_ok=True)
    ssh = _ssh_cmd(args)
    used_archive = False
    if os.environ.get("MOENOTES_STORE_CACHE_NO_ARCHIVE") != "1":
        with tempfile.TemporaryDirectory(prefix="pull-state-arc-") as probe:
            used_archive = _try_pull_state_archive(store, args, ssh, Path(probe))
    # Step 1: pull only published pointers (and loose state/ only when no state archive was applied).
    meta_cmd = [
        "rsync",
        "-rltOz",
        "--timeout=180",
        "--partial",
        "--info=stats2",
        *_pull_rsarg(),
        "--include=published/",
        "--include=published/*/",
        "--include=published/*/current.json",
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
    print(f"[store-cache] pulling lightweight metadata (published pointers{' + state' if not used_archive else ''}) from {args.host} -> {store}", file=sys.stderr, flush=True)
    _run(meta_cmd)
    # Step 1b: fetch the active root version first so its collection map can select active version manifests.
    pulled_versions: set[str] = set()
    root_pointer = store / "published" / "root" / "current.json"
    if root_pointer.is_file():
        try:
            pointer_doc = json.loads(root_pointer.read_bytes())
            root_rev = pointer_doc.get("revision") if isinstance(pointer_doc, dict) else None
        except (OSError, ValueError):
            root_rev = None
        if _valid_sha(root_rev):
            root_rel = f"published/root/versions/{root_rev}.json"
            if not (store / root_rel).is_file():
                _pull_exact_files(store, args, ssh, [root_rel], compress=True)
                pulled_versions.add(root_rel)
    missing_versions = [rel for rel in _collect_active_published_versions(store) if rel not in pulled_versions]
    if missing_versions:
        print(f"[store-cache] pulling {len(missing_versions)} active published version manifests from {args.host}", file=sys.stderr, flush=True)
        _pull_exact_files(store, args, ssh, missing_versions, compress=True)
        pulled_versions.update(missing_versions)
    active_existing = sorted(rel for rel in _active_published_versions(store) if (store / rel).is_file())
    versions_tracker = _tracker_file(store, ".synced-published-versions.txt")
    _write_tracker(versions_tracker, _read_tracker(versions_tracker) | set(active_existing))
    # Record historical artwork keys before any language producer can replace the active pointer.
    if (store / "published/assets/current.json").is_file():
        _write_tracker(_tracker_file(store, ".prior-art.txt"), _collect_recognition_blobs(store))
    else:
        _write_tracker(_tracker_file(store, ".prior-art.txt"), [])
    # Historical bodies are resolved only by the consuming build stage.
    missing = []
    if getattr(args, "include_recognition_thumbs", False):
        missing = [key for key in _collect_recognition_blobs(store) if not (store / key).is_file()]
        _pull_exact_files(store, args, ssh, missing, compress=False)
    blob_tracker = _tracker_file(store, ".synced-store-blobs.txt")
    _write_tracker(blob_tracker, _read_tracker(blob_tracker) | {rel for rel in missing if rel.startswith("store/")})


def push(args: argparse.Namespace) -> None:
    store = args.store.resolve()
    if not store.is_dir():
        raise RuntimeError(f"Store directory does not exist: {store}")
    ssh = _ssh_cmd(args)
    target = _remote_target(args, "./")
    use_archive = os.environ.get("MOENOTES_STORE_CACHE_NO_ARCHIVE") != "1"
    # Phase 1: push immutable store blobs first (skip already-present immutable files).
    # When pushing state via archive, exclude loose state/ so neither side walks 50k+ tiny checkpoint files on HDD.
    blob_tracker = _tracker_file(store, ".synced-store-blobs.txt")
    local_blobs = _local_store_blobs(store)
    if use_archive:
        if blob_tracker.exists():
            synced_blobs = _read_tracker(blob_tracker)
            new_blobs = [rel for rel in local_blobs if rel not in synced_blobs]
            if not new_blobs:
                print(f"[store-cache] no new store objects to push to {args.host}", file=sys.stderr, flush=True)
            else:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as flist:
                    flist.write("\n".join(new_blobs) + "\n")
                    flist_path = flist.name
                try:
                    blob_cmd = [
                        "rsync",
                        "-rltO",
                        "--timeout=180",
                        "--partial",
                        "--ignore-existing",
                        "--info=stats2",
                        *_push_rsarg(),
                        f"--files-from={flist_path}",
                        "-e",
                        ssh,
                        str(store) + os.sep,
                        target,
                    ]
                    print(f"[store-cache] pushing {len(new_blobs)} new store objects to {args.host}", file=sys.stderr, flush=True)
                    _run(blob_cmd)
                finally:
                    os.unlink(flist_path)
                _write_tracker(blob_tracker, synced_blobs | set(new_blobs))
        else:
            immutable_cmd = [
                "rsync",
                "-rltO",
                "--timeout=180",
                "--partial",
                "--ignore-existing",
                "--exclude=published/",
                "--exclude=tmp/",
                "--exclude=state/player-build-fingerprint.json",
                "--exclude=state/",
                "--info=stats2",
                *_push_rsarg(),
                "-e",
                ssh,
                str(store) + os.sep,
                target,
            ]
            print(f"[store-cache] pushing immutable store objects to {args.host}", file=sys.stderr, flush=True)
            _run(immutable_cmd)
            _write_tracker(blob_tracker, local_blobs)
    else:
        immutable_cmd = [
            "rsync",
            "-rltO",
            "--timeout=180",
            "--partial",
            "--ignore-existing",
            "--exclude=published/",
            "--exclude=tmp/",
            "--exclude=state/player-build-fingerprint.json",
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
            "-rltO",
            "--timeout=180",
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
    versions_tracker = _tracker_file(store, ".synced-published-versions.txt")
    local_versions = _local_published_versions(store)
    # Phase 2a: immutable published version manifests (never checksum-rewalk the whole published/ tree).
    if local_versions:
        if versions_tracker.exists():
            synced_versions = _read_tracker(versions_tracker)
            new_versions = [rel for rel in local_versions if rel not in synced_versions]
            if new_versions:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as flist:
                    flist.write("\n".join(new_versions) + "\n")
                    flist_path = flist.name
                try:
                    versions_cmd = [
                        "rsync",
                        "-rltOz",
                        "--timeout=180",
                        "--partial",
                        "--ignore-existing",
                        "--info=stats2",
                        *_push_rsarg(),
                        f"--files-from={flist_path}",
                        "-e",
                        ssh,
                        str(store) + os.sep,
                        target,
                    ]
                    print(f"[store-cache] pushing {len(new_versions)} new published version manifests to {args.host}", file=sys.stderr, flush=True)
                    _run(versions_cmd)
                finally:
                    os.unlink(flist_path)
                _write_tracker(versions_tracker, synced_versions | set(new_versions))
        else:
            versions_cmd = [
                "rsync",
                "-rltOz",
                "--timeout=180",
                "--partial",
                "--ignore-existing",
                "--include=*/",
                "--include=*/versions/",
                "--include=*/versions/*.json",
                "--exclude=*",
                "--info=stats2",
                *_push_rsarg(),
                "-e",
                ssh,
                str(published) + os.sep,
                _remote_target(args, "published/"),
            ]
            print(f"[store-cache] pushing published version manifests to {args.host}", file=sys.stderr, flush=True)
            _run(versions_cmd)
            _write_tracker(versions_tracker, local_versions)
    if use_archive:
        print(f"[store-cache] pushing state checkpoint archive to {args.host}", file=sys.stderr, flush=True)
        _push_state_archive(store, args, ssh)
    # Phase 2b: mutable current.json pointers only.
    if published.is_dir():
        ptr_cmd = [
            "rsync",
            "-rltOz",
            "--timeout=180",
            "--checksum",
            "--include=*/",
            "--include=*/current.json",
            "--exclude=*",
            "--info=stats2",
            *_push_rsarg(),
            "-e",
            ssh,
            str(published) + os.sep,
            _remote_target(args, "published/"),
        ]
        print(f"[store-cache] pushing published pointers to {args.host}", file=sys.stderr, flush=True)
        _run(ptr_cmd)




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
