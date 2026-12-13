import unittest

from hybrid_engine.evidence_maturity import market_evidence_state, roster_maturity


class EvidenceMaturityTests(unittest.TestCase):
    def test_early_single_source_is_visible_but_unconfirmed(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 3 * 86400,
            observations=[{"source": "ESPN", "status": "Questionable"}])
        self.assertEqual(result["status"], "ÖN SİNYAL")
        self.assertEqual(result["tier"], "PRE_SIGNAL_EARLY")
        self.assertFalse(result["model_effect_applied"])
        self.assertEqual(result["uncertainty"], "HIGH")

    def test_late_pre_signal_remains_not_confirmed(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 1800,
            observations=[{"source": "ESPN"}])
        self.assertEqual(result["tier"], "PRE_SIGNAL_LATE")
        self.assertEqual(result["status"], "ÖN SİNYAL")

    def test_official_clock_and_observation_are_required_for_confirmed_tier(self):
        yes = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "NBA_OFFICIAL_PDF"}], official_clock_verified=True)
        no = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "NBA_OFFICIAL_PDF"}], official_clock_verified=False)
        self.assertEqual(yes["tier"], "CONFIRMED_EVIDENCE")
        self.assertEqual(no["tier"], "PRE_SIGNAL_EARLY")

    def test_conflict_dominates_and_never_applies_effect(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "ESPN"}], conflict=True)
        self.assertEqual(result["status"], "ÇELİŞKİ")
        self.assertFalse(result["model_effect_applied"])

    def test_no_data_is_not_full_roster(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400, observations=[])
        self.assertEqual(result["status"], "VERİ YOK")
        self.assertEqual(result["uncertainty"], "HIGH")

    def test_market_requires_admitted_exact_quote(self):
        missing = market_evidence_state(quotes=[], provider_statuses=["EMPTY_PROVIDER_EVENT_LIST"])
        verified = market_evidence_state(quotes=[{"fixture_id": "exact"}])
        conflict = market_evidence_state(quotes=[], fixture_conflict=True)
        self.assertEqual(missing["status"], "VERİ YOK")
        self.assertEqual(verified["status"], "DOĞRULANMIŞ TEKLİF")
        self.assertEqual(conflict["status"], "ÇELİŞKİ")
        self.assertTrue(missing["fail_closed"])
        self.assertFalse(missing["invented_probability"])


if __name__ == "__main__":
    unittest.main()
