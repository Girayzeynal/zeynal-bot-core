import unittest

from hybrid_engine.universal_premium_ui import _sections


class PremiumEvidenceMaturityPresentationTests(unittest.TestCase):
    def _snapshot(self):
        return dict(
            league="NBA", fixture_id="fixture-x", fixture_start_utc=2000,
            created_at_utc=1000, home={"official_name":"Home Team"},
            away={"official_name":"Away Team"}, model_version="V1",
            model_digest="a"*64, provider="ESPN",
            prediction={
                "home":105.0,"away":103.0,"total":208.0,"margin":2.0,
                "quarters":{"home":[26.0,26.0,26.0,27.0],"away":[25.0,26.0,26.0,26.0]},
                "multilayer":{"market_decision":{"market_verified":True,
                    "market_total":207.5,"market_spread":2.0}},
            },
            market_snapshot=[
                {"payload":{"source_provider":"THE_ODDS_API","period":"FULL",
                    "market":"TOTAL","line":207.5}},
                {"payload":{"source_provider":"THE_ODDS_API","period":"FULL",
                    "market":"HOME_HANDICAP","line":-2.0}},
            ],
            roster_evidence={
                "status":"CURRENT_SOURCE_OBSERVATIONS","source_count":1,"records":[],
                "pre_signals":[{"player":"Player One","status":"QUESTIONABLE",
                    "source_status":"ÖN SİNYAL","sources":["ESPN"],"delta_seconds":7200,
                    "model_effect_applied":False}],
            },
            player_input_assessment={"eligible":False,"signals":{"S1":False,"S2":False,"S0_CAL":False}},
            evidence_diagnostics={
                "sources":{"status":"MULTI_SOURCE","source_count":3,"sources":["ESPN","THE_ODDS_API","NBA_OFFICIAL_PDF"]},
                "model_sources":{"status":"SINGLE_SOURCE_UNCONFIRMED","source_count":1,"sources":["ESPN"]},
                "roster":{"outcome":"COMPLETED","evidence_maturity":{
                    "status":"ÖN SİNYAL","tier":"PRE_SIGNAL_LATE","delta_seconds":7200},
                    "official_stage":"INDEX_FETCH","official_code":"ROSTER_INDEX_HTTP_403_ACCESS_DENIED",
                    "official_http_status":403,"official_pdf_clock_verified":False,
                    "candidate_block_reason":"UNVERIFIED_NO_PLAYER_INPUTS"},
                "rotation":{"outcome":"NOT_RUN_NO_CANDIDATES","candidates_before":0,
                    "candidates_after":0,"error_code":"UNVERIFIED_NO_PLAYER_INPUTS"},
                "market":{
                    "stage":"MARKET_QUOTES","status":"VERIFIED_PREMATCH_QUOTES",
                    "accepted":2,"rejected":0,"iddaa_status":"IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE",
                    "source_summary":{"status":"SINGLE_SOURCE_UNCONFIRMED","source_count":1,
                        "sources":["THE_ODDS_API"]},
                    "market_state":{"status":"TEK KAYNAK","provider_count":1,
                        "full_game_total_and_home_handicap":"TEK KAYNAK",
                        "full_game_pair_provider_count":1,"full_game_pair_providers":["THE_ODDS_API"]},
                    "fixture_clock":{"fixture_start_utc":"2000Z","fixture_start_tsi":"2000+03",
                        "fixture_start_et":"2000-05","provider_window_tsi_et":{
                            "commenceTimeFrom":{"utc":"1900Z","tsi":"1900+03","et":"1900-05"},
                            "commenceTimeTo":{"utc":"2100Z","tsi":"2100+03","et":"2100-05"}}},
                },
            },
        )

    def test_single_source_and_joint_full_game_coverage_are_explicit(self):
        sections = _sections(self._snapshot(), "test")
        market = sections["market"]
        self.assertIn("Piyasa: TEK KAYNAK", market)
        self.assertIn("Tam maç toplam + ev handikapı: TEK KAYNAK", market)
        self.assertIn("ortak sağlayıcı 1", market)
        self.assertIn("UTC / TSİ / ET", market)

    def test_early_roster_signal_is_visible_but_not_promoted_to_model_effect(self):
        sections = _sections(self._snapshot(), "test")
        roster = sections["roster"]
        self.assertIn("Ön sinyal havuzu: 1", roster)
        self.assertIn("Player One", roster)
        self.assertIn("ÖN SİNYAL", roster)
        self.assertIn("model etkisi YOK", roster)
        self.assertIn("S1/S2/S0_CAL uygunluk bayraklarına otomatik terfi etmez", roster)
        self.assertIn("S1 tarihsel rotasyon: ADAY HAZIR DEĞİL", roster)
        self.assertIn("UNVERIFIED_NO_PLAYER_INPUTS", roster)


if __name__ == "__main__":
    unittest.main()
