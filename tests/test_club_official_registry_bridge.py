"""Offline registry bridge tests: no live network or production changes."""
import unittest
from hybrid_engine.club_official_registry_bridge import (
    official_club_hosts,validate_registered_club_evidence)

class ClubRegistryBridgeTests(unittest.TestCase):
    def test_all_82_resolve(self):
        from hybrid_engine.official_all_82_club_batch import load_all_82
        clubs=load_all_82()
        self.assertEqual(len(clubs),82)
        for club in clubs:
            resolved,hosts=official_club_hosts(club["club_key"])
            self.assertEqual(resolved["club_key"],club["club_key"])
            self.assertTrue(hosts)
    def test_unknown_club_rejected(self):
        with self.assertRaisesRegex(ValueError,"CLUB_NOT_IN_82_REGISTRY"):
            official_club_hosts("invented_club")
    def test_wrong_league_rejected(self):
        row=dict(club_key="nba_denver_nuggets",league="EuroCup",
                 team_name="Denver Nuggets")
        with self.assertRaisesRegex(ValueError,"CLUB_LEAGUE_MISMATCH"):
            validate_registered_club_evidence(row,fixture_start_utc=300,
                                               observed_at_utc=200)
    def test_wrong_team_rejected(self):
        row=dict(club_key="nba_denver_nuggets",league="NBA",
                 team_name="Wrong team")
        with self.assertRaisesRegex(ValueError,"CLUB_TEAM_NAME_MISMATCH"):
            validate_registered_club_evidence(row,fixture_start_utc=300,
                                               observed_at_utc=200)
    def test_nba_native_team_id_rejected(self):
        row=dict(club_key="nba_denver_nuggets",league="NBA",
                 team_name="Denver Nuggets",team_id="wrong")
        with self.assertRaisesRegex(ValueError,"CLUB_NATIVE_TEAM_ID_MISMATCH"):
            validate_registered_club_evidence(row,fixture_start_utc=300,
                                               observed_at_utc=200)

    def test_unverified_club_identity_refused(self):
        from hybrid_engine.official_all_82_club_batch import load_all_82
        from hybrid_engine.official_club_coverage import load_coverage
        known={x["club_key"] for x in load_coverage()["teams"]
               if x["native_team_id"] is not None}
        club=next(x for x in load_all_82() if x["club_key"] not in known)
        league={"NBA":"NBA","EUROLEAGUE":"EuroLeague","EUROCUP":"EuroCup"}[club["league"]]
        row=dict(club_key=club["club_key"],league=league,
                 team_name=club["official_team_name"],team_id="unverified")
        with self.assertRaisesRegex(ValueError,"CLUB_NATIVE_TEAM_ID_UNVERIFIED"):
            validate_registered_club_evidence(row,fixture_start_utc=300,
                                               observed_at_utc=200)

if __name__=="__main__":
    unittest.main()
