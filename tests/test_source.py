import io
import json
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from updater.source import AssetSource, SourceError


class DelayedStdout:
    def __init__(self, delay, line):
        self.delay = delay
        self.line = line

    def __iter__(self):
        threading.Event().wait(self.delay)
        yield self.line


class Process:
    def __init__(self, stdout):
        self.stdin = io.StringIO()
        self.stdout = stdout


class AssetSourceDiagnosticsTests(unittest.TestCase):
    def test_plan_uses_json_stdout_and_reports_only_sanitized_stderr(self):
        process = Process(io.StringIO(json.dumps({"items": [{"key": "Text/a"}]}) + "\n"))
        source = AssetSource(process)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stdout(stdout), redirect_stderr(stderr):
            result = source.plan_assets("tw", "en", "text", "Text/", ["Text/a?token=secret"])

        self.assertEqual(result["items"][0]["key"], "Text/a")
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("source.plan.start", stderr.getvalue())
        self.assertIn("source.plan.done", stderr.getvalue())
        self.assertNotIn("secret", stderr.getvalue())

    def test_waiting_request_emits_heartbeat_with_resource_context(self):
        process = Process(DelayedStdout(0.04, json.dumps({"files": []}) + "\n"))
        source = AssetSource(process)
        stderr = io.StringIO()
        with (patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}),
              patch("updater.source.REQUEST_HEARTBEAT_SECS", 0.005),
              patch("updater.source.SLOW_REQUEST_MS", 1),
              redirect_stderr(stderr)):
            source.extract("Cri/Sound/sheet")

        self.assertIn("source.request.wait", stderr.getvalue())
        self.assertIn("key=Cri/Sound/sheet", stderr.getvalue())
        self.assertIn("source.request.slow", stderr.getvalue())

    def test_source_failure_logs_exception_type_not_message(self):
        process = Process(io.StringIO(json.dumps({"error": "private upstream response"}) + "\n"))
        source = AssetSource(process)
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(stderr):
            with self.assertRaises(SourceError):
                source.plan_scores("tw", "zh-Hans")

        self.assertIn("source.request.failed", stderr.getvalue())
        self.assertIn("error_type=SourceError", stderr.getvalue())
        self.assertNotIn("private upstream response", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
