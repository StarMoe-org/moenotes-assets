"""Package and fetch verified C#-derived APK data bundles (no raw APKs)."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


BUNDLE_FORMAT = 1
BUNDLE_NAME = "apk-data-bundle.tar.gz"
MANIFEST_NAME = "apk-data-manifest.json"
MAX_MANIFEST_BYTES = 1 << 20
MAX_BUNDLE_BYTES = 256 << 20
MAX_FILES = 100000
MAX_EXTRACTED_BYTES = 1 << 30
FORBIDDEN_SUFFIXES = (".apk", ".apks", ".xapk", ".bundle", ".unity3d")
STORY_SUFFIXES = (".json", ".png", ".glsl")


class ApkBundleError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _validate_story_runtime(root: Path, doc: dict, label: str) -> set[str]:
    runtime = doc.get("storyRuntime")
    if runtime is None:
        return set()
    if not isinstance(runtime, dict) or set(runtime) != {"entries"} or not isinstance(runtime["entries"], dict):
        raise ApkBundleError(f"{label} has an invalid storyRuntime manifest")
    referenced = set()
    metadata = {}
    for key, entry in runtime["entries"].items():
        if not isinstance(key, str) or not key or len(key) > 1024 or any(ord(c) < 32 for c in key):
            raise ApkBundleError(f"{label} storyRuntime key is invalid")
        if not isinstance(entry, dict) or set(entry) != {"document", "artifacts"}:
            raise ApkBundleError(f"{label} storyRuntime entry is invalid: {key}")
        document, artifacts = entry["document"], entry["artifacts"]
        if not isinstance(document, str) or not isinstance(artifacts, list) or not artifacts:
            raise ApkBundleError(f"{label} storyRuntime entry is incomplete: {key}")
        names = set()
        document_path = None
        for artifact in artifacts:
            if not isinstance(artifact, dict) or set(artifact) != {"name", "path", "mediaType", "bytes", "sha256"}:
                raise ApkBundleError(f"{label} storyRuntime artifact is invalid in {key}")
            name, path, media, size, sha = (artifact["name"], artifact["path"], artifact["mediaType"],
                                            artifact["bytes"], artifact["sha256"])
            if (not isinstance(name, str) or not isinstance(path, str) or not isinstance(media, str)
                    or name in names or not isinstance(sha, str) or len(sha) != 64
                    or any(c not in "0123456789abcdef" for c in sha) or type(size) is not int or size <= 0):
                raise ApkBundleError(f"{label} storyRuntime artifact metadata is invalid in {key}")
            names.add(name)
            if name in ("prefab.json", "asset.json"):
                if (media != "application/json" or path != document or document_path is not None
                        or not re.fullmatch(r"story-runtime/entries/[0-9a-f]{64}\.json", path)):
                    raise ApkBundleError(f"{label} storyRuntime document is invalid in {key}")
                document_path = path
            elif name.startswith("assets/"):
                match = re.fullmatch(r"assets/([0-9a-f]{64})\.png", name)
                if (match is None or match.group(1) != sha or media != "image/png"
                        or path != "story-runtime/" + name):
                    raise ApkBundleError(f"{label} storyRuntime PNG is invalid in {key}")
            elif name.startswith("shaders/"):
                if "\\" in name or name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
                    raise ApkBundleError(f"{label} storyRuntime shader path is invalid in {key}")
                if name.endswith(".json"):
                    expected_media, extension = "application/json", ".json"
                elif name.endswith(".glsl"):
                    expected_media, extension = "text/plain; charset=utf-8", ".glsl"
                else:
                    raise ApkBundleError(f"{label} storyRuntime shader extension is invalid in {key}")
                if media != expected_media or path != f"story-runtime/shaders/{sha}{extension}":
                    raise ApkBundleError(f"{label} storyRuntime shader is invalid in {key}")
            else:
                raise ApkBundleError(f"{label} storyRuntime artifact name is invalid in {key}")
            if path in metadata:
                if metadata[path] != (sha, size, media):
                    raise ApkBundleError(f"{label} storyRuntime artifact conflicts: {path}")
                continue
            file = root / path
            if not file.is_file() or file.is_symlink():
                raise ApkBundleError(f"{label} storyRuntime artifact is missing: {path}")
            data = file.read_bytes()
            if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                raise ApkBundleError(f"{label} storyRuntime artifact digest mismatch: {path}")
            if path.endswith(".png") and not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ApkBundleError(f"{label} storyRuntime PNG header mismatch: {path}")
            metadata[path] = (sha, size, media)
            referenced.add(path)
        if document_path is None or document_path != document:
            raise ApkBundleError(f"{label} storyRuntime entry has no document: {key}")
    return referenced


def _validate_derived_dir(root: Path, label: str, *, allow_subdir: str | None = None) -> dict:
    if not root.is_dir() or root.is_symlink():
        raise ApkBundleError(f"{label} directory is missing: {root}")
    apk_json = root / "apk.json"
    source_json = root / "source.json"
    if not apk_json.is_file() or not source_json.is_file():
        raise ApkBundleError(f"{label} must contain apk.json and source.json")
    for item in root.rglob("*"):
        if item.is_symlink():
            raise ApkBundleError(f"{label} contains symlink: {item.name}")
        if item.suffix.lower() in FORBIDDEN_SUFFIXES:
            raise ApkBundleError(f"{label} must not contain raw APK or bundle files: {item.name}")
    doc = json.loads(apk_json.read_bytes())
    src = json.loads(source_json.read_bytes())
    if doc.get("format") != 1 or src.get("format") != 1:
        raise ApkBundleError(f"{label} has unsupported apk.json/source.json format")
    derived = doc.get("apk", {})
    if derived.get("sha256") != src.get("baseSha256") or derived.get("bytes") != src.get("baseBytes"):
        raise ApkBundleError(f"{label} apk.json does not match source.json provenance")
    if derived.get("assetsSha256") != src.get("assetsSha256"):
        raise ApkBundleError(f"{label} apk.json asset split digests do not match source.json")
    files = []
    story_actual = set()
    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(root)
        if allow_subdir and rel.parts[0] == allow_subdir:
            continue
        files.append((rel.as_posix(), item))
        if rel.parts[0] == "story-runtime":
            if item.suffix.lower() not in STORY_SUFFIXES:
                raise ApkBundleError(f"{label} story-runtime has an unsupported file extension: {rel.as_posix()}")
            story_actual.add(rel.as_posix())
    story_referenced = _validate_story_runtime(root, doc, label)
    if story_actual != story_referenced:
        raise ApkBundleError(f"{label} story-runtime files are missing or unreferenced")
    return {
        "package": src["package"],
        "versionCode": src["versionCode"],
        "versionName": src.get("versionName", ""),
        "baseSha256": src["baseSha256"],
        "scriptsSha256": src.get("scriptsSha256"),
        "files": files,
    }


def package_bundle(intl_dir: Path, jp_dir: Path, output_dir: Path) -> dict:
    intl = _validate_derived_dir(intl_dir, "intl", allow_subdir="jp")
    jp = _validate_derived_dir(jp_dir, "jp")
    output_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = output_dir / BUNDLE_NAME
    manifest_path = output_dir / MANIFEST_NAME

    entries: list[tuple[str, Path]] = []
    for rel, path in intl["files"]:
        entries.append((rel, path))
    for rel, path in jp["files"]:
        entries.append((f"jp/{rel}", path))
    entries.sort(key=lambda item: item[0])
    if len(entries) > MAX_FILES:
        raise ApkBundleError(f"Derived APK data exceeds the file limit ({len(entries)} > {MAX_FILES})")
    if sum(path.stat().st_size for _, path in entries) > MAX_EXTRACTED_BYTES:
        raise ApkBundleError("Derived APK data exceeds the extracted size limit")

    with tarfile.open(bundle_path, "w:gz", compresslevel=6, format=tarfile.PAX_FORMAT) as archive:
        for arcname, file_path in entries:
            data = file_path.read_bytes()
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            archive.addfile(info, io.BytesIO(data))

    bundle_sha = _sha256_file(bundle_path)
    bundle_bytes = bundle_path.stat().st_size
    manifest = {
        "format": BUNDLE_FORMAT,
        "bundle": BUNDLE_NAME,
        "sha256": bundle_sha,
        "bytes": bundle_bytes,
        "fileCount": len(entries),
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "intl": {k: intl[k] for k in ("package", "versionCode", "versionName", "baseSha256", "scriptsSha256")},
        "jp": {k: jp[k] for k in ("package", "versionCode", "versionName", "baseSha256", "scriptsSha256")},
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _download_bytes(url: str, max_bytes: int, token: str | None = None) -> bytes:
    headers = {"User-Agent": "moenotes-assets-apk-fetch/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=60) as resp:
            data = resp.read(max_bytes + 1)
    except (HTTPError, URLError, OSError) as error:
        raise ApkBundleError(f"Failed to download {url}: {error}") from error
    if len(data) > max_bytes:
        raise ApkBundleError(f"Downloaded payload exceeded size limit ({max_bytes} bytes): {url}")
    return data


def extract_verified_bundle(manifest_bytes: bytes, bundle_bytes: bytes, output_dir: Path) -> dict:
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ApkBundleError(f"Output directory is not empty: {output_dir}")
    manifest = json.loads(manifest_bytes)
    if manifest.get("format") != BUNDLE_FORMAT:
        raise ApkBundleError("Unsupported apk-data manifest format")
    expected_sha = manifest.get("sha256")
    actual_sha = hashlib.sha256(bundle_bytes).hexdigest()
    if not isinstance(expected_sha, str) or actual_sha != expected_sha:
        raise ApkBundleError(f"apk-data bundle SHA-256 mismatch (expected {expected_sha}, got {actual_sha})")
    if len(bundle_bytes) != manifest.get("bytes"):
        raise ApkBundleError("apk-data bundle byte length mismatch")

    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="apk-data-extract-", dir=output_dir.parent) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as archive:
            members = archive.getmembers()
            if len(members) > MAX_FILES:
                raise ApkBundleError(f"Derived bundle exceeds the file limit ({len(members)} > {MAX_FILES})")
            if manifest.get("fileCount") is not None and manifest.get("fileCount") != len(members):
                raise ApkBundleError("Derived bundle file count does not match its manifest")
            total = 0
            for member in members:
                if not member.isfile():
                    raise ApkBundleError(f"Unsupported tar member type: {member.name}")
                rel = Path(member.name)
                if rel.is_absolute() or ".." in rel.parts or any(part in ("", ".") for part in rel.parts):
                    raise ApkBundleError(f"Unsafe tar member path: {member.name}")
                if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
                    raise ApkBundleError(f"Raw APK or bundle forbidden in derived bundle: {member.name}")
                target = (stage / rel).resolve()
                if not target.is_relative_to(stage.resolve()):
                    raise ApkBundleError(f"Tar member escapes staging directory: {member.name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise ApkBundleError(f"Failed to read tar member: {member.name}")
                data = extracted.read()
                total += len(data)
                if total > MAX_EXTRACTED_BYTES:
                    raise ApkBundleError("Derived bundle exceeds the extracted size limit")
                target.write_bytes(data)
        _validate_derived_dir(stage, "intl", allow_subdir="jp")
        _validate_derived_dir(stage / "jp", "jp")
        for item in stage.iterdir():
            shutil.move(str(item), str(output_dir / item.name))
    return manifest


def fetch_from_release(repo: str, tag: str, output_dir: Path, *, token: str | None = None) -> dict:
    base = f"https://github.com/{repo}/releases/download/{tag}"
    manifest_bytes = _download_bytes(f"{base}/{MANIFEST_NAME}", MAX_MANIFEST_BYTES, token=token)
    bundle_bytes = _download_bytes(f"{base}/{BUNDLE_NAME}", MAX_BUNDLE_BYTES, token=token)
    manifest = extract_verified_bundle(manifest_bytes, bundle_bytes, output_dir)
    print(
        f"[apk-data] stage=cache-fetch status=ok repo={repo} tag={tag} "
        f"intl_vc={manifest['intl']['versionCode']} jp_vc={manifest['jp']['versionCode']} "
        f"sha256={manifest['sha256'][:12]} files={manifest['fileCount']}",
        file=sys.stderr,
        flush=True,
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    pkg = sub.add_parser("package", help="Package verified intl and jp apk-data directories into a tarball + manifest")
    pkg.add_argument("--intl-dir", required=True, type=Path)
    pkg.add_argument("--jp-dir", required=True, type=Path)
    pkg.add_argument("--output", required=True, type=Path)

    get = sub.add_parser("fetch", help="Download and verify apk-data bundle from a GitHub Release")
    get.add_argument("--repo", required=True, help="GitHub owner/repo, e.g. StarMoe-org/moenotes-assets")
    get.add_argument("--tag", default="apk-data-latest")
    get.add_argument("--output", required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "package":
            result = package_bundle(args.intl_dir, args.jp_dir, args.output)
        else:
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
            result = fetch_from_release(args.repo, args.tag, args.output, token=token)
    except Exception as error:
        print(f"[apk-data] stage={args.command} status=failed error={type(error).__name__}: {error}", file=sys.stderr, flush=True)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
