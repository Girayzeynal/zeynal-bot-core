import unittest
from hybrid_engine.universal_premium_ui import present


def sample_snapshot():
    return {
        "league":"NBA","fixture_id":"five-card-fixture","created_at_utc":1800000000,
        "fixture_start_utc":1800003600,"model_version":"V1","model_digest":"d"*64,
        "provider":"ESPN","home":{"official_name":"Home","provider_id":"home-id"},
        "away":{"official_name":"Away","provider_id":"away-id"},"market_snapshot":[],
        "calibration_status":"NOT_CALIBRATED",
        "player_input_assessment":{"eligible":False,"status":"UNVERIFIED_NO_PLAYER_INPUTS"},
        "roster_evidence":{"records":[],"pre_signals":[]},
        "evidence_diagnostics":{"sources":{"status":"VERIFIED_PARTIAL","source_count":3,"sources":["ESPN"]},
            "market":{"source_summary":{"sources":[]}}},
        "prediction":{
            "home":100.0,"away":98.0,"total":198.0,"margin":2.0,
            "quarters":{"home":[25.0,25.0,25.0,25.0],"away":[24.0,24.0,25.0,25.0]},
            "halves":{"home":[50.0,50.0],"away":[49.0,50.0]},
            "simulation":{"simulations":10000,"total_quantiles":{"p05":180.0,"p25":190.0,"p50":198.0,"p75":205.0,"p95":215.0}},
            "multilayer":{
                "historical_profile":{"clearest_period":"1Q","riskiest_period":"4Q"},
                "covariance_simulation":{"simulations":10000,"scenario_counts":{"TEMEL_KONTROL":5000,"KOPARMA":2000,"DIRENIS_SON_TOP":3000}},
                "injury_rotation":{
                    "home":{"status":"UNVERIFIED_NO_PLAYER_INPUTS","raw_quarters":[25.0]*4,"adjusted_quarters":[25.0]*4},
                    "away":{"status":"UNVERIFIED_NO_PLAYER_INPUTS","raw_quarters":[24.0,24.0,25.0,25.0],"adjusted_quarters":[24.0,24.0,25.0,25.0]}},
                "market_decision":{"market_verified":False,"decision":"LEAN — PLAY DEĞİL"}
            }
        }
    }


class FiveCardSummaryTests(unittest.TestCase):
    def test_five_cards_show_recorded_scenario_percentages_and_fail_closed_market(self):
        fixture=sample_snapshot()
        result=present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},{},1)
        body="\n".join(result["html_parts"])
        for label in ("1/5 ·","2/5 ·","3/5 ·","4/5 ·","5/5 ·"):
            self.assertIn(label,body)
        self.assertIn("NBA",body)
        self.assertIn("Temel Kontrol: %50.0",body)
        self.assertIn("Koparma: %20.0",body)
        self.assertIn("Son Top: %30.0",body)
        self.assertIn("Piyasa toplam yönü: VERİ YOK",body)
        self.assertIn("Piyasa handikap tarafı: VERİ YOK",body)
        self.assertIn("NOT_CALIBRATED",body)
        self.assertIn("model_input=False",body)
        self.assertIn("SHA-256:",body)

    def test_scenario_percentages_are_not_derived_when_counts_do_not_match_simulation_total(self):
        fixture=sample_snapshot()
        fixture["prediction"]["multilayer"]["covariance_simulation"]["scenario_counts"]["KOPARMA"]=1
        result=present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},{},1)
        body="\n".join(result["html_parts"])
        self.assertIn("Senaryo yüzdeleri: VERİ YOK",body)
        self.assertNotIn("Temel Kontrol: %",body)

    def test_archive_sha_remains_verified_when_another_timeline_field_is_missing(self):
        fixture=sample_snapshot()
        timeline=chr(10).join(["Üretim: VERİ YOK","İlk kalıcı arşiv: 2026-12-14 01:00 TSİ","Arşiv SHA-256: "+"b"*64])
        cache={}
        present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},cache,1,timeline)
        archive=next(iter(cache.values()))["sections"]["archive"]
        self.assertIn("Değişmez commit makbuzu: DOĞRULANDI",archive)

    def test_abstained_archived_snapshot_is_rendered_read_only_without_changing_abstain(self):
        fixture=sample_snapshot()
        result=present({"status":"ABSTAIN","snapshot":fixture,"archived_snapshot":True,
            "new_record":False,"html":"old fixture gate"},{},1,"Arşiv SHA-256: "+"a"*64)
        body="\n".join(result["html_parts"])
        self.assertIn("YENİ TAHMİN ÜRETİLMEDİ",body)
        self.assertIn("ARŞİV OKUMASI",body)
        self.assertIn("a"*64,body)
        self.assertEqual(result["status"],"ABSTAIN")


if __name__=="__main__":
    unittest.main()
