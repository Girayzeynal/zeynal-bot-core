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
        self.assertFalse(result["model_input"])
        self.assertFalse(result["production_changed"])
        self.assertFalse(result["verified_live_player_feed"])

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


if __name__ == "__main__":
    unittest.main()
