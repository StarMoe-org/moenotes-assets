import unittest

from updater.__main__ import failure_exit_code, failure_message
from updater.master import MasterError
from updater.pipeline import ConflictDuringBuild
from updater.publication import IntegrityError


class UpdaterFailureTests(unittest.TestCase):
    def test_integrity_failure_is_actionable_and_not_retried(self):
        error = IntegrityError("Mismatched score catalog for fixture")
        self.assertEqual(failure_exit_code(error), 2)
        self.assertEqual(failure_message(error), "Updater aborted (IntegrityError): Mismatched score catalog for fixture")

    def test_transient_source_changes_are_retryable(self):
        for error in (MasterError("Master data changed during conversion"),
                      ConflictDuringBuild("Source changed during conversion; run again")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(failure_exit_code(error), 75)
                self.assertIn(str(error), failure_message(error))

    def test_unclassified_failure_does_not_expose_exception_details(self):
        error = RuntimeError("private response body")
        self.assertEqual(failure_exit_code(error), 2)
        self.assertEqual(failure_message(error), "Updater aborted (RuntimeError); verify the current revision before retrying.")


if __name__ == "__main__":
    unittest.main()
