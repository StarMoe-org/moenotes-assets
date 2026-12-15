import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from nnnotes import deckdata, musicdata

from updater.master import MasterData, MasterError
from updater.publication import digest, encode


TABLES = musicdata.tables_of(False, False)
ROOT = "https://mirror.invalid/prefix"


class MasterDataTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.index = self.root / "index.json"
        self.regions = {}
        self.tw = self.mirror("tw", "hk-tw-mo")
        self.item = self.regions["hk-tw-mo"]
        self.directory = self.root / "tw/master"

    def save(self):
        self.index.write_bytes(encode(dict(schema_version=1, regions=self.regions)))

    def mirror(self, region, slug):
        folder = self.root / region / "master"
        folder.mkdir(parents=True)
        version = ("1.1.0.400/" if region == "jp" else "") + "a" * 32
        entry = dict(version=version, resource_version="1.3.0.102.2f6b8331", client_version="1.3.0",
                     upstream={"api_root": "https://private.invalid"}, snapshot_path="local-secret")
        if region == "jp":
            entry.update(resource_version="1.1.0.400", resource_hash="b" * 32)
        files = {}
        binaries = []
        for table in TABLES:
            data = encode({"_allData": [{"_id": 1, "region": region}]})
            name = table + ".json"
            (folder / name).write_bytes(data)
            files[name] = digest(data)
            binaries.append(dict(name=table + ".bin", size=128, hash=digest(table.encode()).upper()))
        manifest = encode(dict(version=version, files=binaries))
        (folder / "MasterManifest.json").write_bytes(manifest)
        files["MasterManifest.json"] = entry["manifest_sha256"] = digest(manifest)
        self.regions[slug] = dict(path=f"/{region}/master/", entry=entry, files=files)
        self.save()
        return dict(region=region, metadata_region=slug, resource_version=entry["resource_version"],
                    resource_hash=entry.get("resource_hash"), master_version=version, client_version="1.3.0")

    def replace(self, name, data):
        (self.directory / name).write_bytes(data)
        self.item["files"][name] = digest(data)
        if name == "MasterManifest.json":
            self.item["entry"]["manifest_sha256"] = digest(data)
        self.save()

    def test_scoped_snapshots_have_distinct_json_and_binary_digests(self):
        origins = [self.tw, *(self.mirror(r, r) for r in ("en", "kr", "jp"))]
        master = MasterData(str(self.root))
        for origin in origins:
            region = origin["region"]
            with self.subTest(region=region):
                identity = master.describe(origin)
                snapshot = master.load(origin)
                self.assertEqual(snapshot.source, deckdata.API)
                self.assertEqual(snapshot.version, origin["master_version"])
                self.assertEqual(snapshot.identity, identity)
                self.assertEqual(json.loads(encode(identity)), dict(
                    region=region, metadata_region=origin["metadata_region"], version=snapshot.version,
                    resource_version=origin["resource_version"], resource_hash=origin["resource_hash"],
                    files=self.regions[origin["metadata_region"]]["files"]))
                self.assertEqual(snapshot.tables, {name: [{"_id": 1, "region": region}] for name in TABLES})
                self.assertEqual(snapshot.shas, {name: digest(name.encode()) for name in TABLES})
        self.assertIsNone(master.verify())

    def test_github_masterdata_checkout_is_a_verified_local_mirror(self):
        origins = [self.tw, *(self.mirror(region, region) for region in ("en", "kr", "jp"))]
        checkout = self.root / "masterdata-checkout"
        checkout.mkdir()
        version_regions = {}
        for origin in origins:
            region, slug = origin["region"], origin["metadata_region"]
            source = self.root / region / "master"
            target = checkout / slug
            target.mkdir()
            for name in self.regions[slug]["files"]:
                shutil.copyfile(source / name, target / name)
            version_regions[slug] = dict(self.regions[slug]["entry"], data_path=slug, snapshot_path=slug)
        (checkout / "current_version.json").write_bytes(encode(dict(schema_version=1, regions=version_regions)))

        master = MasterData(checkout)
        for origin in origins:
            with self.subTest(region=origin["region"]):
                snapshot = master.load(origin)
                self.assertEqual(snapshot.version, origin["master_version"])
                self.assertEqual(set(snapshot.tables), set(TABLES))
        self.assertIsNone(master.verify())

    def test_https_requests_are_bounded_scoped_and_shared_between_locales(self):
        self.item["files"]["https://private.invalid/Secret.json"] = "0" * 64
        self.save()
        requests = []

        def fetch(request, timeout):
            self.assertTrue(0 < timeout <= 60)
            self.assertTrue(request.get_header("User-agent").startswith("MoeNotesAssets/"))
            self.assertTrue(request.full_url.startswith(ROOT + "/"))
            path = request.full_url.removeprefix(ROOT + "/")
            requests.append(path)
            return io.BytesIO((self.root / path).read_bytes())

        with patch("updater.master.build_opener") as opener:
            opener.return_value.open.side_effect = fetch
            master = MasterData(ROOT + "/")
            master.verify()
            opener.assert_not_called()
            identity = master.describe(self.tw)
            self.assertEqual(requests, ["index.json"])
            self.assertNotIn("private", json.dumps(identity))
            first = master.load(dict(self.tw, locale="zh-Hans"))
            self.assertEqual(first.identity, identity)
            self.assertIs(first, master.load(dict(self.tw, locale="zh-Hant")))
            with self.assertRaises(MasterError):
                master.load(dict(self.tw, master_version="different"))
            master.verify()
            self.assertEqual(requests, ["index.json", "tw/master/MasterManifest.json",
                                        *(f"tw/master/{table}.json" for table in TABLES), "index.json"])

    def test_version_or_digest_change_prevents_publication_even_on_describe_only(self):
        self.mirror("kr", "kr")
        (self.directory / "MasterText.json").unlink()
        master = MasterData(self.root)
        identity = master.describe(self.tw)
        self.regions["kr"]["entry"]["version"] = "unused"
        self.item["files"]["Unused.json"] = "1" * 64
        self.save()
        master.verify()
        for target, field, value in (("entry", "version", "new"), ("entry", "resource_version", "new"),
                                     ("files", "MasterText.json", "1" * 64)):
            with self.subTest(field=field):
                old = self.item[target][field]
                self.item[target][field] = value
                self.save()
                with self.assertRaises(MasterError):
                    master.verify()
                self.item[target][field] = old
        self.assertEqual(identity["files"]["MasterText.json"], self.item["files"]["MasterText.json"])

    def test_jp_resource_republication_at_same_version(self):
        jp = self.mirror("jp", "jp")
        master = MasterData(self.root)
        master.load(jp)
        for new_hash in (None, "0" * 32, "bad"):
            with self.subTest(new_hash=new_hash), self.assertRaises(MasterError):
                master.load(dict(jp, resource_hash=new_hash))
        self.regions["jp"]["entry"]["resource_hash"] = "0" * 32
        self.save()
        with self.assertRaises(MasterError):
            master.verify()
        self.regions["jp"]["entry"].pop("resource_hash")
        self.save()
        with self.assertRaises(MasterError):
            MasterData(self.root).describe(dict(jp, resource_hash=None))

    def test_invalid_origins_paths_and_hashes(self):
        for change in (dict(region="jp"), dict(region="../tw"), dict(metadata_region="tw"), dict(master_version=None),
                       dict(master_version="other"), dict(resource_version="other")):
            with self.subTest(change=change), self.assertRaises(MasterError):
                MasterData(self.root).describe(dict(self.tw, **change))
        for path in ("/master/", "/kr/master/", "/tw/../master/", "https://private.invalid/tw/master/"):
            with self.subTest(path=path), self.assertRaises(MasterError):
                self.item["path"] = path
                self.save()
                MasterData(self.root).describe(self.tw)
        self.item["path"] = "/tw/master/"
        self.item["entry"]["manifest_sha256"] = "1" * 64
        self.save()
        with self.assertRaises(MasterError):
            MasterData(self.root).describe(self.tw)
        self.item["entry"]["manifest_sha256"] = self.item["files"]["MasterManifest.json"]
        for invalid in (None, "bad", "G" * 64):
            with self.subTest(invalid=invalid), self.assertRaises(MasterError):
                self.item["files"]["MasterText.json"] = invalid
                self.save()
                MasterData(self.root).describe(self.tw)
        self.item["files"].pop("MasterText.json")
        self.save()
        with self.assertRaises(MasterError):
            MasterData(self.root).describe(self.tw)

    def test_missing_or_malformed_index(self):
        self.index.unlink()
        master = MasterData(self.root)
        with self.assertRaises(MasterError):
            master.describe(self.tw)
        for data in (b"not json", b"[]", b'{"regions":{},"regions":{}}', encode(dict(schema_version=1, regions={})),
                     encode(dict(schema_version=True, regions=self.regions)), encode(dict(schema_version=2, regions=self.regions))):
            with self.subTest(data=data[:20]), self.assertRaises(MasterError):
                self.index.write_bytes(data)
                MasterData(self.root).describe(self.tw)

    def test_changed_or_missing_file_is_not_cached(self):
        master = MasterData(self.root)
        master.describe(self.tw)
        for name in ("MasterManifest.json", "MasterText.json"):
            path = self.directory / name
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            with self.subTest(name=name), self.assertRaises(MasterError):
                master.load(self.tw)
            path.unlink()
            with self.assertRaises(MasterError):
                master.load(self.tw)
            path.write_bytes(data)
        self.assertEqual(master.load(self.tw).version, self.tw["master_version"])

    def test_malformed_manifest_or_decoded_rows_with_matching_index_hashes(self):
        name = "MasterManifest.json"
        data = (self.directory / name).read_bytes()
        manifest = json.loads(data)
        files = manifest["files"]
        for bad in (dict(version="wrong"), dict(files=files[1:]), dict(files=files + [files[0]]),
                    dict(files=[dict(files[0], hash="bad"), *files[1:]])):
            with self.subTest(field=next(iter(bad))), self.assertRaises(MasterError):
                self.replace(name, encode({**manifest, **bad}))
                MasterData(self.root).load(self.tw)
        self.replace(name, data)
        for raw in (b"private", b"{}", b'{"_allData":[1]}'):
            self.replace("MasterText.json", raw)
            with self.subTest(raw=raw), self.assertRaises(MasterError) as caught:
                MasterData(self.root).load(self.tw)
            self.assertNotIn("private", str(caught.exception))

    def test_https_does_not_follow_redirects(self):
        response = io.BytesIO()
        response.code = 302
        response.msg = "Found"
        response.info = lambda: {"location": "https://private.invalid/other"}
        with patch("urllib.request.HTTPSHandler.https_open", return_value=response) as send:
            with self.assertRaises(MasterError) as caught:
                MasterData(ROOT).describe(self.tw)
            send.assert_called_once()
            self.assertNotIn("private", str(caught.exception))

    def test_read_limits_and_errors_do_not_disclose_roots(self):
        for root in (None, "", "http://private.invalid", "https://user:private@mirror.invalid", ROOT + "?key=private"):
            with self.subTest(root=root), self.assertRaises(MasterError) as caught:
                MasterData(root)
            self.assertNotIn("private", str(caught.exception))
        with patch("updater.master.build_opener") as opener:
            opener.return_value.open.side_effect = URLError("private")
            with self.assertRaises(MasterError) as caught:
                MasterData(ROOT + "/private").load(self.tw)
            self.assertNotIn("private", str(caught.exception))
        for limit in ("DOCUMENT_LIMIT", "TABLE_LIMIT", "BATCH_LIMIT"):
            with self.subTest(limit=limit), patch(f"updater.master.{limit}", 8), self.assertRaises(MasterError):
                MasterData(self.root).load(self.tw)
