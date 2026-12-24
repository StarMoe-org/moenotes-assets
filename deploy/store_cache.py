"""Pull and push the persistent content-addressed updater store cache on the storage host."""
from __future__ import annotations

import argparse
import base64
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path


def normalize_known_hosts(path: Path, host: str) -> None:
    """Normalize CNB dotenv-imported known_hosts (strip quotes, optional base64, missing host prefix)."""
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
        lines.append(item)
    if lines:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        os.chmod(path, 0o600)
        parts = lines[0].split()
        print(f"[store-cache] known_hosts entries={len(lines)} first_host={parts[0] if parts else '?'} "
              f"key_type={parts[1] if len(parts) > 1 else '?'}", file=sys.stderr, flush=True)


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
        "--rsync-path=store-pull",
        "-e",
        _ssh_cmd(args),
        f"{args.user}@{args.host}:./",
        str(store) + os.sep,
    ]
    print(f"[store-cache] pulling persistent store from {args.host} -> {store}", file=sys.stderr, flush=True)
    _run(cmd)


def push(args: argparse.Namespace) -> None:
    store = args.store.resolve()
    if not store.is_dir():
        raise RuntimeError(f"Store directory does not exist: {store}")
    ssh = _ssh_cmd(args)
    target = f"{args.user}@{args.host}:./"
    # Phase 1: push immutable blobs/checkpoints/revisions first (skip already-present immutable files).
    immutable_cmd = [
        "rsync",
        "-rltp",
        "--partial",
        "--ignore-existing",
        "--exclude=published/",
        "--exclude=tmp/",
        "--info=stats2",
        "--rsync-path=store-push",
        "-e",
        ssh,
        str(store) + os.sep,
        target,
    ]
    print(f"[store-cache] pushing immutable store objects to {args.host}", file=sys.stderr, flush=True)
    _run(immutable_cmd)
    # Phase 2: push mutable pointers under published/ only after all referenced objects exist remotely.
    published = store / "published"
    if published.is_dir():
        ptr_cmd = [
            "rsync",
            "-rltp",
            "--checksum",
            "--info=stats2",
            "--rsync-path=store-push",
            "-e",
            ssh,
            str(published) + os.sep,
            f"{args.user}@{args.host}:published/",
        ]
        print(f"[store-cache] pushing published pointers to {args.host}", file=sys.stderr, flush=True)
        _run(ptr_cmd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("pull", "push"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--store", required=True, type=Path)
        cmd.add_argument("--host", required=True)
        cmd.add_argument("--user", default="moenotes-assets-deploy")
        cmd.add_argument("--port", type=int, default=22)
        cmd.add_argument("--identity", required=True, type=Path)
        cmd.add_argument("--known-hosts", required=True, type=Path)
    args = parser.parse_args(argv)
    if shutil.which("rsync") is None or shutil.which("ssh") is None:
        print("[store-cache] rsync and ssh are required", file=sys.stderr)
        return 2
    try:
        normalize_known_hosts(args.known_hosts, args.host)
        if args.command == "pull":
            pull(args)
        else:
            push(args)
    except Exception as error:
        print(f"[store-cache] {args.command} failed: {error}", file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
