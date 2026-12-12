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

    def test_player_evidence_diagnostics_are_presented_by_premium_ui(self):
        from hybrid_engine.universal_premium_ui import present
        snapshot = {
            "league": "NBA", "fixture_id": "fixture", "created_at_utc": 100,
            "fixture_start_utc": 500, "prediction_generated_at_utc": 100,
            "model_version": "V1", "model_digest": "a" * 64, "provider": "ESPN",
            "home": {"official_name": "Home"}, "away": {"official_name": "Away"},
            "prediction": {"home": 100.0, "away": 99.0, "total": 199.0, "margin": 1.0,
                           "quarters": {"home": [25]*4, "away": [24.75]*4},
                           "halves": {"home": [50,50], "away": [49.5,49.5]}},
            "evidence_diagnostics": {
                "roster": {"outcome": "ERROR", "error_code": "ROSTER_TIMEOUT"},
                "rotation": {"outcome": "COMPLETED", "candidates_before": 1, "candidates_after": 0},
                "market": {"outcome": "NO_VERIFIED_QUOTES", "accepted": 0, "rejected": 2},
            },
            "roster_evidence": {"status": "ROSTER_REVIEW_UNAVAILABLE", "records": []},
            "player_input_assessment": {"eligible": False, "signals": {"S1": False, "S2": False}},
        }
        cache = {}
        report = present({"status": "ANALYSIS_OK", "snapshot": snapshot}, cache, 1)
        assert report["presentation_version"].startswith("UNIVERSAL_V1_V3")
        # The detail section is cached for the Telegram roster button.
        entry = next(iter(cache.values()))
        assert "KANIT KABUL/RET TANISI" in entry["sections"]["roster"]
        assert "ROSTER_TIMEOUT" in entry["sections"]["roster"]
