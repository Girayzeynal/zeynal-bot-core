import unittest

from zeynal_data_agent import FORMAT, build_v341_evidence
from core.team_identity import digest


def _game(cid, start, home, away, home_q, away_q):
    return {
        "canonical_id": cid,
        "start_ts_utc": start,
        "home_team_id": home,
        "away_team_id": away,
        "completed": True,
        "periods": {"home": home_q, "away": away_q},
    }


class V341EvidenceAgentTests(unittest.TestCase):
    def setUp(self):
        self.games = []
        for i in range(10):
            self.games.append(_game(
                f"h{i}", 1000 + i, "H", f"X{i}",
                [25 + i, 24, 26, 25], [20, 21, 22, 23],
            ))
            self.games.append(_game(
                f"a{i}", 1100 + i, f"Y{i}", "A",
                [22, 23, 24, 25], [24 + i, 23, 22, 21],
            ))
        self.fixture = {
            "canonical_id": "target",
            "start_ts_utc": 5000,
            "home_team_id": "H",
            "away_team_id": "A",
            "league": "NBA",
            "season": "2026/2027",
        }

    def build(self, **overrides):
        args = dict(
            fixture=self.fixture,
            games=self.games,
            source_pins=[{
                "provider": "ESPN",
                "document_sha256": "a" * 64,
            }],
            roster_evidence={},
            market_evidence={"status": "VERI_YOK", "quotes": []},
            player_assessment={"eligible": False},
            prediction_generated_at_utc=4000,
        )
        args.update(overrides)
        return build_v341_evidence(**args)

    def test_builds_fixture_bound_quarter_history_without_pbp(self):
        result = self.build()
        self.assertEqual(result["schema"], FORMAT)
        self.assertFalse(result["prematch_pbp_required"])
        self.assertEqual(result["teams"]["home"]["sample_size"], 10)
        self.assertEqual(result["teams"]["home"]["quarter_points_for"]["q1"], 29.5)
        self.assertEqual(result["model_status"], "NOT_READY")
        self.assertIn("home.pace", result["evidence"]["missing_fields"])
        self.assertEqual(result["calibration_status"], "NOT_CALIBRATED")

    def test_input_hash_excludes_generation_clock_and_payload_hash_covers_it(self):
        result = self.build()
        later = self.build(prediction_generated_at_utc=4001)
        self.assertEqual(result["input_sha256"], later["input_sha256"])
        self.assertNotEqual(result["evidence_payload_sha256"], later["evidence_payload_sha256"])

        input_payload = {
            key: value for key, value in result.items()
            if key not in (
                "prediction_generated_at_utc",
                "evidence_input_sha256",
                "input_sha256",
                "evidence_payload_sha256",
            )
        }
        self.assertEqual(digest(input_payload), result["evidence_input_sha256"])
        self.assertEqual(result["input_sha256"], result["evidence_input_sha256"])
        self.assertIsNone(result["model_input_sha256"])
        self.assertEqual(
            result["model_input_status"], "NOT_EXPOSED_BY_EVIDENCE_ADAPTER"
        )

        evidence_payload = dict(result)
        expected_payload_hash = evidence_payload.pop("evidence_payload_sha256")
        self.assertEqual(digest(evidence_payload), expected_payload_hash)

    def test_evidence_clock_is_bound_but_not_claimed_as_model_input(self):
        first = self.build(market_evidence={
            "status": "VERIFIED",
            "quotes": [{"payload": {"price": 2.0, "observed_at_utc": 3900}}],
        })
        later_observation = self.build(market_evidence={
            "status": "VERIFIED",
            "quotes": [{"payload": {"price": 2.0, "observed_at_utc": 3901}}],
        })
        self.assertNotEqual(
            first["evidence_input_sha256"], later_observation["evidence_input_sha256"]
        )
        self.assertIsNone(first["model_input_sha256"])
        self.assertIsNone(later_observation["model_input_sha256"])

    def test_model_input_change_changes_both_hashes(self):
        result = self.build()
        self.games[0]["periods"]["home"][0] += 1
        changed = self.build()
        self.assertNotEqual(changed["input_sha256"], result["input_sha256"])
        self.assertNotEqual(changed["evidence_payload_sha256"], result["evidence_payload_sha256"])

    def test_does_not_invent_advanced_metrics(self):
        result = self.build()
        for side in ("home", "away"):
            self.assertIsNone(result["teams"][side]["pace"])
            self.assertIsNone(result["teams"][side]["offensive_rating"])
            self.assertIsNone(result["teams"][side]["defensive_rating"])

    def test_rejects_source_count_over_cap(self):
        pins = [
            {"provider": f"SOURCE_{i}", "document_sha256": f"{i:064x}"}
            for i in range(17)
        ]
        with self.assertRaisesRegex(ValueError, "V341_EVIDENCE_SOURCE_CAP_EXCEEDED"):
            self.build(source_pins=pins)

    def test_rejects_post_tipoff_generation(self):
        with self.assertRaisesRegex(ValueError, "V341_FIXTURE_IDENTITY_OR_PREMATCH_CLOCK"):
            self.build(prediction_generated_at_utc=5000)


if __name__ == "__main__":
    unittest.main()
