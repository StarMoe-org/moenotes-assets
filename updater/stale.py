"""Detect published score catalogs that are stale against the live metadata.

This module is meant to run after language updates and before recognition/player
assembly.  It compares every language in ``updater.pipeline.SOURCES`` order against
live metadata using the normal C# asset-source process, prints the comma-separated
stale languages to stdout (empty when everything is fresh), and exits 0.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .pipeline import SOURCES, ConflictDuringBuild
from .publication import IntegrityError, digest
from .source import SourceError, open_source
from .storage import LocalStore


DEFAULT_ASSEMBLY = Path("CSharp/bin/Release/net10.0/MoenotesAssets.dll")
SCORES_POINTER = "published/scores/current.json"
SCORES_FORMAT = "moenotes.scores/1"
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _published_languages(store):
    """Return the scores publication ``languages`` map, or None when incomplete/unreadable."""
    if isinstance(store, LocalStore):
        local = store
    else:
        root = Path(store)
        if not root.is_dir():
            return None
        local = LocalStore(root)
    pointer = local.read(SCORES_POINTER)
    if not pointer:
        return None
    try:
        pointer_document = json.loads(pointer[0])
    except (ValueError, TypeError):
        return None
    revision = pointer_document.get("revision") if isinstance(pointer_document, dict) else None
    if not isinstance(revision, str) or not _HEX64.fullmatch(revision):
        return None
    version = local.read(f"published/scores/versions/{revision}.json")
    if not version:
        return None
    raw = version[0]
    if digest(raw) != revision:
        return None
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if (not isinstance(document, dict)
            or document.get("format") != SCORES_FORMAT
            or not isinstance(document.get("languages"), dict)):
        return None
    return document["languages"]


def _valid_origin(scope, region, locale):
    if not isinstance(scope, dict):
        return None
    origin = scope.get("source")
    if not isinstance(origin, dict):
        return None
    if (origin.get("region"), origin.get("locale")) != (region, locale):
        return None
    for field in ("resource_version", "snapshot"):
        value = origin.get(field)
        if not isinstance(value, str) or not value:
            return None
    return origin


def find_stale_languages(store, source):
    """Return stale languages in ``SOURCES`` order for a local store and opened source."""
    languages = _published_languages(store)
    if languages is None:
        return list(SOURCES)
    stale = set()
    planned_regions = {}
    for language, (region, locale) in SOURCES.items():
        origin = _valid_origin(languages.get(language), region, locale)
        if origin is None:
            stale.add(language)
            continue
        probe = origin.get("probe")
        known = probe if isinstance(probe, str) and probe else None
        reply = source.plan_scores(region, locale, known=known)
        if not isinstance(reply, dict):
            stale.add(language)
            continue
        reply_source = reply.get("source")
        if not isinstance(reply_source, dict):
            reply_source = {}
        planned_regions[language] = reply.get("metadata_region") or reply_source.get("metadata_region")
        if reply.get("unchanged") is True:
            continue
        if ((reply_source.get("region"), reply_source.get("locale")) != (region, locale)
                or (reply_source.get("resource_version"), reply_source.get("snapshot"))
                != (origin["resource_version"], origin["snapshot"])):
            stale.add(language)
    summary = source.finish()
    stable = set(summary.get("stable", ())) if isinstance(summary, dict) else set()
    for language, planned_region in planned_regions.items():
        if planned_region not in stable:
            stale.add(language)
    return [language for language in SOURCES if language in stale]


def _error_message(error):
    if isinstance(error, (IntegrityError, SourceError, ConflictDuringBuild)):
        detail = " ".join(str(error).split())[:512]
        return f"Stale check aborted ({type(error).__name__}): {detail}"
    return f"Stale check aborted ({type(error).__name__}); verify the current revision before retrying."


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="C# TOML with version_url and regions")
    parser.add_argument("--store", required=True, type=Path, help="Local publication store directory")
    parser.add_argument("--assembly", type=Path, default=DEFAULT_ASSEMBLY,
                        help="Built C# MoenotesAssets.dll")
    args = parser.parse_args(argv)
    if not args.config.is_file():
        print("Stale check aborted (FileNotFoundError): TOML config is missing", file=sys.stderr)
        return 2
    if not args.assembly.is_file():
        print("Stale check aborted (FileNotFoundError): C# assembly is missing; build CSharp in Release mode first",
              file=sys.stderr)
        return 2
    try:
        with open_source(args.assembly, args.config) as source:
            stale = find_stale_languages(args.store, source)
    except ConflictDuringBuild as error:
        print(_error_message(error), file=sys.stderr)
        return 75
    except Exception as error:
        print(_error_message(error), file=sys.stderr)
        return 2
    print(",".join(stale))
    return 0


if __name__ == "__main__":
    sys.exit(main())
