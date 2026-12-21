"""Copy a complete, verified LOCAL companion build into a fresh publication input.

No URL, downloader, shell command, secret or bucket migration is supported.
Example (the upstream command is NOT run by this importer):
  nnnotes: python .github/scripts/recognition.py build OUT --models MODELS --runtime-dir ALL_PINS
  importer: python -B -m deploy.prepare_sites --source OUT/site --output EMPTY_DIR
The upstream recognition builder itself still needs its normal external inputs;
its default OUT/site omits runtime pins and therefore correctly fails here.

A pinned snapshot uses --locked-input LOCK.json --locked-sha256 SHA256_OF_LOCK.
Lock shape, all keys required and no extras:
  {"format":"moenotes.companions-input/1", "root":"relative-local-snapshot-dir",
   "files":{"recognition/current.json":"<sha256>", "assets/...":"<sha256>"}}
The lock must sit outside the snapshot. Its root must be a relative descendant
of the lock's directory. Pinning never waives manifest or license validation.
See updater.companions for the deliberately restricted supported family schemas.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from updater.companions import (CompanionError, LOCK_FORMAT, MAX_FILES, MAX_JSON_BYTES,
                                _object, inventory, parse_json, path_name, read_file, verify)
from updater.publication import checked_hash, digest
from updater.storage import _reject_links


def locked_source(lock, expected_sha):
    lock = Path(lock).absolute()
    _reject_links(lock)
    checked_hash(expected_sha)
    if not lock.is_file() or lock.stat().st_size > MAX_JSON_BYTES:
        raise CompanionError("Pinned companion lock is missing or too large")
    data = lock.read_bytes()
    if digest(data) != expected_sha:
        raise CompanionError("Companion lock SHA-256 mismatch")
    doc = _object(parse_json(data, "companion lock"), "companion input lock", ("format", "root", "files"), exact=True)
    if doc["format"] != LOCK_FORMAT:
        raise CompanionError("Unknown companion input lock format")
    root = lock.parent / path_name(doc["root"])
    _reject_links(root)
    files = _object(doc["files"], "pinned companion SHA map")
    if not files or len(files) > MAX_FILES:
        raise CompanionError("Pinned companion inventory is empty or too large")
    for name, sha in files.items():
        path_name(name)
        checked_hash(sha)
    return root, files


def prepare(output, source=None, *, locked_input=None, locked_sha256=None):
    if (source is None) == (locked_input is None):
        raise CompanionError("Exactly one local --source or --locked-input is required")
    if (locked_input is None) != (locked_sha256 is None):
        raise CompanionError("--locked-input requires an externally supplied --locked-sha256")
    if locked_input is not None:
        root, pinned = locked_source(locked_input, locked_sha256)
    else:
        # Do not let URL-shaped strings turn into local Windows drive paths.
        if "://" in str(source) or str(source).startswith("//"):
            raise CompanionError("Source must be a local directory, not a URL")
        root, pinned = Path(source).absolute(), None
    output = Path(output).absolute()
    _reject_links(output)
    _reject_links(output.parent)
    if not output.parent.is_dir():
        raise CompanionError("Companion output parent must already exist")
    if output == root or root in output.parents or output in root.parents:
        raise CompanionError("Input and output directories must not overlap")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise CompanionError("Companion output must be an empty directory")
    files, metadata = verify(root)
    if pinned is not None and files != pinned:
        raise CompanionError("Companion snapshot differs from its pinned SHA map")
    with TemporaryDirectory(prefix=".companions-", dir=output.parent) as temp:
        staged = Path(temp) / "site"
        staged.mkdir()
        for name, sha in files.items():
            data = read_file(root, name)
            if digest(data) != sha:
                raise CompanionError("Companion input changed during import")
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as handle:
                handle.write(data)
        if inventory(root) != set(files) or verify(staged) != (files, metadata):
            raise CompanionError("Companion closure changed during import")
        _reject_links(output)
        if output.exists():
            # rmdir refuses a concurrent writer rather than deleting their files.
            output.rmdir()
        os.replace(staged, output)
    return metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", required=True, type=Path)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--source", type=Path)
    inputs.add_argument("--locked-input", type=Path)
    parser.add_argument("--locked-sha256")
    args = parser.parse_args(argv)
    try:
        metadata = prepare(args.output, args.source, locked_input=args.locked_input, locked_sha256=args.locked_sha256)
    except (CompanionError, OSError, ValueError, TypeError, KeyError) as error:
        # Do not echo a local filename, source document, URL or subprocess stderr.
        print(f"Companion prepare aborted ({type(error).__name__}): invalid or unsupported local closure", file=sys.stderr)
        return 2
    print(json.dumps(metadata, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
