"""Fail-closed evidence diagnostics must expose bounded codes only."""
from unittest import TestCase

from verified_analysis import _diagnostic_error_code


class VerifiedEvidenceDiagnosticTests(TestCase):
    def test_preserves_machine_readable_value_error_code(self):
        self.assertEqual(
            _diagnostic_error_code(ValueError("ROTATION_HISTORY_FIXTURE_CONFLICT")),
            "ROTATION_HISTORY_FIXTURE_CONFLICT",
        )

    def test_hides_unstructured_exception_messages(self):
        self.assertEqual(
            _diagnostic_error_code(RuntimeError("secret URL and response body")),
            "RUNTIMEERROR",
        )
        self.assertEqual(
            _diagnostic_error_code(ValueError("provider returned private payload")),
            "VALUEERROR",
        )

    def test_does_not_accept_non_value_error_as_machine_code(self):
        self.assertEqual(_diagnostic_error_code(KeyError("player_id")), "KEYERROR")
