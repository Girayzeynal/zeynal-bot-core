import unittest

from hybrid_engine.evidence_maturity import market_evidence_state, roster_maturity


class EvidenceMaturityTests(unittest.TestCase):
    def test_early_single_source_is_visible_but_unconfirmed(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 3 * 86400,
            observations=[{"source": "ESPN", "status": "Questionable"}])
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["tier"], "PRE_SIGNAL_EARLY")
        self.assertFalse(result["model_effect_applied"])
        self.assertEqual(result["uncertainty"], "HIGH")

    def test_late_pre_signal_remains_not_confirmed(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 1800,
            observations=[{"source": "ESPN"}])
        self.assertEqual(result["tier"], "PRE_SIGNAL_LATE")
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")

    def test_official_clock_and_observation_are_required_for_confirmed_tier(self):
        yes = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "NBA_OFFICIAL_PDF"}], official_clock_verified=True)
        no = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "NBA_OFFICIAL_PDF"}], official_clock_verified=False)
        self.assertEqual(yes["tier"], "PRE_SIGNAL_EARLY")
        self.assertEqual(no["tier"], "PRE_SIGNAL_EARLY")

    def test_roster_requires_same_player_two_source_consensus_and_official_clock(self):
        rows = [
            {"fixture_id":"f1","team_id":"h","player_id":"p1","status":"OUT","source":"ESPN"},
            {"fixture_id":"f1","team_id":"h","player_id":"p1","status":"OUT","source":"NBA_OFFICIAL_PDF"},
        ]
        verified = roster_maturity(now_utc=1000, tipoff_utc=100000,
            observations=rows, official_clock_verified=True, consensus_status="CONSENSUS")
        no_clock = roster_maturity(now_utc=1000, tipoff_utc=100000,
            observations=rows, official_clock_verified=False, consensus_status="CONSENSUS")
        self.assertEqual(verified["status"], "ÇOKLU KAYNAK DOĞRULANDI")
        self.assertEqual(verified["tier"], "CONFIRMED_EVIDENCE")
        self.assertEqual(no_clock["tier"], "PRE_SIGNAL_EARLY")

    def test_conflict_dominates_and_never_applies_effect(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400,
            observations=[{"source": "ESPN"}], conflict=True)
        self.assertEqual(result["status"], "ÇELİŞKİ")
        self.assertFalse(result["model_effect_applied"])

    def test_no_data_is_not_full_roster(self):
        result = roster_maturity(now_utc=1000, tipoff_utc=1000 + 86400, observations=[])
        self.assertEqual(result["status"], "VERİ YOK")
        self.assertEqual(result["uncertainty"], "HIGH")

    def test_single_provider_many_books_is_still_single_source(self):
        quotes = [
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "TOTAL", "line": 213.5}},
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "HOME_HANDICAP", "line": -8.5}},
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "TOTAL", "line": 214.5}},
        ]
        result = market_evidence_state(quotes=quotes)
        self.assertEqual(result["status"], "TEK KAYNAK")
        self.assertEqual(result["provider_count"], 1)
        self.assertEqual(result["full_game_total_and_home_handicap"], "TEK KAYNAK")
        self.assertEqual(result["full_game_pair_providers"], ["THE_ODDS_API"])

    def test_two_independent_providers_cover_both_full_game_markets(self):
        quotes = [
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "TOTAL", "line": 213.5}},
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "HOME_HANDICAP", "line": -8.5}},
            {"payload": {"source_provider": "IDDAA", "period": "FULL",
                         "market": "TOTAL", "line": 214.5}},
            {"payload": {"source_provider": "IDDAA", "period": "FULL",
                         "market": "HOME_HANDICAP", "line": -7.5}},
        ]
        result = market_evidence_state(quotes=quotes)
        self.assertEqual(result["status"], "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK")
        self.assertEqual(result["provider_count"], 2)
        self.assertEqual(result["full_game_total_and_home_handicap"], "ÇOKLU KAYNAK KAPSAMI")
        self.assertEqual(result["full_game_pair_provider_count"], 2)

    def test_exact_same_market_line_from_two_providers_is_verified(self):
        quotes = [
            {"payload": {"fixture_id": "f1", "source_provider": "THE_ODDS_API",
                         "period": "FULL", "market": "TOTAL", "line": 220.5}},
            {"payload": {"fixture_id": "f1", "source_provider": "IDDAA",
                         "period": "FULL", "market": "TOTAL", "line": 220.5}},
        ]
        result = market_evidence_state(quotes=quotes)
        self.assertEqual(result["status"], "ÇOKLU KAYNAK DOĞRULANDI")
        self.assertEqual(result["code"], "VERIFIED_MULTI_SOURCE_LINE")

    def test_missing_one_side_does_not_claim_joint_full_game_coverage(self):
        quotes = [
            {"payload": {"source_provider": "THE_ODDS_API", "period": "FULL",
                         "market": "TOTAL", "line": 213.5}},
            {"payload": {"source_provider": "IDDAA", "period": "FULL",
                         "market": "HOME_HANDICAP", "line": -7.5}},
        ]
        result = market_evidence_state(quotes=quotes)
        self.assertEqual(result["status"], "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK")
        self.assertEqual(result["full_game_pair_provider_count"], 0)
        self.assertEqual(result["full_game_total_and_home_handicap"], "VERİ YOK")

    def test_conflict_and_missing_remain_fail_closed(self):
        missing = market_evidence_state(quotes=[], provider_statuses=["EMPTY_PROVIDER_EVENT_LIST"])
        conflict = market_evidence_state(quotes=[], fixture_conflict=True)
        self.assertEqual(missing["status"], "VERİ YOK")
        self.assertEqual(conflict["status"], "ÇELİŞKİ")
        self.assertTrue(missing["fail_closed"])
        self.assertFalse(missing["invented_probability"])
        self.assertFalse(missing["invented_line"])


if __name__ == "__main__":
    unittest.main()
