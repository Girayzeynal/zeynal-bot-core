"""No network, no forecast mutation, no invented identities."""
import unittest

from hybrid_engine.club_official_shadow_screen import screen_registered_club_article


class ClubShadowScreenTests(unittest.TestCase):
    def setUp(self):
        self.article = dict(club_key="eurocup_tofas", league="EUROCUP",
                            source_url="https://tofasspor.com/haberler",
                            status="OFFICIAL_ARTICLE_OBSERVED_NOT_ROSTER_VERIFIED")

    def test_no_evidence_abstains_without_model_input(self):
        result = screen_registered_club_article(self.article)
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertFalse(result["preforecast_captured"])
        self.assertFalse(result["model_input"])
        self.assertFalse(result["production_changed"])
        self.assertFalse(result["verified_live_player_feed"])

    def test_invalid_source_never_claims_preforecast_capture(self):
        result = screen_registered_club_article(self.article, frozen={
            "league": "EUROCUP", "season": "2026/2027",
            "fixture_id": "example-fixture", "fixture_start_utc": 3000,
            "prediction_generated_at_utc": 1000, "created_at_utc": 1000,
            "snapshot_sha256": "a"*64,
            "home": {"provider_id": "example-home"},
            "away": {"provider_id": "example-away"},
        }, captured={
            "format": "OFFICIAL_CLUB_CAPTURE_RECEIPT_V1",
            "observed_at_utc": 900, "captured_at_utc": 950,
            "club_key": self.article["club_key"],
            "source_url": self.article["source_url"],
            "body_sha256": "b"*64, "receipt_sha256": "c"*64,
        })
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertFalse(result["preforecast_captured"])

    def test_wrong_host_rejected(self):
        with self.assertRaisesRegex(ValueError, "CLUB_ARTICLE_HOST_NOT_REGISTERED"):
            screen_registered_club_article({**self.article, "source_url": "https://example.org/"})

    def test_wrong_league_rejected(self):
        with self.assertRaisesRegex(ValueError, "CLUB_ARTICLE_LEAGUE_MISMATCH"):
            screen_registered_club_article({**self.article, "league": "NBA"})

    def test_missing_club_rejected(self):
        with self.assertRaisesRegex(ValueError, "CLUB_NOT_IN_82_REGISTRY"):
            screen_registered_club_article({**self.article, "club_key": "unknown"})

    def test_query_url_rejected(self):
        with self.assertRaisesRegex(ValueError, "CLUB_ARTICLE_URL_REFUSED"):
            screen_registered_club_article({**self.article, "source_url": "https://tofasspor.com/haberler?q=x"})


    def test_fabricated_binding_cannot_promote_to_model(self):
        binding=dict(fixture_id="fabricated-fixture",league="EUROCUP",
                     provider_team_id="fabricated-team",
                     provider_player_id="fabricated-player",
                     player_name_text="Fabricated Player",
                     identity_evidence_sha256="a"*64)
        result=screen_registered_club_article(self.article,binding=binding)
        self.assertEqual(result["status"],"ABSTAIN")
        self.assertFalse(result["human_shadow_review_eligible"])
        self.assertFalse(result["model_input"])
        self.assertFalse(result["production_changed"])

    def test_userinfo_url_rejected(self):
        with self.assertRaisesRegex(ValueError,"CLUB_ARTICLE_URL_REFUSED"):
            screen_registered_club_article({**self.article,
                "source_url":"https://attacker@tofasspor.com/haberler"})


    def test_all_unverified_club_urls_refused(self):
        from hybrid_engine.official_all_82_club_batch import load_all_82
        from hybrid_engine.official_club_coverage import load_coverage
        coverage={x["club_key"]:x for x in load_coverage()["teams"]}
        pending=[x for x in load_all_82()
                 if coverage[x["club_key"]]["status"]=="OFFICIAL_NEWS_URL_NOT_VERIFIED"]
        self.assertEqual(len(pending),76)
        for club in pending:
            with self.subTest(club=club["club_key"]):
                article=dict(club_key=club["club_key"],league=club["league"],
                             source_url=club["official_news_entry_url"])
                with self.assertRaisesRegex(ValueError,"CLUB_NEWS_SOURCE_NOT_VERIFIED"):
                    screen_registered_club_article(article)

if __name__ == "__main__":
    unittest.main()
