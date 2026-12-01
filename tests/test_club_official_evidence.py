"""Safety contract tests for club statement observations."""
import unittest
from hybrid_engine.club_official_evidence import validate_club_observation

class ClubEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(league="NBA", team_id="1", fixture_id="game-1",
                        player_id="123", source_url="https://example.org/news/injury",
                        status="OUT", published_at_utc=100, statement="Player ruled out.")
    def check(self, row=None, **kwargs):
        return validate_club_observation(row or self.row, fixture_start_utc=300,
                                         observed_at_utc=200,
                                         official_hosts={"example.org"}, **kwargs)
    def test_research_only(self):
        result=self.check()
        self.assertFalse(result["forecast_eligible"])
        self.assertFalse(result["minutes_eligible"])
        self.assertFalse(result["independent_status_verified"])
    def test_unregistered_host(self):
        with self.assertRaisesRegex(ValueError, "CLUB_SOURCE_NOT_REGISTERED"):
            self.check({**self.row, "source_url":"https://untrusted.example/news"})
    def test_missing_identity(self):
        with self.assertRaisesRegex(ValueError, "CLUB_PLAYER_ID_NOT_VERIFIED"):
            self.check({**self.row, "player_id":None})
    def test_post_tipoff(self):
        with self.assertRaisesRegex(ValueError, "CLUB_EVIDENCE_NOT_PREMATCH"):
            self.check({**self.row, "published_at_utc":301})
    def test_unverified_status(self):
        with self.assertRaisesRegex(ValueError, "CLUB_STATUS_NOT_VERIFIED"):
            self.check({**self.row, "status":"LIKELY_OUT"})
    def test_http_rejected(self):
        with self.assertRaisesRegex(ValueError, "CLUB_SOURCE_NOT_REGISTERED"):
            self.check({**self.row, "source_url":"http://example.org/news"})

if __name__ == "__main__":
    unittest.main()
