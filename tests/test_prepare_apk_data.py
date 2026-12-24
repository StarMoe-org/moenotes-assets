import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from deploy.prepare_apk_data import ApkDataError, prepare, safe_playfetch_diagnostic, verified_base
from updater.publication import digest


class PrepareApkDataTests(unittest.TestCase):
    def test_playfetch_diagnostic_redacts_credentials_urls_and_emails(self):
        credential = json.dumps({"accounts": [{"name": "ci-account", "email": "private@example.test",
                                               "aas_token": "aas-secret-value"}]}).encode()
        error = subprocess.CalledProcessError(
            1, ["playfetch"], stderr="HTTP 403 https://play.example.test/download?token=hidden "
            "aas_token=aas-secret-value account=ci-account private@example.test")

        detail = safe_playfetch_diagnostic(error, credential)

        self.assertIn("HTTP 403", detail)
        self.assertIn("[url]", detail)
        self.assertNotIn("hidden", detail)
        self.assertNotIn("aas-secret-value", detail)
        self.assertNotIn("ci-account", detail)
        self.assertNotIn("private@example.test", detail)

    @staticmethod
    def write_apk(directory, name, entries):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        with zipfile.ZipFile(path, "w") as archive:
            for entry, data in entries:
                archive.writestr(entry, data)
        return path

    def fixture(self, root, package="com.bilibili.sirius", version=123, include_scripts=True):
        directory = root / package / str(version)
        entries = [("assets/bin/Data/data.unity3d", b"fixture boot")]
        if include_scripts:
            entries.append(("assets/aa/Android/shared_monoscripts.bundle", b"fixture scripts"))
        base = self.write_apk(directory, "base.apk", entries)
        apk_bytes = base.read_bytes()
        sha = digest(apk_bytes)
        manifest = dict(app=dict(package=package, version_code=version, version_name="fixture"),
                        files=[dict(role="base", name="base.apk", size=len(apk_bytes), play_sha256=sha,
                                    local=dict(sha256=sha), verified=True)])
        (directory / "manifest.json").write_text(json.dumps(manifest))
        return base, manifest

    def test_verified_base_refuses_duplicate_script_splits_and_invalid_checksum(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base, manifest = self.fixture(root)
            split = self.write_apk(base.parent, "split.apk", [
                ("assets/aa/Android/shared_monoscripts.bundle", b"another scripts")])
            data = split.read_bytes()
            manifest["files"].append(dict(role="split", name="split.apk", size=len(data),
                                          play_sha256=digest(data), local=dict(sha256=digest(data)), verified=True))
            (base.parent / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ApkDataError, "Multiple APKs"):
                verified_base(root, "com.bilibili.sirius")
            (base.parent / "split.apk").unlink()
            manifest["files"] = manifest["files"][:1]
            (base.parent / "manifest.json").write_text(json.dumps(manifest))
            selected, scripts, source, directory = verified_base(root, "com.bilibili.sirius")
            self.assertEqual(selected, base)
            self.assertIsNone(scripts)
            self.assertEqual(source["baseSha256"], digest(base.read_bytes()))
            self.assertEqual(directory, base.parent)
            manifest["files"] = manifest["files"][:1]
            manifest["files"][0]["play_sha256"] = digest(b"wrong")
            (base.parent / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(ApkDataError):
                verified_base(root, "com.bilibili.sirius")

    def test_outer_retry_preserves_complete_apks_for_playfetch_hash_reuse(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assembly = root / "MoenotesAssets.dll"
            assembly.write_bytes(b"assembly")
            cache = root / "cache"
            output = root / "player-site" / "apk-data"
            playfetch_calls = []
            retained = {}

            def run(command, **kwargs):
                if command[0] == "playfetch":
                    downloads = Path(command[command.index("-out-root") + 1])
                    playfetch_calls.append(downloads)
                    if len(playfetch_calls) == 1:
                        base, manifest = self.fixture(downloads, include_scripts=False)
                        split = self.write_apk(base.parent, "split.apk", [
                            ("assets/aa/Android/shared_monoscripts.bundle", b"verified split")])
                        split_sha = digest(split.read_bytes())
                        manifest["files"].append(dict(role="split", name=split.name, size=split.stat().st_size,
                                                      play_sha256=split_sha, local=dict(sha256=split_sha), verified=True))
                        (base.parent / "manifest.json").write_text(json.dumps(manifest))
                        retained["base"] = base
                        retained["split"] = split
                        raise subprocess.CalledProcessError(1, command, stderr="split download ended unexpectedly")
                    self.assertEqual(playfetch_calls[-1], playfetch_calls[0])
                    self.assertTrue(retained["base"].is_file())
                    self.assertTrue(retained["split"].is_file())
                    return None

                base = Path(command[3])
                target = Path(command[4])
                scripts = Path(command[command.index("--scripts-apk") + 1])
                target.mkdir(parents=True)
                (target / "apk.json").write_text(json.dumps(dict(
                    format=1, apk=dict(sha256=digest(base.read_bytes()), bytes=base.stat().st_size,
                                       scriptsSha256=digest(scripts.read_bytes()),
                                       bootSha256=digest(base.read_bytes()), unityVersion="6000.3"),
                    scripts=dict(file="shared.assets", classes=[[1, "A", "N", "C"]]),
                    resources={"cubismMask": {"shader": "Mask"}}, shaders=[])))
                return None

            flattened = dict(version="2", default="ci", accounts="[object Object]",
                             accounts_0_name="ci", accounts_0_email="ci@example.invalid",
                             accounts_0_aas_token="test-only", accounts_0_added_at="2026-12-16T00:00:00Z")
            with patch.dict(os.environ, flattened, clear=True):
                with patch("deploy.prepare_apk_data.subprocess.run", side_effect=run):
                    provenance = prepare("playfetch", "com.bilibili.sirius", "ja_JP", assembly, output, cache)

            self.assertEqual(len(playfetch_calls), 2)
            self.assertEqual(provenance["versionCode"], 123)
            self.assertTrue((output / "source.json").is_file())

    def test_prepare_uses_private_credentials_temporary_download_and_split(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assembly = root / "MoenotesAssets.dll"
            assembly.write_bytes(b"assembly")
            cache = root / "cache"
            output = root / "player-site" / "apk-data"
            calls = []
            credential_paths = []
            split_paths = []

            def run(command, **kwargs):
                calls.append(command)
                if command[0] == "playfetch":
                    credential_file = Path(kwargs["env"]["PLAYFETCH_CREDENTIALS"])
                    credential_paths.append(credential_file)
                    self.assertTrue(credential_file.is_file())
                    if os.name != "nt":
                        self.assertEqual(credential_file.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads(credential_file.read_bytes())["default"], "ci")
                    self.assertNotIn("MOENOTES_PLAYFETCH_ACCOUNTS", kwargs["env"])
                    downloads = Path(command[command.index("-out-root") + 1])
                    self.assertNotEqual(downloads, cache / "downloads")
                    base, _ = self.fixture(downloads, include_scripts=False)
                    split = self.write_apk(base.parent, "split.apk", [
                        ("assets/aa/Android/shared_monoscripts.bundle", b"downloaded split scripts")])
                    sha = digest(split.read_bytes())
                    manifest_path = base.parent / "manifest.json"
                    manifest = json.loads(manifest_path.read_bytes())
                    manifest["files"].append(dict(role="split", name=split.name, size=split.stat().st_size,
                                                  play_sha256=sha, local=dict(sha256=sha), verified=True))
                    manifest_path.write_text(json.dumps(manifest))
                else:
                    base = Path(command[3])
                    target = Path(command[4])
                    self.assertIn("--scripts-apk", command)
                    scripts = Path(command[command.index("--scripts-apk") + 1])
                    split_paths.append(scripts)
                    self.assertTrue(scripts.is_file())
                    target.mkdir(parents=True)
                    (target / "apk.json").write_text(json.dumps(dict(
                        format=1, apk=dict(sha256=digest(base.read_bytes()), bytes=base.stat().st_size,
                                           scriptsSha256=digest(scripts.read_bytes()),
                                           bootSha256=digest(base.read_bytes()), unityVersion="6000.3"),
                        scripts=dict(file="shared.assets", classes=[[1, "A", "N", "C"]]),
                        resources={"cubismMask": {"shader": "Mask"}}, shaders=[])))
                return None

            flattened = dict(version="2", default="ci", accounts="[object Object]",
                             accounts_0_name="ci", accounts_0_email="ci@example.invalid",
                             accounts_0_aas_token="test-only", accounts_0_added_at="2026-12-16T00:00:00Z")
            with patch.dict(os.environ, flattened, clear=True):
                with patch("deploy.prepare_apk_data.subprocess.run", side_effect=run):
                    provenance = prepare("playfetch", "com.bilibili.sirius", "ja_JP", assembly, output, cache)

            self.assertFalse(credential_paths[0].exists())
            self.assertFalse(split_paths[0].exists())
            self.assertEqual(provenance["versionCode"], 123)
            self.assertTrue((output / "source.json").is_file())
            self.assertTrue((output / "apk.json").is_file())
            self.assertFalse(any(path.suffix.lower() in (".apk", ".apks") for path in output.rglob("*")))
            self.assertFalse((cache / "downloads").exists())


    def test_prepare_passes_verified_asset_split_and_rejects_raw_bundle_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assembly = root / "MoenotesAssets.dll"
            assembly.write_bytes(b"assembly")
            cache = root / "cache"
            output = root / "player-site" / "apk-data"
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                if command[0] == "playfetch":
                    downloads = Path(command[command.index("-out-root") + 1])
                    base, manifest = self.fixture(downloads)
                    split = self.write_apk(base.parent, "split_assets.apk", [
                        ("assets/aa/catalog.bin", b"catalog"),
                        ("assets/aa/Android/local.bundle", b"bundle")])
                    sha = digest(split.read_bytes())
                    manifest["files"].append(dict(role="split", name=split.name, size=split.stat().st_size,
                                                  play_sha256=sha, local=dict(sha256=sha), verified=True))
                    (base.parent / "manifest.json").write_text(json.dumps(manifest))
                    return None
                base, target = Path(command[3]), Path(command[4])
                assets = [Path(command[i + 1]) for i, value in enumerate(command) if value == "--asset-apk"]
                self.assertEqual(len(assets), 1)
                self.assertEqual(assets[0].name, "split_assets.apk")
                target.mkdir(parents=True)
                (target / "apk.json").write_text(json.dumps(dict(
                    format=1,
                    apk=dict(sha256=digest(base.read_bytes()), bytes=base.stat().st_size,
                             assetsSha256=[digest(assets[0].read_bytes())], unityVersion="6000.3"),
                    scripts=dict(file="shared.assets", classes=[[1, "A", "N", "C"]]),
                    resources={}, shaders=[])))
                if output != target:
                    (target / "leak.bundle").write_bytes(b"raw")
                return None

            flattened = dict(version="2", default="ci", accounts="[object Object]",
                             accounts_0_name="ci", accounts_0_email="ci@example.invalid",
                             accounts_0_aas_token="test-only", accounts_0_added_at="2026-12-16T00:00:00Z")
            with patch.dict(os.environ, flattened, clear=True):
                with patch("deploy.prepare_apk_data.subprocess.run", side_effect=run):
                    provenance = prepare("playfetch", "com.bilibili.sirius", "ja_JP", assembly, output, cache)
            self.assertEqual(len(provenance["assetsSha256"]), 1)
            source = json.loads((output / "source.json").read_bytes())
            self.assertEqual(source["assetsSha256"], provenance["assetsSha256"])

            bad_output = root / "player-site" / "apk-data-bad"
            with patch.dict(os.environ, flattened, clear=True):
                with patch("deploy.prepare_apk_data.subprocess.run", side_effect=run):
                    with self.assertRaisesRegex(ApkDataError, "Raw APK or bundle"):
                        prepare("playfetch", "com.bilibili.sirius", "ja_JP", assembly, bad_output, cache)
            self.assertFalse(bad_output.exists())


if __name__ == "__main__":
    unittest.main()
