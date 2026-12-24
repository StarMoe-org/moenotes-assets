"""Synthetic tests for deploy.prepare_deck_wasm (no network)."""
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import prepare_deck_wasm as deck


VERSION = "9.9.9"
COMMIT = "a" * 40


def package_bytes(module, version=VERSION, commit=COMMIT, *, js=b"// js", wasm=b"\x00asm\x01\x00\x00\x00fake"):
    stem = f"web/ournotes_{module}_wasm"
    build = json.dumps({"kind": "wasm", "module": module, "commit": commit, "version": version,
                        "files": {f"{stem}.js": hashlib.sha256(js).hexdigest(),
                                  f"{stem}_bg.wasm": hashlib.sha256(wasm).hexdigest()}}).encode()
    top = f"ournotes-{module}-wasm-v{version}"
    return top, {"build-info.json": build, f"{stem}.js": js, f"{stem}_bg.wasm": wasm}


def make_tar(module, version=VERSION, commit=COMMIT, *, extra_files=None, symlink=None, name_override=None):
    top, files = package_bytes(module, version, commit)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        directory = tarfile.TarInfo(top)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        archive.addfile(directory)
        for relative, data in files.items():
            info = tarfile.TarInfo(f"{top}/{relative}")
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
        for relative, data in (extra_files or {}).items():
            info = tarfile.TarInfo(relative)
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
        if symlink is not None:
            info = tarfile.TarInfo(symlink)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
    return buffer.getvalue()


def release_files(version=VERSION, commit=COMMIT, **kwargs):
    archives = {module: make_tar(module, version, commit, **kwargs) for module in deck.MODULES}
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  ournotes-{module}-wasm-v{version}.tar.gz\n"
                   for module, data in archives.items()).encode()
    return sums, archives


class PrepareDeckWasmTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.identity = {"version": VERSION, "commit": COMMIT}
        patcher = patch.object(deck.time, "sleep", lambda *_args, **_kwargs: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def fetcher(self, sums, archives, calls=None):
        base = f"{deck.RELEASES}/v{VERSION}"

        def fetch(url, *, token=None, **kwargs):
            if calls is not None:
                calls[url] = calls.get(url, 0) + 1
            if url == f"{base}/SHA256SUMS":
                return sums
            for module, data in archives.items():
                if url == f"{base}/ournotes-{module}-wasm-v{VERSION}.tar.gz":
                    return data
            raise AssertionError(f"Unexpected URL: {url}")
        return fetch

    def test_prepare_verifies_extracts_and_reports_metadata(self):
        sums, archives = release_files()
        output = self.base / "wasm"
        calls = {}
        with patch.object(deck, "fetch_bytes", self.fetcher(sums, archives, calls)):
            metadata = deck.prepare(output, cache=self.base / "cache", identity=self.identity, token="tok")
        self.assertEqual(set(metadata), {"replay_dir", "recommend_dir", "version", "commit"})
        self.assertEqual(metadata["version"], VERSION)
        self.assertEqual(metadata["commit"], COMMIT)
        for module in deck.MODULES:
            directory = Path(metadata[f"{module}_dir"])
            self.assertTrue((directory / "build-info.json").is_file())
            self.assertTrue((directory / f"web/ournotes_{module}_wasm.js").is_file())
            self.assertTrue((directory / f"web/ournotes_{module}_wasm_bg.wasm").is_file())
        self.assertEqual(len(calls), 3)

    def test_cached_archive_is_reused_after_verification(self):
        sums, archives = release_files()
        calls = {}
        output_one, output_two = self.base / "one", self.base / "two"
        with patch.object(deck, "fetch_bytes", self.fetcher(sums, archives, calls)):
            deck.prepare(output_one, cache=self.base / "cache", identity=self.identity)
            deck.prepare(output_two, cache=self.base / "cache", identity=self.identity)
        base = f"{deck.RELEASES}/v{VERSION}"
        for module in deck.MODULES:
            self.assertEqual(calls[f"{base}/ournotes-{module}-wasm-v{VERSION}.tar.gz"], 1)
        self.assertEqual(calls[f"{base}/SHA256SUMS"], 2)

    def test_sha256_mismatch_fails_closed(self):
        sums, archives = release_files()
        lines = sums.decode().splitlines()
        lines[0] = "0" * 64 + "  " + lines[0].split("  ", 1)[1]
        bad = "\n".join(lines).encode() + b"\n"
        output = self.base / "wasm"
        with patch.object(deck, "fetch_bytes", self.fetcher(bad, archives)), \
                self.assertRaisesRegex(deck.DeckWasmError, "SHA-256 differs from SHA256SUMS"):
            deck.prepare(output, identity=self.identity)
        self.assertFalse(output.exists() and any(output.iterdir()))

    def test_archive_traversal_and_symlink_are_rejected(self):
        attack = make_tar("replay", extra_files={f"ournotes-replay-wasm-v{VERSION}/../escape": b"x"})
        archive = self.base / "attack.tar.gz"
        archive.write_bytes(attack)
        with self.assertRaisesRegex(deck.DeckWasmError, "unsafe path"):
            deck.extract_package(archive, self.base / "out", module="replay", version=VERSION)
        self.assertFalse((self.base / "out").exists())
        self.assertFalse((self.base / "escape").exists())

        link = make_tar("replay", symlink=f"ournotes-replay-wasm-v{VERSION}/link")
        link_path = self.base / "link.tar.gz"
        link_path.write_bytes(link)
        with self.assertRaisesRegex(deck.DeckWasmError, "symlink"):
            deck.extract_package(link_path, self.base / "out2", module="replay", version=VERSION)
        self.assertFalse((self.base / "out2").exists())

    def test_commit_mismatch_fails_closed(self):
        sums, archives = release_files(commit="b" * 40)
        output = self.base / "wasm"
        with patch.object(deck, "fetch_bytes", self.fetcher(sums, archives)), \
                self.assertRaisesRegex(deck.DeckWasmError, "commit"):
            deck.prepare(output, identity=self.identity)

    def test_parse_sums_rejects_malformed_and_duplicate_entries(self):
        with self.assertRaises(deck.DeckWasmError):
            deck.parse_sums(b"not-a-sum\n")
        line = f"{'a' * 64}  file.tar.gz\n"
        with self.assertRaises(deck.DeckWasmError):
            deck.parse_sums((line + line).encode())
        self.assertEqual(deck.parse_sums(line.encode()), {"file.tar.gz": "a" * 64})


if __name__ == "__main__":
    unittest.main()
