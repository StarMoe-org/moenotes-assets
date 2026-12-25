"""Prepare and publish a combined static site to the restricted asset host."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .protocol import ManifestError, validate_release, write_manifest


class DeployError(RuntimeError):
    """A local or remote deployment step failed."""


DEFAULT_MAX_FILES = 500_000
DEFAULT_MAX_BYTES = 300 * 1024 * 1024 * 1024


def _revision(value: str) -> str:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise DeployError("invalid release revision")
    return value


def _run(command: list[str], *, quiet: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, text=True,
                              stdout=subprocess.PIPE if quiet else None,
                              stderr=subprocess.PIPE if quiet else None)
    except FileNotFoundError as error:
        raise DeployError(f"required command is not installed: {command[0]}") from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()
        if detail:
            tail = " | ".join(line.strip() for line in detail.splitlines() if line.strip())[-600:]
            raise DeployError(f"command failed with exit code {error.returncode}: {command[0]} ({tail})") from error
        raise DeployError(f"command failed with exit code {error.returncode}: {command[0]}") from error


def _ssh_base(args: argparse.Namespace) -> list[str]:
    command = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=6",
    ]
    if args.identity:
        command += ["-i", str(args.identity)]
    if args.known_hosts:
        command += ["-o", f"UserKnownHostsFile={args.known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null"]
    if args.port != 22:
        command += ["-p", str(args.port)]
    for option in args.ssh_option:
        command += ["-o", option]
    command.append(f"{args.user}@{args.host}")
    return command


def prepare(args: argparse.Namespace) -> dict:
    if args.input.is_symlink():
        raise DeployError("input must not be a symlink")
    source = args.input.resolve()
    if not source.is_dir():
        raise DeployError("input must be a real combined site directory")
    manifest = write_manifest(source, source=args.source, entrypoint=args.entrypoint,
                              max_files=args.max_files, max_bytes=args.max_bytes)
    summary = validate_release(source, expected_revision=manifest["revision"], max_files=args.max_files, max_bytes=args.max_bytes)
    return summary


def publish(args: argparse.Namespace) -> dict:
    if shutil.which("rsync") is None:
        raise DeployError("rsync is required for resumable deployment")
    if shutil.which("ssh") is None:
        raise DeployError("ssh is required for remote deployment")
    if args.remote_root.rstrip("/") != "/mnt/storage/moenotes-assets":
        raise DeployError("remote root differs from the restricted server configuration")
    summary = prepare(args)
    revision = _revision(summary["revision"])
    if args.known_hosts and args.known_hosts.is_file():
        from .store_cache import normalize_known_hosts
        normalize_known_hosts(args.known_hosts, args.host)
    ssh = _ssh_base(args)
    rsync = [
        "rsync",
        "-rltp",
        "-z",
        "-c",
        "--partial",
        "--append",
        "--info=progress2",
        "-e",
        " ".join(shlex.quote(part) for part in ssh[:-1]),
        str(args.input.resolve()) + os.sep,
        f"{ssh[-1]}:{revision}/",
    ]
    _run(rsync)
    remote = ssh + [f"publish {revision}"]
    result = _run(remote, quiet=True)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DeployError("remote publisher returned invalid JSON") from error
    if report.get("revision") != revision:
        raise DeployError("remote publisher returned a different revision")
    return {"local": summary, "remote": report}


def publish_delta(args: argparse.Namespace) -> dict:
    if shutil.which("rsync") is None:
        raise DeployError("rsync is required for delta deployment")
    if shutil.which("ssh") is None:
        raise DeployError("ssh is required for remote deployment")
    if args.remote_root.rstrip("/") != "/mnt/storage/moenotes-assets":
        raise DeployError("remote root differs from the restricted server configuration")
    if args.input.is_symlink() or not args.input.is_dir():
        raise DeployError("input must be a real delta site directory")
    source_dir = args.input.resolve()
    links_file = source_dir / "links.json"
    if not links_file.is_file():
        raise DeployError("delta directory is missing links.json (run updater.site with --link-manifest)")
    if args.known_hosts and args.known_hosts.is_file():
        from .store_cache import normalize_known_hosts
        normalize_known_hosts(args.known_hosts, args.host)
    import hashlib
    staging_id = hashlib.sha256(links_file.read_bytes() + (source_dir / "build.json").read_bytes()).hexdigest()[:32]
    ssh = _ssh_base(args)
    # rrsync -wo confines uploads to UPLOAD_ROOT (incoming/), so --link-dest pointing at versions/ would be rejected.
    # Use wire compression (-z, allowed by rrsync) plus server-side reuse of unchanged non-link files in remote.py.
    rsync = [
        "rsync",
        "-rltp",
        "-z",
        "-c",
        "--partial",
        "--info=stats2",
        "-e",
        " ".join(shlex.quote(part) for part in ssh[:-1]),
        str(source_dir) + os.sep,
        f"{ssh[-1]}:{staging_id}/",
    ]
    _run(rsync)
    remote_cmd = ssh + [f"publish-delta {staging_id} {args.source}"]
    result = _run(remote_cmd, quiet=True)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DeployError(f"remote publisher returned invalid JSON: {result.stdout[:300]}") from error
    return {"staging_id": staging_id, "remote": report}


def publish_local(args: argparse.Namespace) -> dict:
    from . import remote

    summary = prepare(args)
    target = args.remote_root.resolve()
    target.mkdir(parents=True, exist_ok=True)
    staging = target / "incoming" / summary["revision"]
    staging.parent.mkdir(parents=True, exist_ok=True)
    if staging.is_symlink():
        raise DeployError("local staging path must not be a symlink")
    shutil.copytree(args.input.resolve(), staging, dirs_exist_ok=True)
    remote_args = argparse.Namespace(
        command="publish",
        revision=summary["revision"],
        root=target,
        keep=args.keep,
        max_files=args.max_files,
        max_bytes=args.max_bytes,
        upload_owner=None,
        upload_group=None,
        serve_group=None,
    )
    return {"local": summary, "remote": remote.publish(remote_args)}


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "publish", "publish-delta", "publish-local"):
        command = sub.add_parser(name)
        command.add_argument("--input", type=Path, required=True, help="combined site directory")
        command.add_argument("--source", default="combined")
        command.add_argument("--entrypoint", default="build.json")
        command.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
        command.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
        command.add_argument("--keep", type=int, default=3)
        if name == "publish-local":
            command.add_argument("--remote-root", required=True, type=Path)
        elif name in ("publish", "publish-delta"):
            command.add_argument("--remote-root", default="/mnt/storage/moenotes-assets", help="Expected server-side deployment root")
        if name in ("publish", "publish-delta"):
            command.add_argument("--host", required=True)
            command.add_argument("--user", default="moenotes-assets-deploy")
            command.add_argument("--port", type=int, default=22)
            command.add_argument("--identity", type=Path, default=os.environ.get("MOENOTES_ASSET_DEPLOY_KEY"))
            command.add_argument("--known-hosts", type=Path, default=os.environ.get("MOENOTES_ASSET_DEPLOY_KNOWN_HOSTS"))
            command.add_argument("--ssh-option", action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(args)
        elif args.command == "publish":
            result = publish(args)
        elif args.command == "publish-delta":
            result = publish_delta(args)
        else:
            result = publish_local(args)
    except (DeployError, ManifestError, OSError, ValueError) as error:
        print(f"asset deploy aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
