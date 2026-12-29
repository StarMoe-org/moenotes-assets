"""Publish a link-manifest static delta site to the restricted asset host."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .protocol import ManifestError


class DeployError(RuntimeError):
    """A local or remote deployment step failed."""


DEFAULT_MAX_FILES = 2_000_000
DEFAULT_MAX_BYTES = 300 * 1024 * 1024 * 1024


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
        "-o", "ConnectTimeout=30",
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
    from .protocol import _safe_path, delta_digest
    build = (source_dir / "build.json").read_bytes()
    site = source_dir / _safe_path(json.loads(build)["siteRoot"])
    metadata = {p.relative_to(site).as_posix(): p.read_bytes() for p in site.rglob("*") if p.is_file()}
    staging_id = delta_digest(build, links_file.read_bytes(), metadata)
    ssh = _ssh_base(args)
    force_repair = getattr(args, "force_repair", False)
    if not force_repair:
        check = _run(ssh + [f"check-delta {staging_id}"], quiet=True)
        report = json.loads(check.stdout)
        if report.get("unchanged") is True and report.get("revision") == staging_id:
            return {"staging_id": staging_id, "remote": report}
    # rrsync -wo confines uploads to UPLOAD_ROOT (incoming/), so --link-dest pointing at versions/ would be rejected.
    # Use wire compression (-z, allowed by rrsync) plus server-side reuse of unchanged non-link files in remote.py.
    # -O avoids directory-time warnings; -p is omitted so client 0600 modes never propagate to the server.
    # A fresh staging_id directory needs no per-file checksum; only forced repair re-uploads into an existing staging dir.
    rsync = ["rsync", "-rltO", "-z", "--timeout=180", "--partial", "--info=stats2"]
    if force_repair:
        rsync.append("-c")
    rsync += [
        "-e",
        " ".join(shlex.quote(part) for part in ssh[:-1]),
        str(source_dir) + os.sep,
        f"{ssh[-1]}:{staging_id}/",
    ]
    _run(rsync)
    action = "repair-delta" if force_repair else "publish-delta"
    remote_cmd = ssh + [f"{action} {staging_id} {args.source}"]
    result = _run(remote_cmd, quiet=True)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise DeployError(f"remote publisher returned invalid JSON: {result.stdout[:300]}") from error
    return {"staging_id": staging_id, "remote": report}


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("publish-delta")
    command.add_argument("--input", type=Path, required=True, help="combined site directory")
    command.add_argument("--source", default="combined")
    command.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    command.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    command.add_argument("--remote-root", default="/mnt/storage/moenotes-assets", help="Expected server-side deployment root")
    command.add_argument("--force-repair", action="store_true", help="Skip preflight and reconcile every link")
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
        result = publish_delta(args)
    except (DeployError, ManifestError, OSError, ValueError) as error:
        print(f"asset deploy aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
