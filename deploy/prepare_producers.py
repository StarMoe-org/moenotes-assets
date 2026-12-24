"""Fetch pinned local producer checkouts and build the player without publishing anything."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


class ProducerError(RuntimeError):
    pass


def run(command: list[str], *, cwd: Path | None = None, timeout: int = 1800) -> str:
    try:
        result = subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise ProducerError("producer command failed") from None
    return result.stdout.strip()


def local(value: str | os.PathLike[str], label: str) -> Path:
    path = Path(value).absolute()
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ProducerError(f"{label} contains a symlink")
    return path


def checkout(repository: str, ref: str, destination: Path, label: str) -> tuple[Path, str]:
    if "://" not in repository or not ref or any(char in ref for char in "\r\n "):
        raise ProducerError(f"invalid {label} repository or ref")
    if destination.exists():
        if destination.is_symlink() or not (destination / ".git").is_dir():
            raise ProducerError(f"{label} checkout path is not a Git repository")
        remote = run(["git", "-C", str(destination), "remote", "get-url", "origin"], timeout=60)
        if remote.rstrip("/") != repository.rstrip("/"):
            raise ProducerError(f"{label} checkout origin differs")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--quiet", "--filter=blob:none", repository, str(destination)], timeout=1800)
    try:
        run(["git", "-C", str(destination), "checkout", "--quiet", ref], timeout=300)
    except ProducerError:
        run(["git", "-C", str(destination), "fetch", "--quiet", "--depth=1", "origin", ref], timeout=1800)
        run(["git", "-C", str(destination), "checkout", "--quiet", "FETCH_HEAD"], timeout=300)
    commit = run(["git", "-C", str(destination), "rev-parse", "HEAD"], timeout=60).lower()
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ProducerError(f"{label} did not resolve to a full commit")
    return destination, commit


def npm_command(*arguments: str) -> list[str]:
    executable = shutil.which("npm")
    if executable is None:
        raise ProducerError("npm is not installed")
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat"}:
        node = shutil.which("node")
        cli = path.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if node is None or not cli.is_file():
            raise ProducerError("Node.js npm CLI is unavailable")
        return [node, str(cli), *arguments]
    return [executable, *arguments]


def build_player(player: Path) -> None:
    required = player / "package.json"
    if not required.is_file():
        raise ProducerError("ournotes-player checkout has no package.json")
    run(npm_command("ci", "--ignore-scripts", "--no-audit", "--no-fund"), cwd=player, timeout=1800)
    run(npm_command("run", "build"), cwd=player, timeout=1800)
    for name in ("ournotes-player.element.min.js", "ournotes-player.story.element.min.js",
                 "ournotes-player.live2d.element.min.js"):
        if not (player / "dist" / name).is_file():
            raise ProducerError(f"ournotes-player build did not produce dist/{name}")
    for name in ("index.html", "songs.js", "catalog.js", "text.js", "replay-panel.js", "replay-worker.js", "replay-preset.js"):
        if not (player / "examples" / "songs" / name).is_file():
            raise ProducerError(f"ournotes-player lacks examples/songs/{name}")


def prepare_player(*, root: Path, player_repository: str, player_ref: str) -> dict:
    root = local(root, "producer root")
    if root.exists() and any(root.iterdir()):
        raise ProducerError("producer root must be empty")
    root.mkdir(parents=True, exist_ok=True)
    player, player_commit = checkout(player_repository, player_ref, root / "player", "ournotes-player")
    build_player(player)
    return {"player": str(player), "player_commit": player_commit}


def prepare(*, root: Path, nnnotes_repository: str, nnnotes_ref: str, player_repository: str,
            player_ref: str, python: str) -> dict:
    root = local(root, "producer root")
    if root.exists() and any(root.iterdir()):
        raise ProducerError("producer root must be empty")
    root.mkdir(parents=True, exist_ok=True)
    nnnotes, nnnotes_commit = checkout(nnnotes_repository, nnnotes_ref, root / "nnnotes", "nnnotes")
    player, player_commit = checkout(player_repository, player_ref, root / "player", "ournotes-player")
    requirements = nnnotes / ".github" / "nnnotes.txt"
    if not requirements.is_file():
        raise ProducerError("nnnotes checkout lacks locked workflow requirements")
    run([python, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir", "-r", str(requirements)], timeout=1800)
    build_player(player)
    return {"nnnotes": str(nnnotes), "nnnotes_commit": nnnotes_commit, "player": str(player),
            "player_commit": player_commit}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--nnnotes-repository")
    parser.add_argument("--nnnotes-ref")
    parser.add_argument("--player-only", action="store_true")
    parser.add_argument("--player-repository", required=True)
    parser.add_argument("--player-ref", required=True)
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args(argv)
    try:
        if args.player_only:
            result = prepare_player(root=args.root, player_repository=args.player_repository, player_ref=args.player_ref)
        else:
            if not args.nnnotes_repository or not args.nnnotes_ref:
                parser.error("nnnotes repository/ref are required unless --player-only is used")
            result = prepare(root=args.root, nnnotes_repository=args.nnnotes_repository,
                             nnnotes_ref=args.nnnotes_ref, player_repository=args.player_repository,
                             player_ref=args.player_ref, python=args.python)
        print(json.dumps(result, sort_keys=True))
    except (ProducerError, OSError, ValueError) as error:
        print(f"Producer prepare aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
