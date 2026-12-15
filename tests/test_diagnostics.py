import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from updater.diagnostics import emit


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

    def test_diagnostics_are_quiet_without_explicit_opt_in(self):
        stderr = io.StringIO()
        with patch.dict("os.environ", {"MOENOTES_UPDATER_DEBUG": ""}), redirect_stderr(stderr):
            emit("pipeline.start", pipeline="scores")
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
