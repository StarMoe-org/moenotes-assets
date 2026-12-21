"""Build the pinned slide-puzzle producer and emit a manifest for companion staging."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


class PuzzleError(RuntimeError):
    pass


def run(command, *, cwd=None, timeout=1800):
    try:
        result = subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise PuzzleError("slidepuzzle producer command failed") from None
    return result.stdout.strip()


def prepare(repository, ref, output):
    if "://" not in repository or not ref or any(c in ref for c in "\r\n "):
        raise PuzzleError("invalid slidepuzzle repository or ref")
    output = Path(output).absolute()
    if output.exists() and any(output.iterdir()):
        raise PuzzleError("slidepuzzle output must be empty")
    output.mkdir(parents=True, exist_ok=True)
    work = output.parent / (".slidepuzzle-" + output.name)
    if work.exists():
        shutil.rmtree(work)
    try:
        run(["git", "clone", "--quiet", "--filter=blob:none", repository, str(work)], timeout=1800)
        run(["git", "-C", str(work), "fetch", "--quiet", "--depth=1", "origin", ref], timeout=1800)
        run(["git", "-C", str(work), "checkout", "--quiet", "FETCH_HEAD"], timeout=300)
        commit = run(["git", "-C", str(work), "rev-parse", "HEAD"], timeout=60).lower()
        if len(commit) != 40:
            raise PuzzleError("slidepuzzle ref did not resolve to a full commit")
        dist = work / "dist"
        if not dist.is_dir():
            raise PuzzleError("slidepuzzle producer has no committed dist directory")
        target = output / "slidepuzzle" / "dist"
        target.mkdir(parents=True)
        files = {}
        for source in sorted(dist.rglob("*")):
            if source.is_symlink() or not source.is_file():
                raise PuzzleError("slidepuzzle dist contains a symlink or non-file")
            rel = source.relative_to(dist).as_posix()
            if any(part in ("", ".", "..") or "\\" in part for part in rel.split("/")):
                raise PuzzleError("slidepuzzle dist contains an unsafe path")
            destination = target / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            data = destination.read_bytes()
            mime = ("application/json" if source.suffix == ".jsonl" else
                    "application/gzip" if source.suffix == ".gz" else "application/octet-stream")
            files[rel] = dict(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data), mime=mime)
        if not files:
            raise PuzzleError("slidepuzzle dist is empty")
        manifest = dict(format="moenotes.slidepuzzle/1", producer_commit=commit, files=files)
        (output / "slidepuzzle" / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")))
        return dict(format="moenotes.slidepuzzle-build/1", producer_commit=commit, files=len(files), bytes=sum(row["bytes"] for row in files.values()))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare(args.repository, args.ref, args.output), sort_keys=True))
    except (PuzzleError, OSError, ValueError) as error:
        print(f"slidepuzzle prepare aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
