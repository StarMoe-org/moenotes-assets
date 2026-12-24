import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from deploy.fetch_apk_data import (
    ApkBundleError,
    BUNDLE_NAME,
    MANIFEST_NAME,
    extract_verified_bundle,
    package_bundle,
)
from updater import player_site
from updater.publication import IntegrityError, digest
from updater.storage import LocalStore


def _write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _story_artifact(name: str, data: bytes):
    sha = digest(data)
    if name.startswith("assets/"):
        media, stored = "image/png", "story-runtime/" + name
    elif name.endswith(".json"):
        media, stored = "application/json", f"story-runtime/shaders/{sha}.json"
    else:
        media, stored = "text/plain; charset=utf-8", f"story-runtime/shaders/{sha}.glsl"
    return name, stored, media, data, sha


def make_derived(root: Path, package="com.bilibili.sirius", version_code=1, *, story=True, assets=None):
    root.mkdir(parents=True, exist_ok=True)
    apk_sha = digest(package.encode())
    source = dict(format=1, package=package, versionCode=version_code, versionName="fixture",
                  baseSha256=apk_sha, baseBytes=2048, playSha256=apk_sha,
                  manifestSha256=digest(b"manifest"))
    document = dict(format=1, apk=dict(sha256=apk_sha, bytes=2048, unityVersion="6000.3"),
                    scripts=dict(file="shared.assets", classes=[[1, "Assembly", "Game", "Example"]]),
                    resources={}, shaders=[])
    if assets is not None:
        document["apk"]["assetsSha256"] = list(assets)
        source["assetsSha256"] = list(assets)
    if story:
        png = b"\x89PNG\r\n\x1a\n" + b"synthetic-png"
        document_bytes = b'{"key":"EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow","nodes":[]}'
        artifacts = []
        doc_path = f"story-runtime/entries/{digest(b'EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow')}.json"
        _write(root / doc_path, document_bytes)
        artifacts.append(dict(name="prefab.json", path=doc_path, mediaType="application/json",
                              bytes=len(document_bytes), sha256=digest(document_bytes)))
        png_name = f"assets/{digest(png)}.png"
        for name, stored, media, data, sha in [
            _story_artifact(png_name, png),
            _story_artifact("shaders/shaders.json", b"[]"),
            _story_artifact("shaders/Text_Shader/gles3/test.glsl", b"void main() {}"),
        ]:
            _write(root / stored, data)
            artifacts.append(dict(name=name, path=stored, mediaType=media, bytes=len(data), sha256=sha))
        document["storyRuntime"] = {"entries": {
            "EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow": {
                "document": doc_path,
                "artifacts": artifacts,
            }
        }}
    _write(root / "apk.json", json.dumps(document, sort_keys=True).encode())
    _write(root / "source.json", json.dumps(source, sort_keys=True).encode())
    return document


class PlayerSiteStoryRuntimeTests(unittest.TestCase):
    def test_verifies_publishes_and_restores_story_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "player"
            make_derived(folder / "apk-data")
            hashes, counts = player_site.verify(folder)
            self.assertGreater(counts["apk_data"], 2)
            self.assertIn("apk-data/story-runtime/assets/" + digest(b"\x89PNG\r\n\x1a\nsynthetic-png") + ".png", hashes)
            store = LocalStore(base / "store")
            revision = player_site.stage(store, folder)
            self.assertEqual(player_site.restore(store, revision), (hashes, counts))

    def test_rejects_orphan_tampered_and_raw_story_runtime_files(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "player"
            make_derived(folder / "apk-data")
            orphan = folder / "apk-data" / "story-runtime" / "entries" / ("f" * 64 + ".json")
            _write(orphan, b"{}")
            with self.assertRaisesRegex(IntegrityError, "unreferenced files"):
                player_site.verify(folder)
            orphan.unlink()
            _write(folder / "apk-data" / "base.apk", b"raw")
            with self.assertRaisesRegex(IntegrityError, "unreferenced files"):
                player_site.verify(folder)
            (folder / "apk-data" / "base.apk").unlink()
            png = folder / "apk-data" / "story-runtime" / "assets" / (digest(b"\x89PNG\r\n\x1a\nsynthetic-png") + ".png")
            original = png.read_bytes()
            png.write_bytes(original + b"tampered")
            with self.assertRaisesRegex(IntegrityError, "digest mismatch"):
                player_site.verify(folder)
            png.write_bytes(original)
            manifest = folder / "apk-data" / "apk.json"
            doc = json.loads(manifest.read_bytes())
            doc["storyRuntime"]["entries"]["EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow"]["artifacts"][1]["sha256"] = "0" * 64
            manifest.write_text(json.dumps(doc))
            with self.assertRaises(IntegrityError):
                player_site.verify(folder)


class FetchApkDataStoryRuntimeTests(unittest.TestCase):
    def test_packages_and_restores_story_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            intl, jp, out, extracted = root / "intl", root / "jp", root / "pkg", root / "out"
            make_derived(intl)
            make_derived(jp, "com.bushiroad.sirius", 10072)
            manifest = package_bundle(intl, jp, out)
            self.assertGreater(manifest["fileCount"], 4)
            restored = extract_verified_bundle((out / MANIFEST_NAME).read_bytes(), (out / BUNDLE_NAME).read_bytes(), extracted)
            self.assertEqual(restored["sha256"], manifest["sha256"])
            self.assertTrue((extracted / "story-runtime" / "shaders" / "shaders.json").is_file() or
                            any((extracted / "story-runtime" / "shaders").glob("*.json")))
            self.assertTrue((extracted / "jp" / "apk.json").is_file())

    def test_rejects_story_runtime_orphans_tampering_and_raw_archives(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            intl, jp, out = root / "intl", root / "jp", root / "pkg"
            make_derived(intl)
            make_derived(jp, "com.bushiroad.sirius", 10072)
            orphan = _write(intl / "story-runtime" / "extra.png", b"\x89PNG\r\n\x1a\nx")
            with self.assertRaisesRegex(ApkBundleError, "missing or unreferenced"):
                package_bundle(intl, jp, out)
            orphan.unlink()
            raw = _write(intl / "story-runtime" / "raw.bundle", b"raw")
            with self.assertRaisesRegex(ApkBundleError, "raw APK or bundle"):
                package_bundle(intl, jp, out)
            raw.unlink()
            unsupported = _write(intl / "story-runtime" / "notes.txt", b"text")
            with self.assertRaisesRegex(ApkBundleError, "unsupported file extension"):
                package_bundle(intl, jp, out)
            unsupported.unlink()
            png = next((intl / "story-runtime" / "assets").glob("*.png"))
            original = png.read_bytes()
            png.write_bytes(original + b"tampered")
            with self.assertRaisesRegex(ApkBundleError, "digest mismatch"):
                package_bundle(intl, jp, out)
            png.write_bytes(original)
            package_bundle(intl, jp, out)
            manifest_bytes = (out / MANIFEST_NAME).read_bytes()
            with self.assertRaisesRegex(ApkBundleError, "SHA-256 mismatch"):
                extract_verified_bundle(manifest_bytes, b"tampered", root / "bad")
