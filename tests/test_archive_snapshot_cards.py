import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone
from types import SimpleNamespace
from hybrid_engine.universal_premium_ui import present
from core.team_identity import digest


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
        self.assertIn("Temel Kontrol %50.0",body)          # Faz 2.3: one line
        self.assertIn("Koparma %20.0",body)
        self.assertIn("Son Top %30.0",body)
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
        self.assertNotIn("Temel Kontrol %",body)

    def test_archive_sha_verifies_only_with_matching_snapshot_and_receipt_marker(self):
        fixture=sample_snapshot()
        timeline=chr(10).join(["Üretim: VERİ YOK","İlk kalıcı arşiv: 2026-12-14 01:00 TSİ","Arşiv SHA-256: "+digest(fixture),"Arşiv commit makbuzu: DOĞRULANDI"])
        cache={}
        present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},cache,1,timeline)
        archive=next(iter(cache.values()))["sections"]["archive"]
        self.assertIn("Değişmez commit makbuzu: DOĞRULANDI",archive)

    def test_archive_seal_fails_closed_when_sha_does_not_match_snapshot(self):
        fixture=sample_snapshot();cache={}
        present({"status":"ANALYSIS_OK","snapshot":fixture},cache,1,"Arşiv SHA-256: "+"b"*64)
        archive=next(iter(cache.values()))["sections"]["archive"]
        self.assertIn("Değişmez commit makbuzu: VERİ YOK",archive)
        self.assertNotIn("Değişmez commit makbuzu: DOĞRULANDI",archive)

    def test_archive_seal_fails_closed_when_receipt_marker_is_missing_even_if_sha_matches(self):
        fixture=sample_snapshot();cache={}
        present({"status":"ANALYSIS_OK","snapshot":fixture},cache,1,"Arşiv SHA-256: "+digest(fixture))
        archive=next(iter(cache.values()))["sections"]["archive"]
        self.assertIn("Değişmez commit makbuzu: VERİ YOK",archive)

    def test_archive_seal_fails_closed_when_receipt_is_missing(self):
        fixture=sample_snapshot();cache={}
        present({"status":"ANALYSIS_OK","snapshot":fixture},cache,1,
            "Arşiv SHA-256: VERİ YOK · commit makbuzu doğrulanmadı")
        archive=next(iter(cache.values()))["sections"]["archive"]
        self.assertIn("Değişmez commit makbuzu: VERİ YOK",archive)

    def test_abstained_archived_snapshot_is_rendered_read_only_without_changing_abstain(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from live_analysis_ledger import LiveAnalysisLedger
        from telegram_delivery import timeline, tsi
        from types import SimpleNamespace
        now=1800000000
        payload=dict(record_type="LIVE_PREMATCH_PREDICTION",evaluation_class="LIVE_RECORDED",
            actual=None,league="NBA",season="2026/2027",fixture_id="five-card-fixture",
            fixture_start_utc=now+3600,home={"provider_id":"home-id","official_name":"Home"},
            away={"provider_id":"away-id","official_name":"Away"},scope="REGULATION_ONLY",
            record_deadline_utc=now+3600,cutoff_utc=now,model_version="V1",model_digest="d"*64,
            prediction={"home":100.0,"away":98.0,"total":198.0,"margin":2.0,
                "quarters":{"home":[25.0]*4,"away":[24.0,24.0,25.0,25.0]},
                "halves":{"home":[50.0,50.0],"away":[48.0,50.0]}},
            input_clocks=[dict(observed_at_utc=now-20,ingested_at_utc=now-10)])
        with TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time",return_value=now):
            ledger=LiveAnalysisLedger(Path(folder)/"ledger.sqlite")
            saved,_=ledger.commit(payload)
            report={"status":"ABSTAIN","snapshot":saved,"archived_snapshot":True,
                "new_record":False,"html":"old fixture gate"}
            times=timeline(report,SimpleNamespace(ledger=ledger),now+1)
            self.assertTrue(times["commit_receipt_verified"])
            timeline_info="\n".join([
                "Üretim: "+tsi(times.get("prediction_generated_at_utc")),
                "İlk kalıcı arşiv: "+tsi(times.get("first_archived_at_utc")),
                "Arşiv SHA-256: "+str(times["snapshot_sha256"]),
                "Arşiv commit makbuzu: DOĞRULANDI"])
            result=present(report,{},1,timeline_info)
        body="\n".join(result["html_parts"])
        self.assertIn("YENİ TAHMİN ÜRETİLMEDİ",body)
        self.assertIn("ARŞİV OKUMASI",body)
        self.assertIn(digest(saved),body)
        self.assertEqual(result["status"],"ABSTAIN")


    def test_cards_one_and_two_show_signal_strength_lowest_variance_and_riskiest_period(self):
        fixture=sample_snapshot()
        profile=fixture["prediction"]["multilayer"]["historical_profile"]
        profile.update(clearest_period="1Q",riskiest_period="3Q",matchup=[
            {"period":"1Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":63.10,"signal_to_noise":0.120},
            {"period":"2Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":51.15,"signal_to_noise":0.059},
            {"period":"3Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":105.42,"signal_to_noise":0.279},
            {"period":"4Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":36.70,"signal_to_noise":0.099},
        ])
        result=present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},{},1)
        body="\\n".join(result["html_parts"])
        expected="En net (S/G): 1Q · En düşük varyans: 4Q · En riskli: 3Q"
        self.assertGreaterEqual(body.count(expected),2)

    def test_period_selector_fails_closed_when_any_quarter_variance_is_missing(self):
        fixture=sample_snapshot()
        profile=fixture["prediction"]["multilayer"]["historical_profile"]
        profile.update(clearest_period="1Q",riskiest_period="3Q",matchup=[
            {"period":"1Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":63.10},
            {"period":"2Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":51.15},
            {"period":"3Q","home_expected":26.0,"away_expected":25.0,"expected_margin":1.0,"margin_variance":105.42},
        ])
        result=present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},{},1)
        body="\\n".join(result["html_parts"])
        self.assertIn("En net (S/G): 1Q · En düşük varyans: VERİ YOK · En riskli: 3Q",body)
        self.assertNotIn("En düşük varyans: 4Q",body)


    def test_card_five_labels_each_pre_signal_with_fixture_team_abbreviation(self):
        fixture=sample_snapshot()
        fixture["roster_evidence"]["pre_signals"]=[
            {"player":"Cade Cunningham","team_abbreviation":"DET","status":"OUT",
             "source_status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"],
             "model_effect_applied":False},
            {"player":"Nolan Traore","team_abbreviation":"BKN","status":"OUT",
             "source_status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"],
             "model_effect_applied":False},
        ]
        result=present({"status":"ANALYSIS_OK","snapshot":fixture,"html":"old"},{},1)
        body="\\n".join(result["html_parts"])
        self.assertIn("Cade Cunningham (DET)",body)
        self.assertIn("Nolan Traore (BKN)",body)
        self.assertIn("model etkisi YOK",body)




class TelegramArchiveLabelIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_analysis_uses_archive_sha_label_expected_by_seal_renderer(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from live_analysis_ledger import LiveAnalysisLedger
        from telegram_delivery import reply_analysis

        now=1800000000
        payload=dict(record_type="LIVE_PREMATCH_PREDICTION",evaluation_class="LIVE_RECORDED",
            actual=None,league="NBA",season="2026/2027",fixture_id="five-card-fixture",
            fixture_start_utc=now+3600,home={"provider_id":"home-id","official_name":"Home"},
            away={"provider_id":"away-id","official_name":"Away"},scope="REGULATION_ONLY",
            record_deadline_utc=now+3600,cutoff_utc=now,model_version="V1",model_digest="d"*64,
            prediction={"home":100.0,"away":98.0,"total":198.0,"margin":2.0,"home_handicap":-2.0,
                "quarters":{"home":[25.0]*4,"away":[24.0,24.0,25.0,25.0]},
                "halves":{"home":[50.0,50.0],"away":[48.0,50.0]}},
            input_clocks=[dict(observed_at_utc=now-20,ingested_at_utc=now-10)])
        with TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time",return_value=now), patch("telegram_delivery.time.time",return_value=now+1):
            ledger=LiveAnalysisLedger(Path(folder)/"ledger.sqlite")
            saved,_=ledger.commit(payload)
            sent=SimpleNamespace(date=datetime.fromtimestamp(now+2,timezone.utc),message_id=7)
            update=SimpleNamespace(update_id=123,effective_chat=SimpleNamespace(id=1),
                message=SimpleNamespace(reply_text=AsyncMock(return_value=sent)))
            context=SimpleNamespace(application=SimpleNamespace(bot_data={"production_premium_ui_enabled":True}))
            report={"status":"ABSTAIN","snapshot":saved,"archived_snapshot":True,
                "new_record":False,"html":"old fixture gate"}
            await reply_analysis(update,context,report,SimpleNamespace(ledger=ledger))
            delivered_text="\n".join(call.args[0] for call in update.message.reply_text.await_args_list)
            self.assertIn("Arşiv SHA-256: "+digest(saved),delivered_text)
            self.assertIn("Arşiv commit makbuzu: DOĞRULANDI",delivered_text)
            self.assertIn("YENİ TAHMİN ÜRETİLMEDİ",delivered_text)
            self.assertIn("ARŞİV OKUMASI",delivered_text)


if __name__=="__main__":
    unittest.main()
