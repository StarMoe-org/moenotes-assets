"""Download, verify and extract the pinned ournotes-deck WASM engines (replay + recommend).

The deck model version/commit comes from the installed ``ournotes-sim`` package. Both
release packages are downloaded from ``empty-sekai/ournotes-deck`` tag ``v<version>``,
checked against the release's ``SHA256SUMS`` and then validated through
``nnnotes.replaydata._package`` so ``build-info.json`` and both web files must match
the installed model commit.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RELEASES = "https://github.com/empty-sekai/ournotes-deck/releases/download"
MODULES = ("replay", "recommend")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
DOWNLOAD_LIMIT = 256 << 20
SUMS_LIMIT = 1 << 20
REDIRECT_CODES = {301, 302, 303, 307, 308}


class DeckWasmError(RuntimeError):
    """A checked condition that stops the preparation (message is safe to print)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require(condition, message):
    if not condition:
        raise DeckWasmError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def deck_identity(info=None):
    """Return (version, commit) of the installed ournotes-sim deck model."""
    if info is None:
        try:
            import ournotes_sim
        except ImportError:
            raise DeckWasmError("ournotes-sim is not installed; install nnnotes with its deck extra") from None
        try:
            info = ournotes_sim.info()
        except Exception as error:
            raise DeckWasmError("ournotes-sim did not report its package identity") from error
    require(isinstance(info, dict), "ournotes-sim identity is invalid")
    version, commit = info.get("version"), info.get("commit")
    require(isinstance(version, str) and VERSION.fullmatch(version), "ournotes-sim reports an invalid version")
    require(isinstance(commit, str) and COMMIT.fullmatch(commit), "ournotes-sim is not a release build (no commit)")
    return version, commit


def fetch_bytes(url, *, token=None, timeout=300, limit=DOWNLOAD_LIMIT):
    """One GET with retries; Authorization is only sent to github.com and dropped on redirects."""
    headers = {"User-Agent": "moenotes-assets-deck-wasm", "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
    for attempt in range(4):
        current = url
        try:
            for _ in range(6):
                host = (urllib.parse.urlsplit(current).hostname or "").lower()
                request_headers = dict(headers)
                if token and host in ("github.com", "api.github.com"):
                    request_headers["Authorization"] = f"Bearer {token}"
                request = urllib.request.Request(current, headers=request_headers)
                try:
                    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
                        expected_length = response.headers.get("Content-Length")
                        data = response.read(limit + 1)
                        if len(data) > limit:
                            raise DeckWasmError("downloaded file exceeds size limit")
                        if expected_length is not None and expected_length.isdigit() and int(expected_length) != len(data):
                            raise http.client.IncompleteRead(data, max(0, int(expected_length) - len(data)))
                        return data
                except urllib.error.HTTPError as error:
                    if error.code in REDIRECT_CODES:
                        location = error.headers.get("Location")
                        require(bool(location), f"HTTP {error.code} without Location: {current}")
                        current = urllib.parse.urljoin(current, location)
                        continue
                    if error.code in (429, 500, 502, 503, 504) and attempt < 3:
                        break
                    raise DeckWasmError(f"HTTP {error.code}: {current}") from None
            else:
                raise DeckWasmError(f"too many redirects: {url}")
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as error:
            if attempt == 3:
                raise DeckWasmError(f"transport failed ({type(error).__name__}): {url}") from None
        time.sleep(1 + 2 * attempt)
    raise DeckWasmError(f"unreachable: {url}")


def parse_sums(raw):
    """Parse sha256sum output into {name: digest}; rejects duplicate or malformed entries."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DeckWasmError("SHA256SUMS is not valid UTF-8") from None
    sums = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *]([^\r\n]+)", line)
        require(match is not None, "Malformed SHA256SUMS line")
        checksum, name = match[1], match[2]
        require(name not in sums, f"Duplicate SHA256SUMS entry: {name}")
        require("/" not in name and "\\" not in name and name not in (".", ".."), "Unsafe SHA256SUMS entry")
        sums[name] = checksum
    require(bool(sums), "SHA256SUMS is empty")
    return sums


def download_cached(url, target, expected_sha256, *, token=None):
    """Use a cached verified file or download and verify it before returning the path."""
    require(isinstance(expected_sha256, str) and SHA256.fullmatch(expected_sha256), "Invalid expected SHA-256")
    if target.is_file() and not target.is_symlink():
        data = target.read_bytes()
        if len(data) <= DOWNLOAD_LIMIT and digest(data) == expected_sha256:
            return target
    target.parent.mkdir(parents=True, exist_ok=True)
    require(not target.parent.is_symlink() and not target.is_symlink(), "Cache path contains a symlink")
    data = None
    for attempt in range(4):
        candidate = fetch_bytes(url, token=token)
        if digest(candidate) == expected_sha256:
            data = candidate
            break
        if attempt < 3:
            time.sleep(2 + 2 * attempt)
    require(data is not None, f"{target.name}: SHA-256 differs from SHA256SUMS")
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    return target


def _member_path(name):
    require(isinstance(name, str) and name and "\\" not in name and not name.startswith("/"),
            "Archive member has an unsafe path")
    parts = name.rstrip("/").split("/")
    require(all(part not in ("", ".", "..") for part in parts), "Archive member has an unsafe path")
    require(not any("\x00" in part for part in parts), "Archive member has an unsafe path")
    return parts


def extract_package(archive_path, destination, *, module, version):
    """Safely extract ``ournotes-<module>-wasm-v<version>`` into ``destination``.

    Rejects symlinks, hardlinks, devices, duplicate members, absolute paths and any
    member escaping the expected single top-level directory.
    """
    destination = Path(destination)
    require(destination.parent.is_dir(), "Output parent directory does not exist")
    require(not destination.exists(), f"{destination} already exists")
    top = f"ournotes-{module}-wasm-v{version}"
    seen = set()
    files = {}
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                require(member.isfile() or member.isdir(), "Archive contains a non-regular member or symlink")
                require(not member.issym() and not member.islnk() and not member.isdev(),
                        "Archive contains a symlink, link or device")
                parts = _member_path(member.name)
                require(parts[0] == top, "Archive member is outside the expected package directory")
                if len(parts) == 1:
                    require(member.isdir(), "Archive top-level entry is not a directory")
                    continue
                relative = "/".join(parts[1:])
                require(relative not in seen, "Archive contains duplicate members")
                seen.add(relative)
                if member.isfile():
                    require(member.size <= DOWNLOAD_LIMIT, "Archive member exceeds size limit")
                    handle = archive.extractfile(member)
                    require(handle is not None, "Archive member is unreadable")
                    data = handle.read(member.size + 1)
                    require(len(data) == member.size, "Archive member size differs")
                    files[relative] = data
                else:
                    files.setdefault(relative + "/", None)
    except (OSError, tarfile.TarError) as error:
        raise DeckWasmError(f"{archive_path.name}: invalid tar.gz archive ({type(error).__name__})") from None
    for required in ("build-info.json", f"web/ournotes_{module}_wasm.js",
                     f"web/ournotes_{module}_wasm_bg.wasm"):
        require(required in files and files[required] is not None, f"{archive_path.name}: missing {required}")
    temporary = Path(tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent))
    try:
        for relative, data in files.items():
            target = temporary.joinpath(*relative.rstrip("/").split("/"))
            require(temporary.resolve() in target.resolve().parents,
                    "Archive member escapes its destination")
            if data is None:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        os.replace(temporary, destination)
    except BaseException:
        import shutil
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def validate_package(directory, module, version, commit):
    """Validate build-info.json and web files against the pinned model commit."""
    directory = Path(directory)
    try:
        from nnnotes import deckdata, replaydata
    except ImportError:
        raise DeckWasmError("nnnotes is not installed") from None
    try:
        replaydata._package({}, directory, {"commit": commit}, module, module)
    except deckdata.DeckDataError as error:
        raise DeckWasmError(str(error)) from None
    except OSError as error:
        raise DeckWasmError(f"{module} engine package is incomplete ({type(error).__name__})") from None
    try:
        info = json.loads((directory / "build-info.json").read_bytes())
    except (OSError, ValueError):
        raise DeckWasmError(f"{module} engine build-info.json is unreadable") from None
    require(isinstance(info, dict) and info.get("commit") == commit,
            f"{module} engine build-info.json commit differs from the pinned deck model")
    require(info.get("kind") == "wasm" and info.get("module") == module,
            f"{module} engine build-info.json does not describe the {module} WASM package")
    if "version" in info:
        require(info["version"] == version, f"{module} engine build-info.json version differs from {version}")
    return info


def prepare(output, cache=None, *, token=None, identity=None):
    """Prepare <output>/replay and <output>/recommend and return compact metadata."""
    version, commit = deck_identity(identity)
    token = token if token is not None else os.environ.get("GITHUB_TOKEN") or None
    output = Path(output).absolute()
    require(not output.is_symlink(), "Output directory must not be a symlink")
    require(not any(parent.is_symlink() for parent in output.parents), "Output path contains a symlink")
    output.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(cache).absolute() if cache is not None else None
    if cache_dir is not None:
        require(not cache_dir.is_symlink() and not any(parent.is_symlink() for parent in cache_dir.parents),
                "Cache path contains a symlink")
        cache_dir.mkdir(parents=True, exist_ok=True)
    work = output if cache_dir is None else cache_dir
    base = f"{RELEASES}/v{version}"
    sums = parse_sums(fetch_bytes(f"{base}/SHA256SUMS", token=token, limit=SUMS_LIMIT))
    directories = {}
    for module in MODULES:
        name = f"ournotes-{module}-wasm-v{version}.tar.gz"
        require(name in sums, f"ournotes-deck v{version} publishes no {name}")
        archive = download_cached(f"{base}/{name}", work / name, sums[name], token=token)
        destination = output / module
        extract_package(archive, destination, module=module, version=version)
        validate_package(destination, module, version, commit)
        directories[module] = destination
    return {"replay_dir": str(directories["replay"]), "recommend_dir": str(directories["recommend"]),
            "version": version, "commit": commit}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cache", type=Path, help="Optional download cache directory")
    args = parser.parse_args(argv)
    try:
        metadata = prepare(args.output, args.cache)
    except (DeckWasmError, OSError, ValueError) as error:
        print(f"Deck WASM prepare aborted: {error}", file=sys.stderr)
        return 2
    print(json.dumps(metadata, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
