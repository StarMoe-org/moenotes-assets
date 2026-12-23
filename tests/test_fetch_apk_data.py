import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from deploy.fetch_apk_data import ApkBundleError, BUNDLE_NAME, MANIFEST_NAME, extract_verified_bundle, package_bundle
from deploy.play_network import configuration


class PlayNetworkConfigTests(unittest.TestCase):
    def test_mihomo_configuration_uses_url_test_with_health_check(self):
        cfg = configuration(17890)
        group = cfg["proxy-groups"][0]
        self.assertEqual(group["name"], "egress")
        self.assertEqual(group["type"], "url-test")
        self.assertEqual(group["lazy"], False)
        self.assertIn("generate_204", group["url"])
        hc = cfg["proxy-providers"]["sub"]["health-check"]
        self.assertTrue(hc["enable"])


class FetchApkDataTests(unittest.TestCase):
    @staticmethod
    def _write_derived(directory: Path, package: str, version_code: int) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        sha = "a" * 64
        (directory / "apk.json").write_text(
            json.dumps({"format": 1, "apk": {"sha256": sha, "bytes": 1234}, "shaders": []}),
            encoding="utf-8",
        )
        (directory / "source.json").write_text(
            json.dumps({"format": 1, "package": package, "versionCode": version_code, "baseSha256": sha, "baseBytes": 1234}),
            encoding="utf-8",
        )
        (directory / "shared.assets").write_bytes(b"derived-bytes")

    def test_package_and_verified_extract_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intl, jp, out, extracted = root / "intl", root / "jp", root / "pkg", root / "out"
            self._write_derived(intl, "com.bilibili.sirius", 115)
            self._write_derived(jp, "com.bushiroad.sirius", 10072)

            manifest = package_bundle(intl, jp, out)
            self.assertEqual(manifest["intl"]["versionCode"], 115)
            self.assertEqual(manifest["jp"]["versionCode"], 10072)

            manifest_bytes = (out / MANIFEST_NAME).read_bytes()
            bundle_bytes = (out / BUNDLE_NAME).read_bytes()
            restored = extract_verified_bundle(manifest_bytes, bundle_bytes, extracted)
            self.assertEqual(restored["sha256"], manifest["sha256"])
            self.assertTrue((extracted / "apk.json").is_file())
            self.assertTrue((extracted / "jp" / "apk.json").is_file())

    def test_rejects_raw_apk_and_tampered_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intl, jp, out = root / "intl", root / "jp", root / "pkg"
            self._write_derived(intl, "com.bilibili.sirius", 115)
            self._write_derived(jp, "com.bushiroad.sirius", 10072)
            (intl / "base.apk").write_bytes(b"raw")
            with self.assertRaisesRegex(ApkBundleError, "raw APK"):
                package_bundle(intl, jp, out)
            (intl / "base.apk").unlink()

            package_bundle(intl, jp, out)
            manifest_bytes = (out / MANIFEST_NAME).read_bytes()
            with self.assertRaisesRegex(ApkBundleError, "SHA-256 mismatch"):
                extract_verified_bundle(manifest_bytes, b"tampered", root / "bad")

    def test_rejects_path_traversal_in_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tar_path = root / "evil.tar.gz"
            with tarfile.open(tar_path, "w:gz") as archive:
                import io
                info = tarfile.TarInfo(name="../escape.txt")
                info.size = 3
                archive.addfile(info, io.BytesIO(b"bad"))
            bundle = tar_path.read_bytes()
            import hashlib
            manifest = json.dumps({
                "format": 1,
                "sha256": hashlib.sha256(bundle).hexdigest(),
                "bytes": len(bundle),
            }).encode()
            with self.assertRaisesRegex(ApkBundleError, "Unsafe tar member"):
                extract_verified_bundle(manifest, bundle, root / "out")


if __name__ == "__main__":
    unittest.main()
