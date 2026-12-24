"""Fetch a verified base APK and publish only the C#-derived Live2D data."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path


_HASH = re.compile(r"[0-9a-f]{64}\Z")
_ACCOUNT_FIELD = re.compile(r"accounts_(\d+)_(name|email|aas_token|region|currency|added_at)\Z", re.IGNORECASE)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_URL = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_EMAIL = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
_SECRET_FIELD = re.compile(r"(?i)\b(token|authorization|password|credential|aas_token)\b([\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+")


class ApkDataError(RuntimeError):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def safe_playfetch_diagnostic(error, credential_data):
    raw = error.stderr or error.stdout or ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    text = _ANSI.sub("", str(raw)).replace("\r", " ")
    try:
        document = json.loads(credential_data)
        for account in document.get("accounts", []):
            if isinstance(account, dict):
                for field in ("aas_token", "email", "name"):
                    secret = account.get(field)
                    if isinstance(secret, str) and secret:
                        text = text.replace(secret, "[redacted]")
    except (TypeError, ValueError):
        pass
    text = _URL.sub("[url]", text)
    text = _EMAIL.sub("[email]", text)
    text = _SECRET_FIELD.sub(lambda match: f"{match.group(1)}=[redacted]", text)
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    detail = " | ".join(lines[-6:])[:1200]
    return detail or "no diagnostic output"


def credentials_bytes(env):
    path = env.get("PLAYFETCH_CREDENTIALS")
    if path:
        credential_path = Path(path)
        if credential_path.is_symlink() or not credential_path.is_file():
            raise ApkDataError("Playfetch credentials file is unavailable")
        data = credential_path.read_bytes()
        return _validate_credentials(data)

    version = env.get("version")
    default = env.get("default")
    if version is None or default is None:
        raise ApkDataError("Trusted Playfetch credentials are required")
    try:
        version_value = int(version)
    except (ValueError, TypeError) as error:
        raise ApkDataError("Imported Playfetch version is invalid") from error
    indexed = {}
    for key, value in env.items():
        match = _ACCOUNT_FIELD.fullmatch(key)
        if match:
            indexed.setdefault(int(match.group(1)), {})[match.group(2).lower()] = value
    if not indexed or sorted(indexed) != list(range(len(indexed))):
        raise ApkDataError("Imported Playfetch account fields are incomplete")
    accounts = [indexed[index] for index in range(len(indexed))]
    return _validate_credentials(json.dumps(dict(version=version_value, default=default, accounts=accounts)).encode())


def _validate_credentials(data):
    try:
        document = json.loads(data)
    except (ValueError, TypeError) as error:
        raise ApkDataError("Playfetch credential document is invalid") from error
    if (not isinstance(document, dict) or type(document.get("version")) is not int
            or not isinstance(document.get("default"), str)
            or not isinstance(document.get("accounts"), list) or not document["accounts"]):
        raise ApkDataError("Playfetch credential document has an invalid account store")
    fields = {"name", "email", "aas_token", "region", "currency", "added_at"}
    names = []
    for account in document["accounts"]:
        if (not isinstance(account, dict) or not {"name", "email", "aas_token", "added_at"} <= account.keys()
                or set(account) - fields
                or any(not isinstance(account.get(key), str) or not account[key]
                       for key in ("name", "email", "aas_token", "added_at"))):
            raise ApkDataError("Playfetch account record is incomplete")
        try:
            datetime.fromisoformat(account["added_at"].replace("Z", "+00:00"))
        except ValueError as error:
            raise ApkDataError("Playfetch account timestamp is invalid") from error
        names.append(account["name"])
    if len(set(names)) != len(names) or document["default"] not in names:
        raise ApkDataError("Playfetch default account is invalid")
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def verified_base(downloads, package):
    base, script, provenance, directory, _ = _verified_delivery(downloads, package)
    return base, script, provenance, directory


def _verified_delivery(downloads, package):
    root = downloads / package
    if not root.is_dir():
        raise ApkDataError("Playfetch produced no package directory")
    versions = [(int(p.name), p) for p in root.iterdir()
                if p.is_dir() and p.name.isascii() and p.name.isdigit()]
    if not versions:
        raise ApkDataError("Playfetch produced no version directory")
    version_code, directory = max(versions)
    try:
        manifest_bytes = (directory / "manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes)
        app, records = manifest["app"], manifest["files"]
        if app.get("package") != package or app.get("version_code") != version_code or not isinstance(records, list):
            raise ApkDataError("Playfetch manifest package or version mismatch")
        files = {}
        for row in records:
            name = row["name"]
            if (not isinstance(name, str) or Path(name).name != name or not name.endswith(".apk")
                    or name in files or row.get("verified") is not True or type(row.get("size")) is not int
                    or row["size"] <= 0 or not _HASH.fullmatch(row.get("play_sha256", ""))):
                raise ApkDataError("Playfetch APK entry is invalid or unverified")
            file = directory / name
            if file.is_symlink() or not file.is_file() or file.stat().st_size != row["size"]:
                raise ApkDataError("Playfetch APK is missing or has the wrong size")
            actual = sha256(file.read_bytes())
            if actual != row["play_sha256"] or row["local"].get("sha256") != actual:
                raise ApkDataError("Playfetch APK checksum mismatch")
            files[name] = file
        base = files.get("base.apk")
        if base is None:
            raise ApkDataError("Playfetch manifest has no base APK")
        script = None
        for file in files.values():
            with zipfile.ZipFile(file) as archive:
                if "assets/aa/Android/shared_monoscripts.bundle" in archive.namelist():
                    if script is not None:
                        raise ApkDataError("Multiple APKs contain shared_monoscripts.bundle")
                    script = file
        if script is None:
            raise ApkDataError("Verified APK set has no shared_monoscripts.bundle")
        base_hash = sha256(base.read_bytes())
        provenance = dict(package=package, versionCode=version_code, versionName=app.get("version_name", ""),
                          baseSha256=base_hash, baseBytes=base.stat().st_size, playSha256=base_hash,
                          manifestSha256=sha256(manifest_bytes))
        if script != base:
            provenance["scriptsSha256"] = sha256(script.read_bytes())
        return base, None if script == base else script, provenance, directory, files
    except ApkDataError:
        raise
    except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
        raise ApkDataError("Playfetch delivery manifest or APKs are invalid") from error


def prepare(playfetch, package, locale, assembly, output, cache, *, scripts_split=True, mihomo=False, raw_output=None):
    from .play_network import play_proxy

    if not re.fullmatch(r"[A-Za-z0-9._]+", package):
        raise ValueError("Invalid APK package name")
    if output.exists():
        raise ValueError("APK-derived output already exists")
    if not assembly.is_file():
        raise ValueError("C# assembly is missing")
    cache.mkdir(parents=True, exist_ok=True)
    credential_data = credentials_bytes(os.environ)
    selected_account = json.loads(credential_data)["default"]
    output.parent.mkdir(parents=True, exist_ok=True)
    print(f"[apk-data] stage=playfetch status=started package={package} locale={locale}", file=sys.stderr, flush=True)
    try:
        # Downloads, Play session cache and credential file all live only for this isolated operation.
        with tempfile.TemporaryDirectory(prefix="playfetch-auth-", dir=cache) as auth_root:
            auth = Path(auth_root)
            downloads, config, state = auth / "downloads", auth / "config", auth / "state"
            downloads.mkdir(mode=0o700)
            config.mkdir(mode=0o700)
            state.mkdir(mode=0o700)
            credential_path = auth / "credentials.json"
            credential_path.write_bytes(credential_data)
            credential_path.chmod(0o600)
            passthrough = ("PATH", "SYSTEMROOT", "WINDIR", "DOTNET_ROOT", "LD_LIBRARY_PATH",
                           "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
            env = {key: os.environ[key] for key in passthrough if key in os.environ}
            env.update(PLAYFETCH_CREDENTIALS=str(credential_path), XDG_CONFIG_HOME=str(config),
                       XDG_CACHE_HOME=str(state), HOME=str(auth), TMP=str(auth), TEMP=str(auth), TMPDIR=str(auth))

            def pull():
                command = [playfetch, "pull", package, "-out-root", str(downloads), "-mode", "split",
                           "-locale", locale, "-account", selected_account]
                for attempt in range(3):
                    started = time.monotonic()
                    try:
                        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env=env, text=True, timeout=900)
                        print(f"[apk-data] stage=playfetch status=ok package={package} attempt={attempt + 1} "
                              f"elapsed_s={int(time.monotonic() - started)}", file=sys.stderr, flush=True)
                        return
                    except subprocess.TimeoutExpired as error:
                        detail = safe_playfetch_diagnostic(error, credential_data)
                        print(f"[apk-data] stage=playfetch status=timeout package={package} attempt={attempt + 1} "
                              f"elapsed_s={int(time.monotonic() - started)} detail={detail}", file=sys.stderr, flush=True)
                        if attempt == 2:
                            raise
                        print(f"[apk-data] stage=playfetch retry={attempt + 1}", file=sys.stderr, flush=True)
                    except subprocess.CalledProcessError as error:
                        detail = safe_playfetch_diagnostic(error, credential_data)
                        # Keep complete files: Playfetch re-hashes each existing APK against the fresh official
                        # delivery digests before reusing it. Incomplete .part files are removed by Playfetch.
                        print(f"[apk-data] stage=playfetch status=failed package={package} attempt={attempt + 1} "
                              f"elapsed_s={int(time.monotonic() - started)} exit={error.returncode} detail={detail}",
                              file=sys.stderr, flush=True)
                        if attempt == 2:
                            raise
                        print(f"[apk-data] stage=playfetch retry={attempt + 1}", file=sys.stderr, flush=True)

            if mihomo:
                with play_proxy() as proxy:
                    env["HTTPS_PROXY"] = proxy
                    env.pop("https_proxy", None)
                    env.pop("NO_PROXY", None)
                    env.pop("no_proxy", None)
                    pull()
            else:
                pull()

            base, script, provenance, version_directory, verified_files = _verified_delivery(downloads, package)
            asset_apks = []
            for name in sorted(verified_files):
                candidate = verified_files[name]
                if candidate == base:
                    continue
                with zipfile.ZipFile(candidate) as archive:
                    entries = archive.namelist()
                if ("assets/aa/catalog.bin" in entries or "assets/aa/Android/catalog.bin" in entries
                        or any(entry.startswith("assets/aa/Android/") and entry.endswith(".bundle")
                               and not entry.endswith("/shared_monoscripts.bundle") for entry in entries)):
                    asset_apks.append(candidate)
            asset_hashes = [_sha256_file(path) for path in asset_apks]
            if asset_hashes:
                provenance["assetsSha256"] = asset_hashes
            if raw_output is not None:
                raw_output = Path(raw_output)
                if raw_output.exists() and any(raw_output.iterdir()):
                    raise ApkDataError("Raw APK output already exists")
                raw_output.mkdir(parents=True, exist_ok=True)
                for apk in sorted(version_directory.glob("*.apk")):
                    if apk.is_symlink() or not apk.is_file():
                        raise ApkDataError("Playfetch produced an unsafe raw APK")
                    shutil.copyfile(apk, raw_output / apk.name)
            args = ["dotnet", str(assembly), "apk-data", str(base), str(output)]
            if scripts_split and script is not None:
                args.extend(("--scripts-apk", str(script)))
            for asset_apk in asset_apks:
                args.extend(("--asset-apk", str(asset_apk)))
            try:
                subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                               text=True, timeout=7200)
            except subprocess.CalledProcessError as error:
                detail = safe_playfetch_diagnostic(error, credential_data)
                print(f"[apk-data] stage=extract status=failed package={package} exit={error.returncode} detail={detail}",
                      file=sys.stderr, flush=True)
                raise ApkDataError(f"C# apk-data extraction failed for {package} (exit={error.returncode}): {detail}") from error

        document = json.loads((output / "apk.json").read_bytes())
        derived = document.get("apk", {})
        if (document.get("format") != 1 or derived.get("sha256") != provenance["baseSha256"]
                or derived.get("bytes") != provenance["baseBytes"]
                or derived.get("scriptsSha256") != provenance.get("scriptsSha256")
                or derived.get("bootSha256", provenance["baseSha256"]) != provenance.get("bootSha256", provenance["baseSha256"])
                or derived.get("assetsSha256", []) != provenance.get("assetsSha256", [])
                or (script is not None and derived.get("bootSha256") != provenance["baseSha256"])):
            raise ApkDataError("C# APK-derived output does not match verified Playfetch APKs")
        (output / "source.json").write_text(json.dumps(dict(format=1, **provenance), sort_keys=True,
                                                         separators=(",", ":")))
        if any(file.suffix.lower() in (".apk", ".apks", ".xapk", ".bundle", ".unity3d") for file in output.rglob("*")):
            raise ApkDataError("Raw APK or bundle must not be included in derived output")
        print(f"[apk-data] stage=extract status=done version_code={provenance['versionCode']} "
              f"apk_sha256={provenance['baseSha256'][:12]} script_split={script is not None} "
              f"files={sum(file.is_file() for file in output.rglob('*'))}", file=sys.stderr, flush=True)
        return provenance
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError,
            zipfile.BadZipFile) as error:
        shutil.rmtree(output, ignore_errors=True)
        raise ApkDataError(f"Playfetch or C# APK-derived extraction failed ({type(error).__name__})") from error
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playfetch", default="playfetch")
    parser.add_argument("--package", default="com.bilibili.sirius")
    parser.add_argument("--locale", default="ja_JP")
    parser.add_argument("--assembly", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--raw-output", type=Path, help="temporary local APK directory for an upstream decoder; never publish it")
    parser.add_argument("--no-scripts-split", action="store_true")
    parser.add_argument("--mihomo", action="store_true")
    args = parser.parse_args()
    try:
        prepare(args.playfetch, args.package, args.locale, args.assembly, args.output, args.cache,
                scripts_split=not args.no_scripts_split, mihomo=args.mihomo, raw_output=args.raw_output)
    except Exception as error:
        print(f"APK-derived data preparation aborted ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
