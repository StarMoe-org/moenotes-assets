import hashlib
import json
import re
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nnnotes import deckdata, musicdata

from .publication import IntegrityError, checked_hash, digest


REGIONS = {"tw": "hk-tw-mo", "en": "en", "kr": "kr", "jp": "jp"}
DOCUMENT_LIMIT = 8 << 20
TABLE_LIMIT = 128 << 20
BATCH_LIMIT = 256 << 20


class MasterError(RuntimeError):
    pass


@dataclass(frozen=True)
class Snapshot:
    tables: dict[str, list[dict]]
    shas: dict[str, str]
    version: str
    source: str
    identity: dict


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _document(data):
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise MasterError("Duplicate master data field")
        return fields

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise MasterError("Invalid master data JSON") from None
    if not isinstance(value, dict):
        raise MasterError("Invalid master data document")
    return value


def _identity(regions, region, tables):
    slug = REGIONS[region]
    try:
        item = regions[slug]
        entry = item["entry"]
        if item["path"] != f"/{region}/master/":
            raise MasterError("Unexpected master data path")
        version = entry["version"]
        resource = entry["resource_version"]
        if not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", version) or
                region == "jp" and len(version) <= 128 and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}/[0-9a-f]{32}", version)):
            raise MasterError("Invalid master version")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", resource) or ".." in resource:
            raise MasterError("Invalid resource version")
        resource_hash = entry["resource_hash"] if region == "jp" else None
        if region == "jp" and not re.fullmatch(r"[0-9a-fA-F]{32}", resource_hash):
            raise MasterError("Invalid JP resource hash")
        names = [deckdata.MANIFEST]
        names.extend(f"{t}.json" for t in tables if t not in deckdata.OPTIONAL_TABLES or f"{t}.json" in item["files"])
        files = {name: checked_hash(item["files"][name]) for name in names}
        if "manifest_sha256" in entry and entry["manifest_sha256"] != files[deckdata.MANIFEST]:
            raise MasterError("Inconsistent master manifest digest")
    except (KeyError, TypeError, IntegrityError):
        raise MasterError("Missing or invalid master data index entry") from None
    return dict(region=region, metadata_region=slug, version=version, resource_version=resource,
                resource_hash=resource_hash, files=files)


class MasterData:
    def __init__(self, root: str | Path, *, deck=False):
        self.tables = musicdata.tables_of(deck, False)
        if not isinstance(root, (str, Path)) or not str(root).strip():
            raise MasterError("Missing master data root")
        self._opener = None
        if isinstance(root, str) and "://" in root:
            try:
                url = urlsplit(root)
                if (url.scheme != "https" or not url.hostname or url.username is not None or url.port == 0
                        or any(c in root for c in "?#\\\r\n\t")):
                    raise MasterError("Expected an HTTPS master data root")
            except ValueError:
                raise MasterError("Invalid master data root") from None
            self._root = root.rstrip("/")
        else:
            self._root = Path(root)
        self._repository_layout = (isinstance(self._root, Path) and not (self._root / "index.json").is_file()
                                   and (self._root / "current_version.json").is_file())
        self._repository_paths = {}
        self._regions = None
        self._used = set()
        self._snapshots = {}

    def _read(self, path, limit):
        try:
            if isinstance(self._root, Path):
                if self._repository_layout:
                    parts = Path(path).parts
                    if len(parts) != 3 or parts[1] != "master" or parts[0] not in REGIONS:
                        raise MasterError("Invalid local repository table path")
                    folder = self._repository_paths.get(parts[0])
                    if folder is None:
                        self._index()
                        folder = self._repository_paths.get(parts[0])
                    if folder is None:
                        raise MasterError("Missing local repository region")
                    stream = (folder / parts[2]).open("rb")
                else:
                    stream = (self._root / path).open("rb")
            else:
                if self._opener is None:
                    self._opener = build_opener(_NoRedirect)
                request = Request(f"{self._root}/{path}", headers={
                    "User-Agent": "MoeNotesAssets/0.2 (isolated music verification)", "Cache-Control": "no-cache"})
                stream = self._opener.open(request, timeout=60)
            with stream:
                data = stream.read(limit + 1)
        except (OSError, HTTPException, ValueError, OverflowError):
            raise MasterError(f"Cannot read master data: {path}") from None
        if len(data) > limit:
            raise MasterError(f"Master data exceeds size limit: {path}")
        return data

    def _repository_index(self):
        try:
            document = _document((self._root / "current_version.json").read_bytes())
        except OSError:
            raise MasterError("Cannot read cloned masterdata current_version.json") from None
        if (type(document.get("schema_version")) is not int or document["schema_version"] != 1
                or not isinstance(document.get("regions"), dict)):
            raise MasterError("Invalid cloned masterdata current_version.json")
        root = self._root.resolve()
        regions, folders = {}, {}
        for region, slug in REGIONS.items():
            entry = document["regions"].get(slug)
            if not isinstance(entry, dict):
                raise MasterError(f"Missing cloned masterdata region: {slug}")
            data_path = entry.get("data_path") or entry.get("snapshot_path") or slug
            if (not isinstance(data_path, str) or not data_path or data_path.startswith("/") or "\\" in data_path
                    or any(part in ("", ".", "..") for part in data_path.split("/"))):
                raise MasterError(f"Invalid cloned masterdata path: {slug}")
            folder = self._root.joinpath(*data_path.split("/"))
            resolved = folder.resolve()
            if not resolved.is_relative_to(root) or folder.is_symlink() or not folder.is_dir():
                raise MasterError(f"Invalid cloned masterdata directory: {slug}")
            names = [deckdata.MANIFEST, *(f"{table}.json" for table in self.tables)]
            files = {}
            for name in names:
                path = folder / name
                if not path.exists():
                    continue
                if path.is_symlink() or not path.is_file():
                    raise MasterError(f"Invalid cloned masterdata file: {name}")
                checksum = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(1 << 20):
                        checksum.update(chunk)
                files[name] = checksum.hexdigest()
            if files.get(deckdata.MANIFEST) != entry.get("manifest_sha256"):
                raise MasterError(f"Cloned masterdata manifest mismatch: {slug}")
            regions[slug] = {"path": f"/{region}/master/", "entry": entry, "files": files}
            folders[region] = resolved
        self._repository_paths = folders
        return regions

    def _index(self):
        if self._repository_layout:
            return self._repository_index()
        doc = _document(self._read("index.json", DOCUMENT_LIMIT))
        schema = doc.get("schema_version")
        if type(schema) is not int or schema != 1 or not isinstance(doc.get("regions"), dict):
            raise MasterError("Invalid master data index")
        return doc["regions"]

    def describe(self, origin: dict) -> dict:
        region = origin.get("region") if isinstance(origin, dict) else None
        if not isinstance(region, str) or region not in REGIONS or REGIONS[region] != origin.get("metadata_region"):
            raise MasterError("Unexpected master data region")
        if self._regions is None:
            self._regions = self._index()
        identity = _identity(self._regions, region, self.tables)
        if (identity["version"] != origin.get("master_version") or identity["resource_version"] != origin.get("resource_version")
                or identity["resource_hash"] != origin.get("resource_hash")):
            raise MasterError("Master data and catalog versions differ")
        self._used.add(region)
        return identity

    def load(self, origin: dict) -> Snapshot:
        identity = self.describe(origin)
        region = identity["region"]
        if region in self._snapshots:
            return self._snapshots[region]

        def verified(name, limit):
            if name not in identity["files"]:
                raise MasterError(f"Unindexed master data: {name}")
            expected = identity["files"][name]
            data = self._read(f"{region}/master/{name}", limit)
            if digest(data) != expected:
                raise MasterError(f"Master data digest mismatch: {name}")
            return data

        def read(names):
            remaining = BATCH_LIMIT
            data = {}
            for name in names:
                data[name] = verified(name, min(TABLE_LIMIT, remaining))
                remaining -= len(data[name])
            return data

        manifest = _document(verified(deckdata.MANIFEST, DOCUMENT_LIMIT))
        if manifest.get("version") != identity["version"]:
            raise MasterError("Master manifest version differs from index")
        try:
            files = manifest["files"]
            hashes = {item["name"]: item["hash"].lower() for item in files}
            if not isinstance(files, list) or len(hashes) != len(files):
                raise MasterError("Invalid master manifest inventory")
            # The index hashes decoded JSON. nnnotes uses the upstream .bin hashes for provenance.
            source = deckdata.MasterSource(deckdata.API, region, identity["version"], hashes, read, decoded=True)
            tables, shas = deckdata.read_master(source, None, self.tables)
            if set(shas) != {name.removesuffix(".json") for name in identity["files"] if name != deckdata.MANIFEST}:
                raise MasterError("Master manifest and indexed tables differ")
        except (AttributeError, KeyError, TypeError, deckdata.DeckDataError):
            raise MasterError("Invalid master manifest or decoded table") from None
        snapshot = Snapshot(tables, shas, source.version, source.source, identity)
        self._snapshots[region] = snapshot
        return snapshot

    def verify(self) -> None:
        if self._used:
            current = self._index()
            for region in self._used:
                if _identity(current, region, self.tables) != _identity(self._regions, region, self.tables):
                    raise MasterError("Master data changed during conversion")
