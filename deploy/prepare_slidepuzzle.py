"""Fetch the pinned slide-puzzle producer `dist/` and emit a manifest for companion staging.

Produces `<output>/slidepuzzle/manifest.json` (`format: "moenotes.slidepuzzle/1"`) plus
`<output>/slidepuzzle/dist/*`, validated directly by `updater.companions.verify` so the output
can be passed straight to `updater --companions-source <output>` (alongside other sources).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.companions import CompanionError, verify  # noqa: E402

DEFAULT_REPOSITORY = "https://github.com/luoxiadesu/moenotes_slidepuzzle.git"
DEFAULT_REF = "master"

# Canonical MIME types, every one accepted by updater.companions._SITE_MIME for its extension.
_MIME_BY_EXT = {
    ".css": "text/css",
    ".exp3": "application/octet-stream",
    ".glsl": "text/plain",
    ".html": "text/html",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".js": "text/javascript",
    ".json": "application/json",
    ".jsonl": "application/json",
    ".m4a": "audio/mp4",
    ".map": "application/json",
    ".mjs": "text/javascript",
    ".moc3": "application/octet-stream",
    ".motion3": "application/octet-stream",
    ".physics3": "application/json",
    ".png": "image/png",
    ".pose3": "application/json",
    ".prefab": "application/json",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
}


class PuzzleError(RuntimeError):
    pass


def run(command, *, cwd=None, timeout=1800):
    try:
        result = subprocess.run(command, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise PuzzleError("slidepuzzle producer command failed") from None
    return result.stdout.strip()


def mime_for_dist_file(name: str) -> str:
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name.rsplit("/", 1)[-1] else ""
    mime = _MIME_BY_EXT.get(ext)
    if mime is None:
        raise PuzzleError(f"slidepuzzle dist contains unsupported file extension: {ext or name!r}")
    return mime


def prepare(repository, ref, output):
    if (
        not isinstance(repository, str) or "://" not in repository or repository.startswith("-")
        or not isinstance(ref, str) or not ref or ref.startswith("-")
        or any(c in ref for c in "\r\n ")
    ):
        raise PuzzleError("invalid slidepuzzle repository or ref")
    output = Path(output).absolute()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise PuzzleError("slidepuzzle output must be empty")
    output.mkdir(parents=True, exist_ok=True)
    work = output.parent / (".slidepuzzle-" + output.name)
    if work.exists():
        shutil.rmtree(work)
    try:
        run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", repository, str(work)], timeout=1800)
        run(["git", "-C", str(work), "fetch", "--quiet", "--depth=1", "origin", ref], timeout=1800)
        run(["git", "-C", str(work), "checkout", "--quiet", "FETCH_HEAD"], timeout=300)
        commit = run(["git", "-C", str(work), "rev-parse", "HEAD"], timeout=60).lower()
        if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
            raise PuzzleError("slidepuzzle ref did not resolve to a full commit")
        dist = work / "dist"
        if not dist.is_dir() or dist.is_symlink():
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
            mime = mime_for_dist_file(rel)
            destination = target / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            data = destination.read_bytes()
            files[f"dist/{rel}"] = dict(
                sha256=hashlib.sha256(data).hexdigest(), bytes=len(data), mime=mime
            )
        if not files:
            raise PuzzleError("slidepuzzle dist is empty")
        manifest = dict(format="moenotes.slidepuzzle/1", producer_commit=commit, files=files)
        (output / "slidepuzzle" / "manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        try:
            verify(output)
        except (CompanionError, OSError, ValueError) as error:
            raise PuzzleError(f"slidepuzzle companion validation failed: {error}") from None
        return dict(
            format="moenotes.slidepuzzle-build/1",
            producer_commit=commit,
            files=len(files),
            bytes=sum(row["bytes"] for row in files.values()),
        )
    except BaseException:
        shutil.rmtree(output / "slidepuzzle", ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("MOENOTES_SLIDEPUZZLE_REPOSITORY", DEFAULT_REPOSITORY))
    parser.add_argument("--ref", default=os.environ.get("MOENOTES_SLIDEPUZZLE_REF", DEFAULT_REF))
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
