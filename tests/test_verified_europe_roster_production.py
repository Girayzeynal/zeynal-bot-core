""""Production VerifiedAnalyzeService European roster wiring contracts."""
import unittest

from core.team_identity import digest
from verified_analysis import _collect_europe_registered_roster_evidence

NOW=1_800_000_000
CTX={
    "league":"EUROLEAGUE","season":"2026/2027","fixture_id":"E2026_111",
    "fixture_start_utc":NOW+3600,
    "home":{"provider_id":"ZAL","official_name":"Zalgiris Kaunas"},
    "away":{"provider_id":"PAN","official_name":"Panathinaikos AKTOR Athens"},
}


class VerifiedEuropeRosterProductionTests(unittest.TestCase):
    def receipt(self,url,club,name,pid):
        # The official registration payload must match the competition encoded
        # in the requested native endpoint: E2026 for EuroLeague, U2026 for EuroCup.
        season_code=url.split("/seasons/",1)[1].split("/",1)[0]
        document=[{"type":"J","person":{"name":name,"code":pid},
            "club":{"code":club},"season":{"code":season_code}}]
        return {"provider":"EUROLEAGUE_LIVE","source_url":url,"http_status":200,
            "status":"DOCUMENT_RECEIVED","document":document,
            "document_sha256":digest(document),"body_sha256":"a"*64,
            "observed_at_utc":NOW-60,"ingested_at_utc":NOW-30}

    def test_live_analyze_collector_binds_both_official_clubs_and_keeps_model_gate_closed(self):
        calls=[]
        def fetcher(provider,url):
            calls.append((provider,url))
            club=url.split("/clubs/")[1].split("/")[0]
            return self.receipt(url,club,"Player "+club, "ID-"+club)
        result=_collect_europe_registered_roster_evidence(CTX,fetcher,clock=lambda:NOW)
        self.assertEqual([x[0] for x in calls],["EUROLEAGUE_LIVE","EUROLEAGUE_LIVE"])
        self.assertEqual([x[1].rsplit("/",2)[-2] for x in calls],["ZAL","PAN"])
        self.assertEqual(result["status"],"OFFICIAL_SEASON_REGISTRATION_OBSERVED")
        self.assertEqual(result["named_players"],2)
        self.assertEqual({x["team_id"] for x in result["registered_players"]},{"ZAL","PAN"})
        self.assertEqual(result["model_input"],False)
        self.assertEqual(result["player_candidates"],[])
        self.assertEqual(result["records"],[])
        self.assertFalse(result["injury_status_verified"])
        self.assertFalse(result["match_availability_verified"])

    def test_provider_failure_on_one_club_preserves_other_verified_roster(self):
        def fetcher(provider,url):
            if "/clubs/PAN/" in url:
                return {"provider":"EUROLEAGUE_LIVE","source_url":url,
                    "http_status":429,"status":"SOURCE_RATE_LIMITED"}
            club=url.split("/clubs/",1)[1].split("/",1)[0]
            return self.receipt(url,club,"Player "+club,"ID-"+club)
        result=_collect_europe_registered_roster_evidence(CTX,fetcher,clock=lambda:NOW)
        self.assertEqual(result["status"],"PARTIAL_OFFICIAL_SEASON_REGISTRATION")
        self.assertEqual(result["teams"]["home"]["named_players"],1)
        self.assertEqual(result["teams"]["away"]["status"],"SOURCE_RATE_LIMITED")
        self.assertFalse(result["model_input"])

    def test_eurocup_uses_native_u_competition_endpoint(self):
        ctx=dict(CTX,league="EUROCUP")
        calls=[]
        def fetcher(provider,url):
            calls.append(url)
            club=url.split("/clubs/",1)[1].split("/",1)[0]
            return self.receipt(url,club,"Player "+club,"ID-"+club)
        result=_collect_europe_registered_roster_evidence(ctx,fetcher,clock=lambda:NOW)
        self.assertTrue(all("/competitions/U/seasons/U2026/" in url for url in calls))
        self.assertEqual(result["status"],"OFFICIAL_SEASON_REGISTRATION_OBSERVED")

    def test_post_tipoff_never_queries_native_roster(self):
        calls=[]
        result=_collect_europe_registered_roster_evidence(
            dict(CTX,fixture_start_utc=NOW),lambda *args:calls.append(args),
            clock=lambda:NOW)
        self.assertEqual(calls,[])
        self.assertEqual(result["status"],"PREMATCH_CUTOFF_REACHED")
        self.assertEqual(result["source_count"],0)


if __name__=="__main__":
    unittest.main()
