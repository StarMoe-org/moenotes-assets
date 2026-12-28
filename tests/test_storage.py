import io
import multiprocessing
import os
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import patch

from updater.storage import Conflict, LocalStore, S3Store

try:
    import boto3
    from botocore.exceptions import ClientError, EndpointConnectionError
    from botocore.response import StreamingBody
    from botocore.stub import Stubber
except ModuleNotFoundError:
    boto3 = None


KEY = "manifests/jp.json"
INVALID_KEYS = ("", "/bad", "bad/", "a//b", "./x", "../x", "a/../b", "a\\b", "C:/file",
                "a:b", "aux.txt", "a./b", "a /b", " a/b", "a /../b", "a\0b", ".storage.lock", ".STORAGE.LOCK", "a/%2e%2e/b")


def _compete(root, start, data, expected):
    store = LocalStore(root)
    start.wait(timeout=15)
    try:
        store.write(KEY, data, expected)
    except Conflict:
        return None
    return data


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "objects"
        self.store = LocalStore(self.root)

    def test_conditions(self):
        self.assertIsNone(self.store.read(KEY))
        with self.assertRaises(Conflict):
            self.store.write(KEY, b"bad", "missing")
        self.store.write(KEY, b"")
        data, tag = self.store.read(KEY)
        self.assertEqual(data, b"")
        with self.assertRaises(Conflict):
            self.store.write(KEY, b"bad")
        self.store.write(KEY, b"new", tag)
        with self.assertRaises(Conflict):
            self.store.write(KEY, b"stale", tag)
        self.assertEqual(self.store.read(KEY)[0], b"new")

    def test_competing_creates_and_updates_have_one_winner(self):
        ctx = multiprocessing.get_context("spawn")
        with ctx.Manager() as manager, ProcessPoolExecutor(2, mp_context=ctx) as pool:
            expected = None
            for pair in ((b"a", b"b"), (b"c", b"d")):
                start = manager.Barrier(2)
                jobs = [pool.submit(_compete, self.root, start, data, expected) for data in pair]
                results = [job.result(timeout=25) for job in jobs]
                data, expected = self.store.read(KEY)
                self.assertIn(data, pair)
                self.assertCountEqual(results, [data, None])

    def test_failed_commit_keeps_previous_data_and_removes_temp_file(self):
        self.store.write(KEY, b"before")
        original = self.store.read(KEY)
        with patch("updater.storage.os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.store.write(KEY, b"after", original[1])
        self.assertEqual(self.store.read(KEY), original)
        self.assertEqual(list((self.root / KEY).parent.iterdir()), [self.root / KEY])

    @unittest.skipIf(os.name == "nt", "POSIX file mode")
    def test_write_sets_world_readable_file_mode(self):
        self.store.write(KEY, b"data")
        self.assertEqual((self.root / KEY).stat().st_mode & 0o777, 0o644)
        self.store.write(KEY, b"updated")
        self.assertEqual((self.root / KEY).stat().st_mode & 0o777, 0o644)

    def test_no_links(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        target = outside / "data"
        target.write_bytes(b"unchanged")
        try:
            (self.root / "dir").symlink_to(outside, target_is_directory=True)
            (self.root / "file").symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        for key in ("dir/sub/data", "file"):
            with self.assertRaises(ValueError):
                self.store.read(key)
            with self.assertRaises(ValueError):
                self.store.write(key, b"bad")
        with self.assertRaises(ValueError):
            LocalStore(self.root / "dir")
        with self.assertRaises(ValueError):
            LocalStore(self.root / "dir" / "sub")
        lock = self.root / ".storage.lock"
        lock.unlink()
        lock.symlink_to(target)
        with self.assertRaises(ValueError):
            self.store.write(KEY, b"bad")
        self.assertFalse((outside / "sub").exists())
        self.assertEqual(target.read_bytes(), b"unchanged")

    def test_invalid_keys_rejected_before_io(self):
        for store in (self.store, S3Store(None, "bucket", "pilot/dev")):
            for key in INVALID_KEYS:
                with self.subTest(key=key, store=type(store).__name__):
                    with self.assertRaises(ValueError):
                        store.read(key)
                    with self.assertRaises(ValueError):
                        store.write(key, b"bad")

    def test_prefix_must_identify_a_pilot_subdirectory(self):
        for prefix in (None, "", "/pilot/dev", "pilot", "pilot/", "pilot//dev", "prod/dev", "pilot/../prod",
                       "pilot/a//", "pilot/.", "pilot/ ", "pilot/%2e%2e", "pilot/a\\b"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                S3Store(None, "bucket", prefix)


@unittest.skipIf(boto3 is None, "S3 tests need boto3")
class S3StoreTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client("s3", region_name="us-east-1", endpoint_url="https://example.invalid",
                                   aws_access_key_id="stub", aws_secret_access_key="stub")
        self.addCleanup(self.client.close)
        self.stub = self.enterContext(Stubber(self.client))
        self.addCleanup(self.stub.assert_no_pending_responses)
        self.store = S3Store(self.client, "bucket", "pilot/eu/test/")
        self.params = {"Bucket": "bucket", "Key": "pilot/eu/test/" + KEY}

    def test_get_put_use_opaque_tags_and_distinct_cache_headers(self):
        stream = io.BytesIO(b"before")
        tag = '"opaque,tag-2"'
        self.stub.add_response("get_object", {"Body": StreamingBody(stream, 6), "ETag": tag}, self.params)
        self.stub.add_response("put_object", {}, {**self.params, "Body": b"new", "IfMatch": tag,
                                                   "CacheControl": "no-cache"})
        self.stub.add_response("put_object", {}, {"Bucket": "bucket", "Key": "pilot/eu/test/store/file",
                                                   "Body": b"data", "IfNoneMatch": "*",
                                                   "CacheControl": "public, max-age=31536000, immutable"})
        self.assertEqual(self.store.read(KEY), (b"before", tag))
        self.assertTrue(stream.closed)
        self.store.write(KEY, b"new", tag)
        self.store.write("store/file", b"data")

    def test_only_missing_objects_are_absent(self):
        for code in ("NoSuchKey", "404"):
            self.stub.add_client_error("get_object", code, http_status_code=404, expected_params=self.params)
            self.assertIsNone(self.store.read(KEY))
        for code, status in (("AccessDenied", 403), ("NoSuchBucket", 404), ("InternalError", 500)):
            self.stub.add_client_error("get_object", code, http_status_code=status, expected_params=self.params)
            with self.assertRaises(ClientError):
                self.store.read(KEY)
        error = EndpointConnectionError(endpoint_url="https://example.invalid")
        with patch.object(self.client, "get_object", side_effect=error), self.assertRaises(EndpointConnectionError):
            self.store.read(KEY)

    def test_write_conflicts_and_permission_errors(self):
        for code, status, exception in (("PreconditionFailed", 412, Conflict),
                                        ("ConditionalRequestConflict", 409, Conflict),
                                        ("AccessDenied", 403, ClientError)):
            self.stub.add_client_error("put_object", code, http_status_code=status,
                                       expected_params={**self.params, "Body": b"new", "IfNoneMatch": "*",
                                                        "CacheControl": "no-cache"})
            with self.assertRaises(exception):
                self.store.write(KEY, b"new")
        self.stub.add_client_error(
            "put_object", "NoSuchKey", http_status_code=404,
            expected_params={**self.params, "Body": b"new", "IfMatch": '"old"', "CacheControl": "no-cache"},
        )
        with self.assertRaises(Conflict):
            self.store.write(KEY, b"new", '"old"')
        for tag in ("", "*", '"one","two"'):
            with self.assertRaises(ValueError):
                self.store.write(KEY, b"bad", tag)
