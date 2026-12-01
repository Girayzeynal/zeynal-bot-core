import unittest
from hybrid_engine.club_official_article_bridge import article_evidence_candidates

class ClubArticleBridgeTests(unittest.TestCase):
    def setUp(self):
        self.article=dict(
            club_key="eurocup_tofas",league="EUROCUP",
            status="OFFICIAL_ARTICLE_OBSERVED_NOT_ROSTER_VERIFIED",
            source_url="https://tofasspor.com/haberler",
            player_status_verified=False,model_input=False,
            publication_time_status="NO_VERIFIED_PUBLICATION_TIME",
            published_utc=None,
            injury_absence_claim_candidates=[dict(
                player_name_text="Example Player",
                native_player_id=None,fixture_id=None,
                reported_status="CLUB_STATES_UNAVAILABLE_FOR_THIS_MATCH",
                model_input=False)])
    def test_candidate_not_promoted(self):
        row=article_evidence_candidates(self.article)[0]
        self.assertFalse(row["forecast_eligible"])
        self.assertIsNone(row["native_player_id"])
        self.assertIsNone(row["fixture_id"])
    def test_unknown_club(self):
        with self.assertRaisesRegex(ValueError,"CLUB_NOT_IN_82_REGISTRY"):
            article_evidence_candidates({**self.article,"club_key":"unknown"})
    def test_wrong_league(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_LEAGUE_MISMATCH"):
            article_evidence_candidates({**self.article,"league":"NBA"})
    def test_wrong_host(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_HOST_NOT_REGISTERED"):
            article_evidence_candidates({**self.article,"source_url":"https://example.com"})
    def test_not_observed(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_NOT_OBSERVED"):
            article_evidence_candidates({**self.article,"status":"SOURCE_ACCESS_REFUSED"})
    def test_unsafe_claim(self):
        claims=[{**self.article["injury_absence_claim_candidates"][0],"model_input":True}]
        with self.assertRaisesRegex(ValueError,"CLUB_CLAIM_UNSAFE_PROMOTION"):
            article_evidence_candidates({**self.article,"injury_absence_claim_candidates":claims})

    def test_same_host_userinfo_rejected(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_HOST_NOT_REGISTERED"):
            article_evidence_candidates({**self.article,"source_url":"https://evil@tofasspor.com/haberler"})
    def test_same_host_query_rejected(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_HOST_NOT_REGISTERED"):
            article_evidence_candidates({**self.article,"source_url":"https://tofasspor.com/haberler?redirect=evil"})
    def test_same_host_path_traversal_rejected(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_HOST_NOT_REGISTERED"):
            article_evidence_candidates({**self.article,"source_url":"https://tofasspor.com/../haberler"})

if __name__=="__main__":
    unittest.main()
