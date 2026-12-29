"""Content-addressed Story atomic pool primitives shared by the seed migrator and incremental producer (M7).

Layout under ``<pool_dir>/story-pool/`` (aligned with deploy/moenotes-assets.nginx.conf and ssh_gate.py):
  assets/<sha>.<ext>[.gz]                  public immutable content-addressed blobs
  models/<id>.json                         public model manifests
  internal/manifests/<region>/<advId>.json  private working copy of thin story manifests
  internal/pool-ready-<region>.json        private working copy of ready index
  meta/pool-ready-<region>.json            public browser-ready index (moenotes.story-index-lite/1)
  meta/manifests/<region>/<advId>.json     public thin Stage 1 manifests
  meta/media-maps/<region>/<advId>.json    public Stage 2 media maps
  meta/adv-field-map.json                  public C# AdvStory field/command map

No S3 / object storage SDK: synchronization uses rsync over SSH (``pool-push`` / ``pool-pull``) only.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping, TextIO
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
# Push order matters: immutable content-addressed blobs/packs must land before mutable metadata.
POOL_PUSH_IMMUTABLE_SUBDIRS = ("story-pool/assets/", "story-pool/packs/")
POOL_PUSH_MUTABLE_SUBDIRS = ("story-pool/models/", "story-pool/meta/", "story-pool/internal/")
POOL_PUSH_SUBDIRS = POOL_PUSH_IMMUTABLE_SUBDIRS + POOL_PUSH_MUTABLE_SUBDIRS
# Snapshot of mutable files known to match the remote pool, written after pull-meta/push.
# Lives in pool_dir (outside story-pool/) so it is never uploaded by the pool-push rsync gate.
POOL_PULLED_DIGESTS_NAME = ".pool-pulled-digests.json"
# Tracks immutable assets/packs already uploaded so a no-op re-push skips them without reading files.
POOL_PUSHED_IMMUTABLE_NAME = ".pool-pushed-immutable.json"
_POOL_PUSH_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_POOL_PUSH_TOP_DIRS = frozenset(subdir.split("/")[1] for subdir in POOL_PUSH_SUBDIRS)
_POOL_MUTABLE_TOP_DIRS = frozenset(subdir.split("/")[1] for subdir in POOL_PUSH_MUTABLE_SUBDIRS)
_POOL_IMMUTABLE_TOP_DIRS = frozenset(subdir.split("/")[1] for subdir in POOL_PUSH_IMMUTABLE_SUBDIRS)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_POOL_PORT = 22
POOL_RRSYNC_GATE = "pool-push"
POOL_RRSYNC_PULL_GATE = "pool-pull"
_POOL_READY_NAME_RE = re.compile(r"^pool-ready-([a-z0-9][a-z0-9_-]{0,31})\.json$")
_STORY_META_NAME_RE = re.compile(r"^([1-9]\d*)\.json$")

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


def reconcile_descriptor_stored(
    descriptor: Any, wire_sizes: Mapping[str, int], *, fill_missing: bool = False
) -> int:
    """Reconcile `.gz` `stored` hints in place to canonical wire byte lengths.

    By default only descriptors that already carry a non-None `stored` (or explicit null slot)
    are updated so callers do not gain new fields unexpectedly; `fill_missing=True` (used by
    `repair-stored`) also fills absent `stored` fields / 2- and 3-tuple part slots where the
    player would otherwise compare compressed wire length against uncompressed `size`.
    `wire_sizes` must come from verified canonical wire bytes. Returns 1 when changed.
    """
    if not isinstance(descriptor, dict):
        return 0
    changed = False
    asset = descriptor.get("asset")
    if isinstance(asset, str) and asset.endswith(".gz") and asset in wire_sizes:
        actual = int(wire_sizes[asset])
        current = descriptor.get("stored")
        if current != actual and (fill_missing or current is not None or "stored" in descriptor):
            descriptor["stored"] = actual
            changed = True
    parts = descriptor.get("parts")
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, list) or len(part) < 2:
                continue
            p_asset = part[1]
            if not isinstance(p_asset, str) or not p_asset.endswith(".gz") or p_asset not in wire_sizes:
                continue
            actual = int(wire_sizes[p_asset])
            if len(part) < 4:
                if fill_missing:
                    part.extend([None] * (4 - len(part)))
                    part[3] = actual
                    changed = True
            elif part[3] != actual and (fill_missing or part[3] is not None):
                part[3] = actual
                changed = True
    return 1 if changed else 0


def reconcile_files_stored(
    files: Any, wire_sizes: Mapping[str, int], *, fill_missing: bool = False
) -> int:
    """Reconcile every descriptor in a logical-path -> descriptor map; returns changed count."""
    if not isinstance(files, dict):
        return 0
    return sum(
        reconcile_descriptor_stored(desc, wire_sizes, fill_missing=fill_missing)
        for desc in files.values()
    )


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
        # mkstemp creates 0600 files; rsync -rltp preserves mode, so Nginx (www-data) needs 0644 on public pool files.
        # Private internal/ stays protected by its 2770 directory and Nginx 404 location rule.
        if os.name == "posix":
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_bytes(path, _json_bytes(value))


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
        publish_public_meta: bool = True,
        canonical_remote_base: str | None = None,
    ) -> None:
        self.pool_dir = Path(pool_dir)
        self.story_pool_dir = self.pool_dir / "story-pool"
        self.assets_dir = self.story_pool_dir / "assets"
        self.models_dir = self.story_pool_dir / "models"
        self.internal_dir = self.story_pool_dir / "internal"
        self.meta_dir = self.story_pool_dir / "meta"
        self.publish_public_meta = publish_public_meta
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.retry_backoff = retry_backoff
        self.opener = opener
        # Optional canonical pool base (e.g. production CDN) used when a local loose blob is absent
        # on an incremental runner: remote rsync --ignore-existing keeps the older gzip stream, so
        # adopting the verified remote wire keeps local pool, manifests, and server loose bytes aligned.
        self.canonical_remote_base = canonical_remote_base.rstrip("/") + "/" if canonical_remote_base else None
        self.blobs_written = 0
        self.blobs_skipped = 0
        self.canonical_wire_sizes: dict[str, int] = {}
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
                # CAS identity is the UNCOMPRESSED sha256 + size. Another OS/zlib may produce a
                # different valid gzip stream length than `stored`; the on-disk wire is canonical
                # because pool assets are pushed with rsync --ignore-existing.
                self._decode_and_verify(existing, asset, size, check_wire=False, stored=None)
                with self._counter_lock:
                    self.canonical_wire_sizes[asset] = len(existing)
                    self.blobs_skipped += 1
                return "skipped"
            except (OSError, StoryPoolError):
                # Corrupt local blob: fall through to fetch a verified replacement and atomically replace it.
                pass

        if self.canonical_remote_base is not None and asset.endswith(".gz"):
            remote_wire: bytes | None = None
            try:
                remote_wire = self._get(self.canonical_remote_base, asset)
            except StoryPoolError:
                # Brand-new asset (404) or unreachable remote: fall back to builder source below.
                remote_wire = None
            if remote_wire is not None:
                try:
                    self._decode_and_verify(remote_wire, asset, size, check_wire=False, stored=None)
                except StoryPoolError:
                    remote_wire = None
                if remote_wire is not None:
                    atomic_write_bytes(target, remote_wire)
                    with self._counter_lock:
                        self.canonical_wire_sizes[asset] = len(remote_wire)
                        self.blobs_written += 1
                    return "written"

        wire = self._get(source_root, asset)
        self._decode_and_verify(wire, asset, size, check_wire=True, stored=stored)
        atomic_write_bytes(target, wire)
        with self._counter_lock:
            self.canonical_wire_sizes[asset] = len(wire)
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
        model_docs: dict[str, dict[str, Any]] = {}
        model_blobs: set[tuple[str, int | None, int | None]] = set()
        for model_id, model_path in sorted(raw_models.items()):
            if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
                raise StoryPoolError(f"invalid model id in story {adv_id}: {model_id!r}")
            if not isinstance(model_path, str) or not MODEL_PATH_RE.fullmatch(model_path):
                raise StoryPoolError(f"invalid model path in story {adv_id}: {model_path!r}")
            model_doc, blobs = self.ingest_model_manifest(source_root, model_path)
            model_docs[model_path] = model_doc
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

        with self._counter_lock:
            canonical_sizes = {
                asset: self.canonical_wire_sizes[asset]
                for asset in unique_blobs if asset in self.canonical_wire_sizes
            }
        reconcile_files_stored(common_files, canonical_sizes)
        for group in languages.values():
            reconcile_files_stored(group["files"], canonical_sizes)
        for model_path, model_doc in sorted(model_docs.items()):
            reconcile_files_stored(model_doc.get("files"), canonical_sizes)
            # Rewrite model manifest with canonical on-disk wire `stored` so models/*.json never
            # claims the incoming builder's gzip length while rsync keeps a different existing wire.
            atomic_write_json(self.story_pool_dir / model_path, model_doc)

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
            if self.publish_public_meta:
                atomic_write_json(self.meta_dir / "manifests" / region / f"{adv_id}.json", thin)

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
            if self.publish_public_meta:
                atomic_write_json(self.meta_dir / f"pool-ready-{region}.json", doc)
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
        "-o", "ConnectTimeout=30",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=6",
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

    `story-pool/assets/` and `story-pool/packs/` use `--ignore-existing` (immutable content-addressed
    blobs/packs); `models/`, `meta/` and `internal/` sync normally. Never passes `--delete` (gate enforces `-no-del`).
    """
    # Allow either (pool_dir, subdir, host=...) or (pool_dir, host, ...) calling conventions.
    valid_subdirs = (
        "story-pool/assets/", "story-pool/packs/", "story-pool/models/", "story-pool/meta/", "story-pool/internal/",
    )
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
    flags = ["-rltp", "-z", "--timeout=180", "--partial", "--info=stats2"]
    if normalized in ("story-pool/assets/", "story-pool/packs/"):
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
    # Immutable blobs and packs first (with --ignore-existing), then mutable model/meta/internal JSON.
    return [
        build_pool_push_rsync_cmd(
            pool_dir, subdir, host=host, user=user, identity=identity, known_hosts=known_hosts,
            port=port, extra_ssh_options=extra_ssh_options,
        )
        for subdir in POOL_PUSH_SUBDIRS
    ]


def validate_pool_push_rel_path(rel_path: str) -> str:
    """Validate one `--files-from` entry relative to `pool_dir` (must stay under allowed pool subdirs)."""
    if not isinstance(rel_path, str) or not rel_path:
        raise StoryPoolError(f"invalid pool push path: {rel_path!r}")
    if "\\" in rel_path or "\x00" in rel_path:
        raise StoryPoolError(f"unsafe pool push path: {rel_path!r}")
    if rel_path.startswith("/"):
        raise StoryPoolError(f"absolute pool push path is forbidden: {rel_path!r}")
    if not _POOL_PUSH_REL_PATH_RE.fullmatch(rel_path):
        raise StoryPoolError(f"invalid characters in pool push path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise StoryPoolError(f"unsafe pool push path: {rel_path!r}")
    if len(parts) < 3 or parts[0] != "story-pool" or parts[1] not in _POOL_PUSH_TOP_DIRS:
        raise StoryPoolError(f"pool push path escapes allowed story-pool subdirs: {rel_path!r}")
    return rel_path


def write_pool_push_files_from(files_from_path: str | Path, rel_paths: Iterable[str]) -> int:
    """Validate and atomically write an rsync `--files-from` list relative to `pool_dir`."""
    cleaned = sorted({validate_pool_push_rel_path(path) for path in rel_paths})
    payload = ("\n".join(cleaned) + "\n").encode("utf-8") if cleaned else b""
    atomic_write_bytes(Path(files_from_path), payload)
    return len(cleaned)


def _validate_files_from_list(files_from_path: str | Path) -> list[str]:
    list_path = Path(files_from_path)
    try:
        raw = list_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Pure command builders may be used with not-yet-materialized list paths; callers that write
        # lists go through write_pool_push_files_from(), which always validates every entry first.
        return []
    except (OSError, UnicodeDecodeError) as error:
        raise StoryPoolError(f"cannot read pool push files-from list {list_path}: {error}") from error
    lines = raw.splitlines()
    for line in lines:
        validate_pool_push_rel_path(line)
    return lines


def build_pool_push_files_from_cmd(
    pool_dir: str | Path,
    files_from_path: str | Path,
    host: str | None = None,
    *,
    user: str = DEFAULT_POOL_USER,
    identity: str | Path | None = None,
    known_hosts: str | Path | None = None,
    port: int = DEFAULT_POOL_PORT,
    extra_ssh_options: Iterable[str] = (),
    ignore_existing: bool = False,
) -> list[str]:
    """Build one precise `--files-from` push command through the `pool-push` forced-command gate.

    Paths are relative to `pool_dir` and map to remote `./` (the `pool-push` rrsync root), so rsync never
    scans the remote `story-pool/assets/` directory. Never passes `--delete`.
    """
    if host is None:
        host = os.environ.get("MOENOTES_ASSET_DEPLOY_HOST", "moenotes-assets-pool")
    if not isinstance(host, str) or not host or any(ch in host for ch in " \t\r\n"):
        raise StoryPoolError(f"invalid pool push host: {host!r}")
    if not isinstance(user, str) or not user or any(ch in user for ch in " \t\r\n@"):
        raise StoryPoolError(f"invalid pool push user: {user!r}")
    _validate_files_from_list(files_from_path)
    ssh_parts = _ssh_transport_parts(identity, known_hosts, port, extra_ssh_options)
    flags = ["-rltp", "-z", "--timeout=180", "--partial"]
    if ignore_existing:
        flags.append("--ignore-existing")
    list_arg = str(Path(files_from_path).resolve()).replace("\\", "/")
    flags += [
        "--info=stats2",
        "--rsync-path=" + POOL_RRSYNC_GATE,
        f"--files-from={list_arg}",
        "-e",
        " ".join(shlex.quote(part) for part in ssh_parts),
    ]
    local_source = str(Path(pool_dir).resolve()).replace("\\", "/").rstrip("/") + "/"
    return ["rsync", *flags, local_source, f"{user}@{host}:./"]


@dataclass(frozen=True)
class PoolPushStage:
    """One ordered `--files-from` push stage produced by `plan_pool_push`."""

    subdir: str
    stage: str
    files: tuple[str, ...]
    ignore_existing: bool
    skip_reason: str | None = None

    @property
    def skipped(self) -> bool:
        return self.skip_reason is not None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pool_rel_files(root: Path, subdir: str) -> list[str]:
    base = root / subdir
    if not base.is_dir():
        return []
    files = [
        path.relative_to(root).as_posix()
        for path in base.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    return sorted(files)


def pulled_digests_path(pool_dir: str | Path) -> Path:
    return Path(pool_dir) / POOL_PULLED_DIGESTS_NAME


def scan_pool_digests(pool_dir: str | Path) -> dict[str, str]:
    """SHA-256 map of local mutable pool files keyed by pool_dir-relative POSIX path."""
    root = Path(pool_dir)
    digests: dict[str, str] = {}
    for subdir in POOL_PUSH_MUTABLE_SUBDIRS:
        for rel in _pool_rel_files(root, subdir):
            validate_pool_push_rel_path(rel)
            digests[rel] = _sha256_file(root / rel)
    return digests


def load_pulled_digests(pool_dir: str | Path) -> dict[str, str] | None:
    """Load `.pool-pulled-digests.json`; returns None when absent/invalid so callers fail safe."""
    path = pulled_digests_path(pool_dir)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    digests: dict[str, str] = {}
    try:
        for key, value in doc.items():
            if not isinstance(key, str) or not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
                return None
            rel = key if key.startswith("story-pool/") else f"story-pool/{key}"
            validate_pool_push_rel_path(rel)
            if rel.split("/")[1] not in _POOL_MUTABLE_TOP_DIRS:
                return None
            digests[rel] = value
    except StoryPoolError:
        return None
    return digests


def write_pulled_digests_snapshot(pool_dir: str | Path) -> dict[str, str]:
    """Atomically record local mutable pool file digests as the pulled/pushed baseline."""
    digests = scan_pool_digests(pool_dir)
    _write_bytes_if_changed(pulled_digests_path(pool_dir), _json_bytes(digests))
    return digests


def pushed_immutable_path(pool_dir: str | Path) -> Path:
    return Path(pool_dir) / POOL_PUSHED_IMMUTABLE_NAME


def load_pushed_immutable(pool_dir: str | Path) -> dict[str, int] | None:
    """Load immutable files already pushed (pool_dir-relative path -> byte size); None if absent/invalid."""
    path = pushed_immutable_path(pool_dir)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    sizes: dict[str, int] = {}
    try:
        for key, value in doc.items():
            if not isinstance(key, str) or type(value) is not int or value < 0:
                return None
            validate_pool_push_rel_path(key)
            if key.split("/")[1] not in _POOL_IMMUTABLE_TOP_DIRS:
                return None
            sizes[key] = value
    except StoryPoolError:
        return None
    return sizes


def write_pushed_immutable_snapshot(pool_dir: str | Path) -> dict[str, int]:
    """Atomically record local immutable assets/packs as uploaded."""
    root = Path(pool_dir)
    sizes: dict[str, int] = {}
    for subdir in POOL_PUSH_IMMUTABLE_SUBDIRS:
        for rel in _pool_rel_files(root, subdir):
            try:
                sizes[rel] = (root / rel).stat().st_size
            except OSError:
                continue
    _write_bytes_if_changed(pushed_immutable_path(root), _json_bytes(dict(sorted(sizes.items()))))
    return sizes


def plan_pool_push(pool_dir: str | Path) -> list[PoolPushStage]:
    """Plan ordered `--files-from` push stages without scanning remote directories.

    Immutable `assets/`/`packs/` list local files not yet recorded in `.pool-pushed-immutable.json`
    (incremental runners only have newly produced files locally because pull-meta excludes both)
    and always use `--ignore-existing`. Mutable `models/`/`meta/`/`internal/` diff content SHA-256
    against `.pool-pulled-digests.json` when present so unchanged stages are skipped entirely;
    without a snapshot all local files are pushed.
    """
    root = Path(pool_dir)
    snapshot = load_pulled_digests(root)
    pushed_immutable = load_pushed_immutable(root) or {}
    stages: list[PoolPushStage] = []
    for subdir in POOL_PUSH_SUBDIRS:
        stage_name = subdir.strip("/").rsplit("/", 1)[-1]
        ignore_existing = subdir in POOL_PUSH_IMMUTABLE_SUBDIRS
        local_files = _pool_rel_files(root, subdir)
        if ignore_existing:
            pending: list[str] = []
            for rel in local_files:
                try:
                    size = (root / rel).stat().st_size
                except OSError:
                    continue
                if pushed_immutable.get(rel) != size:
                    pending.append(rel)
            if not pending:
                stages.append(
                    PoolPushStage(subdir, stage_name, (), True, "unchanged" if local_files else "empty")
                )
            else:
                stages.append(PoolPushStage(subdir, stage_name, tuple(pending), True, None))
            continue
        if snapshot is None:
            if not local_files:
                stages.append(PoolPushStage(subdir, stage_name, (), False, "empty"))
            else:
                stages.append(PoolPushStage(subdir, stage_name, tuple(local_files), False, None))
            continue
        changed = tuple(rel for rel in local_files if snapshot.get(rel) != _sha256_file(root / rel))
        if not changed:
            stages.append(PoolPushStage(subdir, stage_name, (), False, "unchanged"))
        else:
            stages.append(PoolPushStage(subdir, stage_name, changed, False, None))
    return stages


def push_story_pool(
    pool_dir: str | Path,
    *,
    host: str | None = None,
    user: str = DEFAULT_POOL_USER,
    identity: str | Path | None = None,
    known_hosts: str | Path | None = None,
    port: int = DEFAULT_POOL_PORT,
    extra_ssh_options: Iterable[str] = (),
    log_stream: TextIO | None = None,
) -> dict[str, Any]:
    """Incrementally push the pool via `--files-from` lists and refresh the digest snapshot."""
    log = log_stream if log_stream is not None else sys.stderr
    root = Path(pool_dir)
    extra_options = tuple(extra_ssh_options)
    stages_summary: list[dict[str, Any]] = []
    command_count = 0
    files_pushed = 0
    with tempfile.TemporaryDirectory(prefix="pool-push-lists-") as tmp_dir:
        for plan in plan_pool_push(root):
            if plan.skipped:
                if plan.skip_reason == "unchanged":
                    print(f"[story-pool] push stage={plan.stage} unchanged; skipping", file=log)
                else:
                    print(f"[story-pool] push stage={plan.stage} empty; skipping", file=log)
                stages_summary.append(
                    {"stage": plan.stage, "files": 0, "skipped": True, "reason": plan.skip_reason}
                )
                continue
            list_path = Path(tmp_dir) / f"{plan.stage}.files-from"
            write_pool_push_files_from(list_path, plan.files)
            command = build_pool_push_files_from_cmd(
                root, list_path, host=host, user=user, identity=identity,
                known_hosts=known_hosts, port=port, extra_ssh_options=extra_options,
                ignore_existing=plan.ignore_existing,
            )
            print(f"[story-pool] push stage={plan.stage} files={len(plan.files)}", file=log, flush=True)
            subprocess.run(command, check=True)
            command_count += 1
            files_pushed += len(plan.files)
            stages_summary.append(
                {"stage": plan.stage, "files": len(plan.files), "skipped": False, "reason": None}
            )
    if root.is_dir():
        write_pulled_digests_snapshot(root)
        write_pushed_immutable_snapshot(root)
    return {"stages": stages_summary, "commands": command_count, "filesPushed": files_pushed}


def _write_bytes_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    atomic_write_bytes(path, data)
    return True


def write_adv_field_map_if_changed(
    pool_dir: str | Path,
    field_map: Mapping[str, Any],
    *,
    publish_public_meta: bool = True,
) -> bool:
    """Write `internal/adv-field-map.json` (+ public mirror) only when its bytes actually changed."""
    from updater.story_assembly import ADV_FIELD_MAP_FORMAT

    if not isinstance(field_map, Mapping) or field_map.get("format") != ADV_FIELD_MAP_FORMAT:
        raise StoryPoolError("refusing to write adv-field-map with wrong format")
    payload = _json_bytes(field_map)
    pool_root = Path(pool_dir) / "story-pool"
    changed = _write_bytes_if_changed(pool_root / "internal" / "adv-field-map.json", payload)
    if publish_public_meta:
        changed = _write_bytes_if_changed(pool_root / "meta" / "adv-field-map.json", payload) or changed
    return changed


def sync_public_story_meta(
    pool_dir: str | Path,
    *,
    adv_story_cs: str | Path | None = None,
    regions: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Atomically mirror verified internal pool metadata into public ``story-pool/meta/``.

    Mirrors ``pool-ready-<region>.json``, ``manifests/<region>/<advId>.json`` and
    ``media-maps/<region>/<advId>.json`` from ``internal/`` without touching ``internal/`` working state.
    ``adv-field-map.json`` is exported from ``adv_story_cs`` when supplied, else mirrored from ``internal/``.
    Safe to run against a live seed/producer directory while rsync uploads run afterwards.
    """
    root = Path(pool_dir) / "story-pool"
    internal = root / "internal"
    meta = root / "meta"
    region_filter = None
    if regions is not None:
        region_filter = {validate_region(region) for region in regions}

    def region_allowed(region: str) -> bool:
        return region_filter is None or region in region_filter

    pool_ready = 0
    for source in sorted(internal.glob("pool-ready-*.json")):
        match = _POOL_READY_NAME_RE.fullmatch(source.name)
        if not match or not region_allowed(match.group(1)) or not source.is_file() or source.is_symlink():
            continue
        try:
            doc = json.loads(source.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("format") != POOL_READY_FORMAT:
            continue
        _write_bytes_if_changed(meta / source.name, source.read_bytes())
        pool_ready += 1

    def mirror_tree(subdir: str) -> int:
        count = 0
        base = internal / subdir
        if not base.is_dir():
            return 0
        for region_dir in sorted(base.iterdir()):
            if not region_dir.is_dir() or region_dir.is_symlink() or not REGION_RE.fullmatch(region_dir.name):
                continue
            if not region_allowed(region_dir.name):
                continue
            for source in sorted(region_dir.glob("*.json")):
                if not _STORY_META_NAME_RE.fullmatch(source.name) or not source.is_file() or source.is_symlink():
                    continue
                _write_bytes_if_changed(meta / subdir / region_dir.name / source.name, source.read_bytes())
                count += 1
        return count

    manifests = mirror_tree("manifests")
    media_maps = mirror_tree("media-maps")

    field_map_written = False
    if adv_story_cs is not None:
        from updater.story_assembly import build_adv_field_map

        field_map = build_adv_field_map(adv_story_cs)
        _write_bytes_if_changed(meta / "adv-field-map.json", _json_bytes(field_map))
        field_map_written = True
    else:
        internal_field_map = internal / "adv-field-map.json"
        if internal_field_map.is_file() and not internal_field_map.is_symlink():
            field_map_written = _write_bytes_if_changed(
                meta / "adv-field-map.json", internal_field_map.read_bytes()
            ) or (meta / "adv-field-map.json").is_file()

    return {
        "poolReady": pool_ready,
        "manifests": manifests,
        "mediaMaps": media_maps,
        "advFieldMap": field_map_written,
    }


def build_pool_pull_rsync_cmd(
    pool_dir: str | Path,
    *,
    host: str,
    user: str = DEFAULT_POOL_USER,
    identity: str | Path | None = None,
    known_hosts: str | Path | None = None,
    port: int = DEFAULT_POOL_PORT,
    exclude_assets: bool = True,
    extra_ssh_options: Iterable[str] = (),
) -> list[str]:
    """Build a read-only ``pool-pull`` rsync command for lightweight pool metadata (assets excluded by default)."""
    if not isinstance(host, str) or not host or any(ch in host for ch in " \t\r\n"):
        raise StoryPoolError(f"invalid pool pull host: {host!r}")
    if not isinstance(user, str) or not user or any(ch in user for ch in " \t\r\n@"):
        raise StoryPoolError(f"invalid pool pull user: {user!r}")
    ssh_parts = _ssh_transport_parts(identity, known_hosts, port, extra_ssh_options)
    local_root = Path(pool_dir)
    local_root.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rsync",
        "-rltpz", "--timeout=180", "--partial", "--info=stats2",
    ]
    if exclude_assets:
        cmd += ["--exclude=/story-pool/assets/"]
    # Packs are immutable multi-MiB bundles; pull-meta only fetches lightweight metadata.
    cmd += ["--exclude=/story-pool/packs/"]
    cmd += [
        "--rsync-path=" + POOL_RRSYNC_PULL_GATE,
        "-e", " ".join(shlex.quote(part) for part in ssh_parts),
        f"{user}@{host}:./story-pool",
        str(local_root.resolve()).replace("\\", "/").rstrip("/") + "/",
    ]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Story pool public metadata sync and rsync gate helpers.")
    sub = parser.add_subparsers(dest="command", required=True)

    sync_cmd = sub.add_parser("sync-meta", help="Atomically mirror internal pool metadata into story-pool/meta/")
    sync_cmd.add_argument("--pool-dir", required=True, type=Path)
    sync_cmd.add_argument("--adv-story-cs", type=Path, help="Path to CSharp/AdvStory.cs for adv-field-map.json")
    sync_cmd.add_argument("--region", action="append", help="Restrict pool-ready/manifest mirroring to region (repeatable)")

    push_cmd = sub.add_parser("push", help="Push pool subdirectories via the pool-push SSH gate")
    push_cmd.add_argument("--pool-dir", required=True, type=Path)
    push_cmd.add_argument("--host", default=None)
    push_cmd.add_argument("--user", default=DEFAULT_POOL_USER)
    push_cmd.add_argument("--identity", required=True)
    push_cmd.add_argument("--known-hosts", required=True)
    push_cmd.add_argument("--ssh-port", type=int, default=DEFAULT_POOL_PORT)

    pull_cmd = sub.add_parser("pull-meta", help="Pull lightweight pool metadata via pool-pull (excluding assets/)")
    pull_cmd.add_argument("--pool-dir", required=True, type=Path)
    pull_cmd.add_argument("--host", default=None)
    pull_cmd.add_argument("--user", default=DEFAULT_POOL_USER)
    pull_cmd.add_argument("--identity", required=True)
    pull_cmd.add_argument("--known-hosts", required=True)
    pull_cmd.add_argument("--ssh-port", type=int, default=DEFAULT_POOL_PORT)
    pull_cmd.add_argument("--include-assets", action="store_true", help="Do not exclude story-pool/assets/")

    args = parser.parse_args(argv)
    if args.command == "sync-meta":
        summary = sync_public_story_meta(args.pool_dir, adv_story_cs=args.adv_story_cs, regions=args.region)
        print(json.dumps(summary, sort_keys=True))
        return 0

    host = args.host or os.environ.get("MOENOTES_ASSET_DEPLOY_HOST", "")
    if not host:
        raise SystemExit("--host (or MOENOTES_ASSET_DEPLOY_HOST) is required")
    if args.command == "push":
        push_story_pool(
            args.pool_dir, host=host, user=args.user, identity=args.identity,
            known_hosts=args.known_hosts, port=args.ssh_port,
        )
        return 0
    command = build_pool_pull_rsync_cmd(
        args.pool_dir, host=host, user=args.user, identity=args.identity,
        known_hosts=args.known_hosts, port=args.ssh_port, exclude_assets=not args.include_assets,
    )
    subprocess.run(command, check=True)
    # Snapshot mutable metadata right after a successful pull so the later push only uploads changes.
    write_pulled_digests_snapshot(args.pool_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
