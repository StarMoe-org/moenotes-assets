import hashlib
import ntpath
import os
import re
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


class Conflict(RuntimeError):
    pass


def _validate_key(key: str) -> None:
    if not isinstance(key, str) or not key or "\\" in key:
        raise ValueError("Invalid object key")
    for part in key.split("/"):
        # Keep keys safe on the Windows runner and as relative local paths, while
        # accepting real Catalog filenames with Unicode combining marks, '&' and
        # parentheses. Reject path syntax, control bytes, and Windows-invalid
        # trailing characters instead of maintaining an overly narrow ASCII-ish
        # allowlist.
        if (not part or part in {".", ".."} or part[0] in " ." or part[-1] in " ."
                or part.casefold() == ".storage.lock" or "%" in part
                or re.search(r'[<>:"|?*\x00-\x1f\x7f]', part) or ntpath.isreserved(part)):
            raise ValueError("Invalid object key")


def _reject_links(path: Path) -> None:
    for entry in (*reversed(path.parents), path):
        if entry.is_symlink() or entry.is_junction():
            raise ValueError("Links are not allowed in the local store")


def _read(path: Path) -> tuple[bytes, str] | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return data, hashlib.sha256(data).hexdigest()


class LocalStore:
    def __init__(self, root: Path):
        self._root = root.absolute()
        _reject_links(self._root)
        self._root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked_path(self, key: str):
        _validate_key(key)
        lock = self._root / ".storage.lock"
        _reject_links(lock)
        # The lock must survive replacement of the object. Closing it releases the lock.
        with lock.open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            path = self._root / key
            _reject_links(path)
            yield path

    def read(self, key: str) -> tuple[bytes, str] | None:
        with self._locked_path(key) as path:
            return _read(path)

    def write(self, key: str, data: bytes, expected: str | None = None) -> None:
        with self._locked_path(key) as path:
            current = _read(path)
            if (current[1] if current else None) != expected:
                raise Conflict(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, prefix=".tmp-", delete_on_close=False) as tmp:
                tmp.write(data)
                tmp.close()
                os.chmod(tmp.name, 0o644)
                os.replace(tmp.name, path)


_MISSING = {"NoSuchKey", "NotFound", "404"}
_CONFLICT = {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"}


class S3Store:
    def __init__(self, client, bucket: str, prefix: str):
        if not isinstance(prefix, str) or not prefix.startswith("pilot/") or prefix == "pilot/":
            raise ValueError("S3 prefix must be a subdirectory of pilot/")
        prefix = prefix.removesuffix("/")
        _validate_key(prefix)
        self._client = client
        self._bucket = bucket
        self._prefix = prefix + "/"

    def read(self, key: str) -> tuple[bytes, str] | None:
        _validate_key(key)
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=self._prefix + key)
        except self._client.exceptions.ClientError as exc:
            if exc.response["Error"]["Code"] in _MISSING:
                return None
            raise
        with closing(result["Body"]) as body:
            return body.read(), result["ETag"]

    def write(self, key: str, data: bytes, expected: str | None = None) -> None:
        _validate_key(key)
        if expected is not None and not re.fullmatch(r'"[^"\x00-\x20\x7f]*"|[^"\s*,\x00-\x1f\x7f]+', expected):
            raise ValueError("Expected a single ETag")
        condition = {"IfNoneMatch": "*"} if expected is None else {"IfMatch": expected}
        cache = "public, max-age=31536000, immutable" if key.startswith("store/") else "no-cache"
        try:
            self._client.put_object(
                Bucket=self._bucket, Key=self._prefix + key, Body=data, CacheControl=cache, **condition
            )
        except self._client.exceptions.ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code in _CONFLICT or (expected is not None and code in _MISSING):
                raise Conflict(key) from exc
            raise
