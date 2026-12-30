import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from updater.diagnostics import emit, summarize_suppression


class DiagnosticsTests(unittest.TestCase):
    def test_logs_only_allowlisted_fields_to_stderr_and_sanitizes_lines(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stdout(stdout), redirect_stderr(stderr):
            emit("source.request.failed", action="extract", scope="scores", region="tw", locale="zh-Hans",
                 key="Live/MusicScore/one\nforged=true", error_type="HttpRequestException",
                 token="private-token", url="https://private.invalid/secret")

        output = stderr.getvalue()
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("action=extract", output)
        self.assertIn("key=[redacted]", output)
        self.assertIn("error_type=HttpRequestException", output)
        self.assertNotIn("private-token", output)
        self.assertNotIn("private.invalid", output)
        self.assertEqual(output.count("\n"), 1)

    def test_invalid_event_name_is_not_interpreted_as_a_log_line(self):
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(stderr):
            emit("failed\nforged=true", pipeline="scores")
        self.assertEqual(stderr.getvalue(), "[updater] invalid-event pipeline=scores\n")

    def test_batch_start_pending_field_is_allowlisted_and_unknown_fields_are_dropped(self):
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(stderr):
            emit("batch.start", pipeline="assets", count=2, current=1, pending=2, total=3, secret="dropped")
        self.assertEqual(stderr.getvalue(),
                         "[updater] batch.start pipeline=assets count=2 current=1 pending=2 total=3\n")

    def test_diagnostics_are_quiet_without_explicit_opt_in(self):
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": ""}), redirect_stderr(stderr):
            emit("pipeline.start", pipeline="scores")
        self.assertEqual(stderr.getvalue(), "")

    def test_repeated_resource_failures_are_sampled_and_summarized(self):
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(io.StringIO()):
            summarize_suppression()
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(stderr):
            for index in range(10):
                emit("item.failed", pipeline="jackets", stage="extract", language="en-us",
                     region="en", locale="en", converter="image", key=f"Image/Jacket/{index}",
                     error_type="InvalidDataException")
                emit("progress", pipeline="jackets", stage="items", current=index + 1, total=10,
                     failures=index + 1)
            summarize_suppression()
        output = stderr.getvalue()
        self.assertEqual(sum(line.startswith("[updater] item.failed ") for line in output.splitlines()), 5)
        self.assertIn("item.failed.summary", output)
        self.assertIn("suppressed=5", output)
        self.assertEqual(sum(line.startswith("[updater] progress ") for line in output.splitlines()), 10)

    def test_source_failure_flood_is_sampled_by_scope(self):
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(io.StringIO()):
            summarize_suppression()
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": "1"}), redirect_stderr(stderr):
            for _ in range(25):
                emit("source.request.failed", action="extract", scope="jackets", region="en",
                     locale="en", key="Image/Jacket/small/a", error_type="SourceError")
            summarize_suppression()
        lines = stderr.getvalue().splitlines()
        self.assertEqual(sum(line.startswith("[updater] source.request.failed ") for line in lines), 5)
        self.assertIn("source.request.failed.summary", stderr.getvalue())
        self.assertIn("suppressed=20", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
