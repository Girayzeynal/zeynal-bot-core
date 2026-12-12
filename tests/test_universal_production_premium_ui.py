import unittest

from hybrid_engine.universal_premium_ui import present


class UniversalProductionPremiumUITests(unittest.TestCase):
    def snapshot(self, league):
        return {
            "league": league,
            "fixture_id": "fixture-1",
            "fixture_start_utc": 1900000000,
            "created_at_utc": 1800000000,
            "prediction_generated_at_utc": 1800000000,
            "model_version": "FAZ13_SCORE_MATCHUP_PERIODS_V1",
            "model_digest": "a" * 64,
            "provider": "VERIFIED_PROVIDER",
            "home": {"official_name": "Home"},
            "away": {"official_name": "Away"},
            "prediction": {
                "home": 88.0, "away": 84.0, "total": 172.0, "margin": 4.0,
                "quarters": {"home": [20, 22, 23, 23], "away": [19, 21, 22, 22]},
                "halves": {"home": [42, 46], "away": [40, 44]},
                "simulation": {"total_quantiles": {"p05": 150.0, "p95": 194.0}},
            },
        }

    def test_all_league_ids_use_same_presentation_contract(self):
        for league in ("NBA", "EUROLEAGUE", "EUROCUP", "FUTURE_LEAGUE"):
            with self.subTest(league=league):
                report = {"status": "ANALYSIS_OK", "snapshot": self.snapshot(league),
                          "html": "original report"}
                cache = {}
                result = present(report, cache, 123, "timeline")
                self.assertEqual(result["presentation_version"],
                                 "UNIVERSAL_V1_V3_PRODUCTION_V1")
                self.assertEqual(len(result["html_parts"]), 1)
                self.assertIn(league, result["html"])
                entry = next(iter(cache.values()))
                self.assertEqual(set(entry["sections"]),
                                 {"period", "ranges", "market", "audit", "roster", "archive"})
                self.assertIn("1. çeyrek", entry["sections"]["period"])
                self.assertIn("P05", entry["sections"]["ranges"])
                self.assertIn("VERİ YOK", entry["sections"]["market"])
                self.assertIn("S1", entry["sections"]["roster"])
                self.assertIn("S2", entry["sections"]["roster"])
                self.assertIn("S0_CAL", entry["sections"]["roster"])
                self.assertIn("VERİ YOK", entry["sections"]["archive"])

    def test_half_rows_are_rebuilt_from_quarters_not_stale_half_fields(self):
        snapshot = self.snapshot("NBA")
        snapshot["prediction"]["halves"] = {
            "home": [999, 1], "away": [999, 1],
        }
        cache = {}
        result = present({"status": "ANALYSIS_OK", "snapshot": snapshot},
                         cache, 123)
        entry = next(iter(cache.values()))
        period = entry["sections"]["period"]
        self.assertIn("İlk yarı: 42.00 – 40.00", period)
        self.assertIn("İkinci yarı: 46.00 – 44.00", period)
        self.assertNotIn("999.00", period)

    def test_abstained_league_gets_status_card_without_fabricated_forecast(self):
        report = {"status": "ABSTAIN", "requested_league": "EUROCUP",
                  "html": "LEAGUE_MODEL_NOT_CONFIGURED"}
        cache = {}
        result = present(report, cache, 123)
        self.assertIn("TAHMİN ÜRETİLMEDİ", result["html"])
        self.assertNotIn("Skor:", result["html"])
        entry = next(iter(cache.values()))
        self.assertIn("S1", entry["sections"]["roster"])
        self.assertIn("S2", entry["sections"]["roster"])
        self.assertIn("S0_CAL", entry["sections"]["roster"])
        self.assertIn("VERİ YOK", entry["sections"]["period"])

    def test_non_analysis_report_is_not_rewritten(self):
        report = {"status": "FAILED", "html": "no forecast"}
        self.assertIs(present(report, {}, 123), report)


if __name__ == "__main__":
    unittest.main()
