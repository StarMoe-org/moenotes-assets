"""Content-addressed Story atomic pool primitives shared by the seed migrator and incremental producer (M7).

Layout under ``<pool_dir>/story-pool/`` (aligned with deploy/moenotes-assets.nginx.conf and ssh_gate.py):
  assets/<sha>.<ext>[.gz]                  public immutable content-addressed blobs
  models/<id>.json                         public model manifests
  internal/manifests/<region>/<advId>.json  private thin story manifests (never under public dirs)
  internal/pool-ready-<region>.json        private ready index (moenotes.story-index-lite/1)

No S3 / object storage SDK: synchronization uses rsync over SSH (``pool-push``) only.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import tempfile
import threading
import time
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

STORY_MANIFEST_FORMAT = "ournotes.story-manifest/2"
STORIES_INDEX_FORMAT = "ournotes.stories/1"
POOL_READY_FORMAT = "moenotes.story-index-lite/1"

ASSET_PATH_RE = re.compile(r"^assets/[0-9a-f]{64}\.[a-z0-9]+(?:\.gz)?$")
_ASSET_SHA_RE = re.compile(r"^assets/([0-9a-f]{64})\.[a-z0-9]+(?:\.gz)?$")
MODEL_PATH_RE = re.compile(r"^models/[a-z0-9_]+\.json$")
MODEL_ID_RE = re.compile(r"^[a-z0-9_]+$")
REGION_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
LANG_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
BLOAT_STORY_JSON_RE = re.compile(r"^story/\d+\.json$")

DEFAULT_POOL_USER = "moenotes-assets-deploy"
DEFAULT_POOL_PORT = 22
POOL_RRSYNC_GATE = "pool-push"

_READY_WRITE_LOCK = threading.Lock()


class StoryPoolError(RuntimeError):
    """A story or atomic blob failed pool verification."""


def is_nonnegative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def validate_region(region: str) -> str:
    if not isinstance(region, str) or not REGION_RE.fullmatch(region):
        raise StoryPoolError(f"invalid pool region: {region!r}")
    return region


def is_bloat_logical_path(path: str) -> bool:
    """Non-runtime bloat exported alongside story manifests that the player never reads from `files`."""
    if path.startswith("sources/") or path == "sources":
        return True
    if path.startswith("resources/") or path == "resources":
        return True
    if BLOAT_STORY_JSON_RE.fullmatch(path):
        return True
    return False


def _validate_logical_key(key: Any) -> None:
    if not isinstance(key, str) or not key or "\\" in key or "?" in key or "#" in key or key.startswith("/"):
        raise StoryPoolError(f"invalid logical story file key: {key!r}")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise StoryPoolError(f"unsafe logical story file key: {key!r}")


def sanitize_descriptor(entry: Any) -> dict[str, Any]:
    """Validate one manifest file descriptor (single `{asset, size, stored?}` or split `{parts}`)."""
    if not isinstance(entry, dict):
        raise StoryPoolError("story file descriptor must be an object")
    has_asset = "asset" in entry
    has_parts = "parts" in entry
    if has_asset == has_parts:
        raise StoryPoolError("file descriptor must have exactly one of asset or parts")

    if has_asset:
        asset = entry.get("asset")
        if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
            raise StoryPoolError(f"invalid content-addressed asset path: {asset!r}")
        out: dict[str, Any] = {"asset": asset}
        size = entry.get("size")
        stored = entry.get("stored")
        if size is not None:
            if not is_nonnegative_int(size):
                raise StoryPoolError(f"invalid asset size for {asset}")
            out["size"] = size
        if stored is not None:
            if not is_nonnegative_int(stored):
                raise StoryPoolError(f"invalid asset stored size for {asset}")
            out["stored"] = stored
        return out

    parts = entry.get("parts")
    if not isinstance(parts, list) or not parts:
        raise StoryPoolError("split descriptor parts must be a non-empty list")
    clean_parts: list[list[Any]] = []
    for part in parts:
        if not isinstance(part, (list, tuple)) or len(part) not in (2, 3, 4):
            raise StoryPoolError(f"invalid split part tuple: {part!r}")
        key, asset = part[0], part[1]
        if not isinstance(key, str) or not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
            raise StoryPoolError(f"invalid split part entry: {part!r}")
        clean: list[Any] = [key, asset]
        if len(part) >= 3:
            size = part[2]
            if size is not None and not is_nonnegative_int(size):
                raise StoryPoolError(f"invalid split part size: {part!r}")
            clean.append(size)
        if len(part) == 4:
            stored = part[3]
            if stored is not None and not is_nonnegative_int(stored):
                raise StoryPoolError(f"invalid split part stored size: {part!r}")
            clean.append(stored)
        clean_parts.append(clean)
    out = {"parts": clean_parts}
    size = entry.get("size")
    if size is not None:
        if not is_nonnegative_int(size):
            raise StoryPoolError("invalid outer size on split descriptor")
        out["size"] = size
    return out


def iter_descriptor_blobs(entry: Any) -> list[tuple[str, int | None, int | None]]:
    """Expand a clean descriptor to `(asset, size, stored)` blob tuples (works for 2/3/4-tuple parts too)."""
    clean = sanitize_descriptor(entry)
    if "asset" in clean:
        return [(clean["asset"], clean.get("size"), clean.get("stored"))]
    out: list[tuple[str, int | None, int | None]] = []
    for part in clean["parts"]:
        size = part[2] if len(part) >= 3 else None
        stored = part[3] if len(part) == 4 else None
        out.append((part[1], size, stored))
    return out


def sanitize_files(files: Any) -> dict[str, dict[str, Any]]:
    if files is None:
        return {}
    if not isinstance(files, dict):
        raise StoryPoolError("story manifest files must be an object")
    clean: dict[str, dict[str, Any]] = {}
    for key in sorted(files):
        if is_bloat_logical_path(key):
            continue
        _validate_logical_key(key)
        clean[key] = sanitize_descriptor(files[key])
    return clean


def verify_overlay_closure(playback_mode: int, files: dict[str, Any], languages: dict[str, Any], host: Any) -> None:
    """Hard closure gate for Overlay (`playbackMode == 1`) episodes; failing stories are never marked ready."""
    if playback_mode != 1:
        return
    lang_groups = list(languages.values())

    def present(key: str) -> bool:
        if key in files:
            return True
        return bool(lang_groups) and all(key in group["files"] for group in lang_groups)

    for required in ("ui/simple/ui.json", "ui/simple/fonts.json", "ui/languages.json", "host/host.json"):
        if not present(required):
            raise StoryPoolError(f"Overlay story is missing required runtime file {required}")
    if not isinstance(host, dict):
        raise StoryPoolError("Overlay story manifest is missing host metadata")
    kind = host.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise StoryPoolError("Overlay story host.kind must be a non-empty string")
    if host.get("doc") != "host/host.json" or host.get("ui") != "ui/simple/ui.json":
        raise StoryPoolError("Overlay story host doc/ui must be host/host.json and ui/simple/ui.json")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, value: Any) -> None:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    atomic_write_bytes(path, payload)


def _default_http_get(url: str, timeout: float) -> bytes:
    request = Request(url, headers={"User-Agent": "moenotes-story-pool/1", "Accept": "*/*"})
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - caller supplies configured legacy site root
        return response.read()


def safe_relative_path(rel_path: str) -> None:
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or "?" in rel_path or "#" in rel_path:
        raise StoryPoolError(f"unsafe source relative path: {rel_path!r}")
    pure = PurePosixPath(rel_path)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise StoryPoolError(f"unsafe source relative path: {rel_path!r}")


class StoryPoolIngester:
    """Verifies and atomically ingests legacy/builder story outputs into one `<pool_dir>/story-pool` tree."""

    def __init__(
        self,
        pool_dir: str | Path,
        *,
        timeout: float = 60.0,
        max_attempts: int = 4,
        retry_backoff: float = 0.2,
        opener: Callable[[str], bytes] | None = None,
    ) -> None:
        self.pool_dir = Path(pool_dir)
        self.story_pool_dir = self.pool_dir / "story-pool"
        self.assets_dir = self.story_pool_dir / "assets"
        self.models_dir = self.story_pool_dir / "models"
        self.internal_dir = self.story_pool_dir / "internal"
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.retry_backoff = retry_backoff
        self.opener = opener
        self.blobs_written = 0
        self.blobs_skipped = 0
        self._counter_lock = threading.Lock()

    def get_source_bytes(self, source_root: str | Path, rel_path: str) -> bytes:
        return self._get(source_root, rel_path)

    def _get(self, source_root: str | Path, rel_path: str) -> bytes:
        safe_relative_path(rel_path)
        root_str = str(source_root)
        if root_str.startswith(("http://", "https://")):
            base = root_str.rstrip("/") + "/"
            url = base + rel_path
            last_error: Exception | None = None
            for attempt in range(1, self.max_attempts + 1):
                try:
                    if self.opener is not None:
                        return self.opener(url)
                    return _default_http_get(url, self.timeout)
                except HTTPError as error:
                    last_error = error
                    if error.code not in (403, 408, 425, 429) and not (500 <= error.code < 600):
                        raise StoryPoolError(f"HTTP {error.code} fetching {url}") from error
                except (URLError, TimeoutError, OSError) as error:
                    last_error = error
                if attempt < self.max_attempts and self.retry_backoff > 0:
                    time.sleep(self.retry_backoff * (2 ** (attempt - 1)))
            raise StoryPoolError(f"failed to fetch {url}: {last_error}") from last_error

        base_path = Path(source_root).resolve()
        target = (base_path / rel_path).resolve()
        if not target.is_relative_to(base_path):
            raise StoryPoolError(f"path escapes source root: {rel_path}")
        try:
            return target.read_bytes()
        except OSError as error:
            raise StoryPoolError(f"cannot read {target}: {error}") from error

    @staticmethod
    def _decode_and_verify(wire: bytes, asset: str, size: int | None, *, check_wire: bool, stored: int | None) -> None:
        match = _ASSET_SHA_RE.fullmatch(asset)
        if not match:
            raise StoryPoolError(f"invalid pool asset path: {asset}")
        expected_sha = match.group(1)
        if check_wire:
            expected_wire = stored if asset.endswith(".gz") and stored is not None else size
            if not asset.endswith(".gz") or stored is not None:
                if expected_wire is not None and len(wire) != expected_wire:
                    raise StoryPoolError(
                        f"wire byte count mismatch for {asset}: got {len(wire)}, expected {expected_wire}"
                    )
        if asset.endswith(".gz"):
            try:
                raw = gzip.decompress(wire)
            except Exception as error:
                raise StoryPoolError(f"gzip decompress failed for {asset}: {error}") from error
        else:
            raw = wire
        if size is not None and len(raw) != size:
            raise StoryPoolError(f"decoded size mismatch for {asset}: got {len(raw)}, expected {size}")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected_sha:
            raise StoryPoolError(f"SHA-256 mismatch for {asset}: got {digest}")

    def ensure_blob(self, asset: str, size: int | None, stored: int | None, source_root: str | Path) -> str:
        """Ensure one verified content-addressed blob is in the pool; returns 'skipped' or 'written'."""
        if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
            raise StoryPoolError(f"invalid pool asset path: {asset!r}")
        parts = PurePosixPath(asset).parts
        if len(parts) != 2 or parts[0] != "assets" or parts[1] in ("", ".", ".."):
            raise StoryPoolError(f"asset path escapes pool assets dir: {asset}")
        target = self.story_pool_dir / "assets" / parts[1]
        if target.is_file() and not target.is_symlink():
            try:
                existing = target.read_bytes()
                self._decode_and_verify(existing, asset, size, check_wire=True, stored=stored)
                with self._counter_lock:
                    self.blobs_skipped += 1
                return "skipped"
            except (OSError, StoryPoolError):
                # Corrupt local blob: fall through to fetch a verified replacement and atomically replace it.
                pass

        wire = self._get(source_root, asset)
        self._decode_and_verify(wire, asset, size, check_wire=True, stored=stored)
        atomic_write_bytes(target, wire)
        with self._counter_lock:
            self.blobs_written += 1
        return "written"

    def ingest_model_manifest(self, source_root: str | Path, model_path: str) -> tuple[dict[str, Any], set[tuple[str, int | None, int | None]]]:
        if not isinstance(model_path, str) or not MODEL_PATH_RE.fullmatch(model_path):
            raise StoryPoolError(f"invalid model manifest path: {model_path!r}")
        raw = self._get(source_root, model_path)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise StoryPoolError(f"invalid model manifest JSON {model_path}: {error}") from error
        if not isinstance(doc, dict) or not isinstance(doc.get("files"), dict):
            raise StoryPoolError(f"model manifest {model_path} must be an object with files")
        expected_id = model_path[len("models/"):-len(".json")]
        if "id" in doc and doc["id"] is not None and doc["id"] != expected_id:
            raise StoryPoolError(f"model manifest {model_path} id does not match filename id {expected_id}")

        clean_files = sanitize_files(doc["files"])
        blobs: set[tuple[str, int | None, int | None]] = set()
        for entry in clean_files.values():
            blobs.update(iter_descriptor_blobs(entry))
        clean_doc = {k: v for k, v in doc.items() if k != "files"}
        clean_doc["files"] = clean_files
        atomic_write_json(self.story_pool_dir / "models" / f"{expected_id}.json", clean_doc)
        return clean_doc, blobs

    def ingest_story(
        self,
        source_root: str | Path,
        region: str,
        adv_id: int,
        *,
        index_entry: dict[str, Any] | None = None,
        manifest: dict[str, Any] | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Ingest + verify one story's full runtime closure; write thin manifest only after all blobs verify."""
        validate_region(region)
        if type(adv_id) is not int or adv_id <= 0:
            raise StoryPoolError(f"invalid advId: {adv_id!r}")
        entry = index_entry if isinstance(index_entry, dict) else {}

        if manifest is None:
            raw = self._get(source_root, f"stories/{adv_id}.json")
            try:
                manifest = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as error:
                raise StoryPoolError(f"invalid story manifest JSON for {adv_id}: {error}") from error
        if not isinstance(manifest, dict):
            raise StoryPoolError(f"story manifest {adv_id} must be a JSON object")
        if manifest.get("format") != STORY_MANIFEST_FORMAT or manifest.get("advId") != adv_id:
            raise StoryPoolError(f"story manifest {adv_id} format/advId mismatch")

        story_facts = manifest.get("story") if isinstance(manifest.get("story"), dict) else {}
        raw_mode = manifest.get("playbackMode", story_facts.get("playbackMode", entry.get("playbackMode", 0)))
        playback_mode = 1 if raw_mode == 1 else 0

        common_files = sanitize_files(manifest.get("files", {}))
        raw_languages = manifest.get("languages", {})
        if raw_languages is None:
            raw_languages = {}
        if not isinstance(raw_languages, dict):
            raise StoryPoolError(f"story manifest {adv_id} languages must be an object")
        languages: dict[str, Any] = {}
        for lang, group in raw_languages.items():
            if not isinstance(lang, str) or not LANG_KEY_RE.fullmatch(lang) or not isinstance(group, dict):
                raise StoryPoolError(f"invalid language group {lang!r} in story {adv_id}")
            languages[lang] = {"files": sanitize_files(group.get("files", {}))}

        # Fail fast on Overlay closure before downloading any large media blobs.
        verify_overlay_closure(playback_mode, common_files, languages, manifest.get("host"))

        raw_models = manifest.get("models", {})
        if raw_models is None:
            raw_models = {}
        if not isinstance(raw_models, dict):
            raise StoryPoolError(f"story manifest {adv_id} models must be an object")
        models_map: dict[str, str] = {}
        model_blobs: set[tuple[str, int | None, int | None]] = set()
        for model_id, model_path in sorted(raw_models.items()):
            if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
                raise StoryPoolError(f"invalid model id in story {adv_id}: {model_id!r}")
            if not isinstance(model_path, str) or not MODEL_PATH_RE.fullmatch(model_path):
                raise StoryPoolError(f"invalid model path in story {adv_id}: {model_path!r}")
            _, blobs = self.ingest_model_manifest(source_root, model_path)
            model_blobs.update(blobs)
            models_map[model_id] = model_path

        unique_blobs: dict[str, tuple[int | None, int | None]] = {}

        def add_files_blobs(files_map: dict[str, Any]) -> None:
            for descriptor in files_map.values():
                for asset, size, stored in iter_descriptor_blobs(descriptor):
                    unique_blobs.setdefault(asset, (size, stored))

        add_files_blobs(common_files)
        for group in languages.values():
            add_files_blobs(group["files"])
        for asset, size, stored in model_blobs:
            unique_blobs.setdefault(asset, (size, stored))

        for asset in sorted(unique_blobs):
            size, stored = unique_blobs[asset]
            self.ensure_blob(asset, size, stored, source_root)

        asset_name = next(
            (value for value in (manifest.get("asset"), story_facts.get("asset"), entry.get("asset"))
             if isinstance(value, str) and value),
            "",
        )
        thin: dict[str, Any] = {
            "format": STORY_MANIFEST_FORMAT,
            "root": "../",
            "advId": adv_id,
            "asset": asset_name,
            "playbackMode": playback_mode,
            "models": models_map,
            "files": common_files,
            "languages": languages,
            "story": {
                "advId": adv_id,
                "asset": asset_name,
                "playbackMode": playback_mode,
            },
            "language": manifest.get("language") if isinstance(manifest.get("language"), str) and manifest.get("language") in languages
            else (next(iter(languages)) if languages else "ja"),
            "audio": manifest.get("audio") if isinstance(manifest.get("audio"), bool) else True,
        }
        titles = story_facts.get("titles")
        if isinstance(titles, dict):
            clean_titles = {k: v for k, v in titles.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}
            if clean_titles:
                thin["story"]["titles"] = clean_titles
        requires = manifest.get("requires")
        if isinstance(requires, dict):
            clean_requires: dict[str, Any] = {}
            if isinstance(requires.get("commands"), list) and all(isinstance(c, str) for c in requires["commands"]):
                clean_requires["commands"] = list(requires["commands"])
            if isinstance(requires.get("cubismCore"), bool):
                clean_requires["cubismCore"] = requires["cubismCore"]
            if isinstance(requires.get("motionSync"), bool):
                clean_requires["motionSync"] = requires["motionSync"]
            if clean_requires:
                thin["requires"] = clean_requires
        if playback_mode == 1:
            host = manifest["host"]
            thin["host"] = {"kind": host["kind"], "doc": "host/host.json", "ui": "ui/simple/ui.json"}

        # Final strict asset-path guard on the thin manifest's descriptors and their parts.
        for files_map in [thin["files"], *(g["files"] for g in thin["languages"].values())]:
            for descriptor in files_map.values():
                for asset, _, _ in iter_descriptor_blobs(descriptor):
                    if not ASSET_PATH_RE.fullmatch(asset):
                        raise StoryPoolError(f"thin manifest contains non-pool asset reference: {asset}")

        if commit:
            manifest_path = self.internal_dir / "manifests" / region / f"{adv_id}.json"
            atomic_write_json(manifest_path, thin)

        ready_entry: dict[str, Any] = {
            "advId": adv_id,
            "asset": asset_name,
            "playbackMode": playback_mode,
            "languages": list(languages.keys()) or [lang for lang in entry.get("languages", []) if isinstance(lang, str)],
        }
        titles_map = thin["story"].get("titles") if isinstance(thin["story"].get("titles"), dict) else {}
        title = entry.get("title") if isinstance(entry.get("title"), str) and entry.get("title").strip() else None
        if title is None and titles_map:
            title = titles_map.get("zh-Hant") or titles_map.get("ja") or next(iter(titles_map.values()))
        if isinstance(title, str) and title.strip():
            ready_entry["title"] = title
        if isinstance(entry.get("subtitle"), str) and entry["subtitle"].strip():
            ready_entry["subtitle"] = entry["subtitle"]

        def _sum_sizes(files_map: dict[str, Any]) -> int:
            total = 0
            for descriptor in files_map.values():
                if "asset" in descriptor:
                    total += descriptor.get("size", 0) or 0
                else:
                    total += descriptor.get("size", 0) or 0
            return total

        ready_entry["size"] = {
            "common": _sum_sizes(common_files),
            "languages": {lang: _sum_sizes(group["files"]) for lang, group in languages.items()},
        }
        return {"thinManifest": thin, "readyEntry": ready_entry}

    def read_pool_ready(self, region: str) -> dict[str, Any] | None:
        validate_region(region)
        path = self.internal_dir / f"pool-ready-{region}.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict) or doc.get("format") != POOL_READY_FORMAT or not isinstance(doc.get("stories"), list):
            return None
        return doc

    def update_pool_ready(
        self, region: str, updates: dict[int, dict[str, Any] | None], *, replace: bool = False
    ) -> dict[str, Any]:
        """Atomically merge per-story ready updates into pool-ready-<region>.json (never removes unspecified rows)."""
        validate_region(region)
        with _READY_WRITE_LOCK:
            existing = None if replace else self.read_pool_ready(region)
            by_id: dict[int, dict[str, Any]] = {}
            if existing:
                for row in existing.get("stories", []):
                    if isinstance(row, dict) and type(row.get("advId")) is int and row["advId"] > 0:
                        by_id[row["advId"]] = row
            for adv_id, row in updates.items():
                if row is None:
                    by_id.pop(adv_id, None)
                else:
                    by_id[adv_id] = row
            rows = [by_id[key] for key in sorted(by_id)]
            from datetime import datetime, timezone
            doc = {
                "format": POOL_READY_FORMAT,
                "region": region,
                "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "count": len(rows),
                "stories": rows,
            }
            atomic_write_json(self.internal_dir / f"pool-ready-{region}.json", doc)
            return doc


def _ssh_transport_parts(
    identity: str | Path | None,
    known_hosts: str | Path | None,
    port: int = DEFAULT_POOL_PORT,
    extra_ssh_options: Iterable[str] = (),
) -> list[str]:
    parts = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
    ]
    if identity is not None:
        parts += ["-i", str(identity)]
    if known_hosts is not None:
        parts += ["-o", f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null"]
    if port != DEFAULT_POOL_PORT:
        parts += ["-p", str(port)]
    for option in extra_ssh_options:
        parts += ["-o", str(option)]
    return parts


def build_pool_push_rsync_cmd(
    pool_dir: str | Path,
    subdir: str = "story-pool/assets/",
    host: str | None = None,
    *,
    user: str = DEFAULT_POOL_USER,
    identity: str | Path | None = None,
    known_hosts: str | Path | None = None,
    port: int = DEFAULT_POOL_PORT,
    extra_ssh_options: Iterable[str] = (),
) -> list[str]:
    """Build one rsync push command through the M6 `pool-push` forced-command SSH gate.

    `story-pool/assets/` uses `--ignore-existing` (content-addressed immutable blobs); `models/` and `internal/`
    sync normally. Never passes `--delete` (the gate also enforces `-no-del`).
    """
    # Allow either (pool_dir, subdir, host=...) or (pool_dir, host, ...) calling conventions.
    valid_subdirs = ("story-pool/assets/", "story-pool/models/", "story-pool/internal/")
    if subdir.strip("/") + "/" not in valid_subdirs and not subdir.startswith("story-pool"):
        if host is None and "/" not in subdir and "\\" not in subdir and subdir not in ("", ".", ".."):
            host = subdir
            subdir = "story-pool/assets/"
    if host is None:
        host = os.environ.get("MOENOTES_ASSET_DEPLOY_HOST", "moenotes-assets-pool")
    normalized = subdir.strip("/") + "/"
    if normalized not in valid_subdirs:
        raise StoryPoolError(f"unsupported pool push subdir: {subdir!r}")
    if not isinstance(host, str) or not host or any(ch in host for ch in " \t\r\n"):
        raise StoryPoolError(f"invalid pool push host: {host!r}")
    if not isinstance(user, str) or not user or any(ch in user for ch in " \t\r\n@"):
        raise StoryPoolError(f"invalid pool push user: {user!r}")

    ssh_parts = _ssh_transport_parts(identity, known_hosts, port, extra_ssh_options)
    local_dir = Path(pool_dir) / Path(normalized)
    flags = ["-rltp", "-z", "--partial", "--info=stats2"]
    if normalized == "story-pool/assets/":
        flags.append("--ignore-existing")
    local_source = str(local_dir.resolve()).replace("\\", "/").rstrip("/") + "/"
    return [
        "rsync",
        *flags,
        "--rsync-path=" + POOL_RRSYNC_GATE,
        "-e",
        " ".join(shlex.quote(part) for part in ssh_parts),
        local_source,
        f"{user}@{host}:./{normalized}",
    ]


def build_pool_push_rsync_commands(
    pool_dir: str | Path,
    *,
    host: str,
    user: str = DEFAULT_POOL_USER,
    identity: str | Path | None = None,
    known_hosts: str | Path | None = None,
    port: int = DEFAULT_POOL_PORT,
    extra_ssh_options: Iterable[str] = (),
) -> list[list[str]]:
    return [
        build_pool_push_rsync_cmd(
            pool_dir, subdir, host=host, user=user, identity=identity, known_hosts=known_hosts,
            port=port, extra_ssh_options=extra_ssh_options,
        )
        for subdir in ("story-pool/assets/", "story-pool/models/", "story-pool/internal/")
    ]
