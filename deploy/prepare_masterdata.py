"""Sparse-clone the published MasterData repository for local replay/deck conversion."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nnnotes import deckdata, musicdata


REPOSITORY = "https://github.com/StarMoe-org/moenotes-masterdata.git"
REGIONS = {"tw": "hk-tw-mo", "en": "en", "kr": "kr", "jp": "jp"}
VERSION_URL = "https://metadata.bdon.moe/current_version.json"
DOCUMENT_LIMIT = 8 << 20
READ_ATTEMPTS = 5
READ_RETRY_DELAY = 1.0
RETRYABLE_HTTP_CODES = frozenset({429})
STORY_TABLES = ("MasterAdv", "MasterAdvChat", "MasterCharacter", "MasterCharacterFriendship", "MasterHomeSpot",
                "MasterStoryChapter", "MasterStoryEpisode", "MasterStoryFriendshipEpisode",
                "MasterStoryHomeSpotTapTalkEpisode", "MasterStoryLiveResultEpisode", "MasterText")


class PrepareError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_document(data: bytes, label: str) -> dict:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise PrepareError(f"Duplicate field in {label}")
        return result

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise PrepareError(f"Invalid JSON in {label}") from None
    if not isinstance(document, dict):
        raise PrepareError(f"Invalid document in {label}")
    return document


def data_path_for(entry: dict, slug: str) -> str:
    value = entry.get("data_path") or entry.get("snapshot_path") or slug
    if (not isinstance(value, str) or not value or value.startswith("/") or "\\" in value
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise PrepareError(f"Invalid repository data path for {slug}")
    return value


def sparse_paths(document: dict, tables=None, *, include_stories: bool = False) -> list[str]:
    selected = tuple(tables if tables is not None else (*musicdata.tables_of(True, False), "MasterCharacterCostume"))
    tables = tuple(dict.fromkeys((*selected, *(STORY_TABLES if include_stories else ()))))
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise PrepareError("Unsupported MasterData current_version schema")
    regions = document.get("regions")
    if not isinstance(regions, dict):
        raise PrepareError("Missing MasterData regions")
    paths = {"/current_version.json"}
    for code, slug in REGIONS.items():
        entry = regions.get(slug)
        if not isinstance(entry, dict):
            raise PrepareError(f"Missing MasterData version for {slug}")
        folder = data_path_for(entry, slug)
        paths.add(f"/{folder}/{deckdata.MANIFEST}")
        for table in tables:
            if not re.fullmatch(r"Master[A-Za-z0-9]+", table):
                raise PrepareError("Invalid table name from converter inventory")
            paths.add(f"/{folder}/{table}.json")
    return sorted(paths)


def checkout_sparse(root: Path, document: dict, *, include_stories: bool = False) -> list[str]:
    paths = sparse_paths(document, include_stories=include_stories)
    # Masterdata files are content-addressed; Git's Windows autocrlf must not rewrite their bytes.
    run_git("-C", str(root), "config", "core.autocrlf", "false")
    run_git("-C", str(root), "config", "core.eol", "lf")
    run_git("-C", str(root), "sparse-checkout", "init", "--no-cone")
    run_git("-C", str(root), "sparse-checkout", "set", "--no-cone", "--stdin",
            input_text="\n".join(paths) + "\n")
    run_git("-C", str(root), "read-tree", "-mu", "HEAD")
    return paths


def _retryable_http_status(code: int) -> bool:
    return code in RETRYABLE_HTTP_CODES or code >= 500


def _read_public_versions_once(opener, request) -> dict:
    with opener.open(request, timeout=30) as response:
        raw = response.read(DOCUMENT_LIMIT + 1)
    if len(raw) > DOCUMENT_LIMIT:
        raise PrepareError("Public version metadata exceeds size limit")
    document = parse_document(raw, "current public version")
    regions = document.get("regions")
    if not isinstance(regions, dict):
        raise PrepareError("Public version metadata has no regions")
    return regions


def read_public_versions(url: str, attempts: int = READ_ATTEMPTS, delay: float = READ_RETRY_DELAY) -> dict:
    opener = build_opener(NoRedirect)
    request = Request(url, headers={"User-Agent": "MoeNotesAssets/0.2 (isolated music verification)",
                                    "Cache-Control": "no-cache"})
    for attempt in range(max(1, attempts)):
        try:
            return _read_public_versions_once(opener, request)
        except HTTPError as error:
            if not _retryable_http_status(error.code):
                raise PrepareError("Cannot read current public version metadata") from None
        except (URLError, OSError, TimeoutError):
            pass
        except ValueError:
            raise PrepareError("Cannot read current public version metadata") from None
        if attempt + 1 < attempts:
            time.sleep(delay * (2 ** attempt))
    raise PrepareError("Cannot read current public version metadata") from None


def verify_version_alignment(local: dict, public: dict) -> None:
    local_regions = local["regions"]
    for slug in REGIONS.values():
        a, b = local_regions.get(slug), public.get(slug)
        if not isinstance(a, dict) or not isinstance(b, dict):
            raise PrepareError(f"Missing version while comparing MasterData region {slug}")
        fields = ("version", "resource_version", "resource_hash")
        if any(a.get(field) != b.get(field) for field in fields):
            raise PrepareError(f"MasterData GitHub mirror is behind current metadata for {slug}")


def run_git(*args: str, cwd: Path | None = None, input_text: str | None = None) -> str:
    try:
        result = subprocess.run(["git", *args], cwd=cwd, input=input_text, text=True,
                                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as error:
        raise PrepareError("git is required to clone MasterData") from error
    except subprocess.CalledProcessError as error:
        # Git's stderr can contain environment-provided URL credentials; never echo it.
        raise PrepareError(f"git operation failed with exit code {error.returncode}") from None
    return result.stdout.strip()


def refresh_checkout(root: Path) -> None:
    run_git("-C", str(root), "fetch", "--quiet", "--depth=1", "origin", "main")
    run_git("-C", str(root), "reset", "--quiet", "--hard", "FETCH_HEAD")


def prepare(root: Path, version_url: str = VERSION_URL, *, include_stories: bool = False,
            refresh: bool = False) -> dict:
    root = root.absolute()
    if root.exists():
        if root.is_symlink() or not (root / ".git").is_dir():
            raise PrepareError("MasterData clone path already exists and is not a Git repository")
        remote = run_git("-C", str(root), "remote", "get-url", "origin")
        if remote.removesuffix(".git") != REPOSITORY.removesuffix(".git"):
            raise PrepareError("MasterData clone has an unexpected origin")
        if refresh:
            refresh_checkout(root)
    else:
        root.parent.mkdir(parents=True, exist_ok=True)
        run_git("clone", "--quiet", "--depth=1", "--filter=blob:none", "--no-checkout",
                "--single-branch", "--branch", "main", REPOSITORY, str(root))

    current = run_git("-C", str(root), "show", "HEAD:current_version.json")
    local = parse_document(current.encode("utf-8"), "cloned current_version.json")
    paths = checkout_sparse(root, local, include_stories=include_stories)
    current_path = root / "current_version.json"
    if current_path.is_symlink() or not current_path.is_file():
        raise PrepareError("Sparse checkout is missing current_version.json")
    public = read_public_versions(version_url)
    verify_version_alignment(local, public)
    revision = run_git("-C", str(root), "rev-parse", "HEAD")
    return {"root": str(root), "revision": revision, "sparse_files": len(paths), "regions": sorted(local["regions"])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--version-url", default=VERSION_URL)
    parser.add_argument("--include-stories", action="store_true", help="include the nnnotes story and Live2D input tables")
    parser.add_argument("--refresh", action="store_true",
                        help="fetch and reset an existing clone to the latest origin/main before reading it")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare(args.root, args.version_url, include_stories=args.include_stories,
                                 refresh=args.refresh), sort_keys=True))
    except (PrepareError, OSError, ValueError) as error:
        print(f"MasterData prepare aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
