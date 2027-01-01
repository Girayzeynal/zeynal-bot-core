import unittest
from unittest.mock import patch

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

    def test_provider_window_uses_one_utc_instant_for_tsi_and_et(self):
        from verified_analysis import _market_window_clock_views
        result = _market_window_clock_views({
            "commenceTimeFrom": "2026-12-13T20:00:00Z",
            "commenceTimeTo": "2026-12-13T20:30:00Z",
        })
        self.assertEqual(result["commenceTimeFrom"]["utc"], "2026-12-13T20:00:00+00:00")
        self.assertEqual(result["commenceTimeFrom"]["tsi"], "2026-12-13T23:00:00+03:00")
        self.assertEqual(result["commenceTimeFrom"]["et"], "2026-12-13T15:00:00-05:00")

    def test_single_source_and_joint_full_game_coverage_are_explicit(self):
        sections = _sections(self._snapshot(), "test")
        market = sections["market"]
        self.assertIn("Piyasa: TEK KAYNAK", market)
        self.assertIn("Tam maç toplam + ev handikapı: TEK KAYNAK", market)
        self.assertIn("ortak sağlayıcı 1", market)
        self.assertIn("UTC / TSİ / ET", market)

    def test_all_market_panels_share_provider_truth_not_legacy_verified_flag(self):
        snapshot = self._snapshot()
        snapshot["prediction"]["multilayer"]["market_decision"].update({
            "market_status": "DOĞRULANDI", "market_verified": True,
        })
        sections = _sections(snapshot, "test")
        self.assertIn("Ortak piyasa durumu: TEK KAYNAK", sections["period"])
        self.assertIn("Piyasa: TEK KAYNAK", sections["period"])
        self.assertIn("Piyasa: TEK KAYNAK", sections["market"])
        self.assertNotIn("DOĞRULANDI", sections["period"])
        self.assertNotIn("DOĞRULANDI", sections["market"])

    def test_empty_market_keeps_veri_yok_label_instead_of_generic_unverified(self):
        snapshot = self._snapshot()
        snapshot["market_snapshot"] = []
        snapshot["evidence_diagnostics"]["market"]["market_state"] = {
            "status": "VERİ YOK", "full_game_total_and_home_handicap": "VERİ YOK",
            "full_game_pair_provider_count": 0, "full_game_pair_providers": [],
        }
        sections = _sections(snapshot, "test")
        self.assertIn("Piyasa: VERİ YOK", sections["market"])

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



    def test_rival_team_player_rows_are_removed_before_any_candidate_or_signal(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        class Reviewer:
            def review(self, context):
                names = [
                    ("home", "player-jw", "Jalen Williams"),
                    ("home", "player-ch", "Chet Holmgren"),
                    ("away", "player-cw", "Cason Wallace"),
                    ("away", "player-ts", "Thomas Sorber"),
                    ("rival-1", "player-r1", "Rival Player One"),
                    ("rival-2", "player-r2", "Rival Player Two"),
                ]
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=1000,
                    official_stage="INDEX_FETCH", official_code="ROSTER_INDEX_HTTP_403_ACCESS_DENIED",
                    official_http_status=403, official_pdf_clock_verified=False, official_report=None,
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",
                                  body_sha256="a"*64, observed_at_utc=995)],
                    records=[dict(team_id=team, player_id=pid, player_name=name,
                                  status="Out", source="ESPN", status_updated_at_utc=990)
                             for team,pid,name in names])

        target=dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"], fixture_start_utc=30000,
            prediction_generated_at_utc=950, model_digest="d"*64,
            home_team_id="home", away_team_id="away",
            home={"provider_id":"home","official_name":"Oklahoma City Thunder"},
            away={"provider_id":"away","official_name":"Toronto Raptors"})
        packet=_collect_roster_evidence(target, Reviewer())
        names={row["player"] for row in packet["pre_signals"]}
        self.assertEqual(names, {"Jalen Williams","Chet Holmgren","Cason Wallace","Thomas Sorber"})
        self.assertNotIn("Rival Player One", names)
        self.assertNotIn("Rival Player Two", names)
        self.assertEqual(packet["diagnostics"]["cross_team_rejected_count"], 2)
        self.assertEqual(packet["diagnostics"]["allowed_fixture_team_ids"], ["away","home"])
        self.assertEqual(packet["diagnostics"]["candidate_count"], 0)

    def test_kawhi_and_trayce_are_not_blacklisted_when_source_team_is_toronto(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        class Reviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=1000,
                    official_stage="INDEX_FETCH", official_code="ROSTER_INDEX_HTTP_403_ACCESS_DENIED",
                    official_http_status=403, official_pdf_clock_verified=False, official_report=None,
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",
                                  body_sha256="a"*64, observed_at_utc=995)],
                    records=[
                        dict(team_id="away", player_id="kawhi", player_name="Kawhi Leonard",
                             status="Out", source="ESPN", status_updated_at_utc=990),
                        dict(team_id="away", player_id="trayce", player_name="Trayce Jackson-Davis",
                             status="Out", source="ESPN", status_updated_at_utc=990),
                    ])

        target=dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"], fixture_start_utc=30000,
            prediction_generated_at_utc=950, model_digest="d"*64,
            home_team_id="home", away_team_id="away",
            home={"provider_id":"home","official_name":"Oklahoma City Thunder"},
            away={"provider_id":"away","official_name":"Toronto Raptors"})
        packet=_collect_roster_evidence(target, Reviewer())
        names={row["player"] for row in packet["pre_signals"]}
        self.assertEqual(names, {"Kawhi Leonard", "Trayce Jackson-Davis"})
        self.assertEqual(packet["diagnostics"]["cross_team_rejected_count"], 0)

    def test_official_index_403_keeps_fixture_bound_espn_pre_signal_out_of_player_inputs(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        class Reviewer:
            def review(self, context):
                return dict(
                    status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=1000,
                    official_stage="INDEX_FETCH",
                    official_code="ROSTER_INDEX_HTTP_403_ACCESS_DENIED",
                    official_http_status=403, official_pdf_clock_verified=False,
                    official_report=None,
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",
                                  body_sha256="a"*64, observed_at_utc=995)],
                    records=[dict(team_id="home", player_id="player-1",
                                  player_name="Player One", status="Questionable",
                                  source="ESPN", status_updated_at_utc=990)],
                )

        target=dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"], fixture_start_utc=30000,
            prediction_generated_at_utc=950, model_digest="d"*64,
            home_team_id="home", away_team_id="away",
            home={"provider_id":"home","official_name":"Home Team"},
            away={"provider_id":"away","official_name":"Away Team"})
        packet = _collect_roster_evidence(target, Reviewer())
        self.assertEqual(packet["diagnostics"]["official_http_status"], 403)
        self.assertEqual(packet["diagnostics"]["candidate_count"], 0)
        self.assertEqual(len(packet["pre_signals"]), 1)
        self.assertEqual(packet["pre_signals"][0]["evidence_tier"], "PRE_SIGNAL_EARLY")
        self.assertFalse(packet["pre_signals"][0]["model_effect_applied"])
        self.assertEqual(packet["evidence_maturity"]["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(packet["diagnostics"]["candidate_block_reason"], "UNVERIFIED_NO_PLAYER_INPUTS")


    def test_fixture_team_name_mismatch_is_rejected_at_pre_signal_boundary(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        class Reviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=1000,
                    official_stage="INDEX_FETCH", official_code="ROSTER_INDEX_HTTP_403_ACCESS_DENIED",
                    official_http_status=403, official_pdf_clock_verified=False, official_report=None,
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",
                                  body_sha256="a"*64, observed_at_utc=995)],
                    records=[
                        dict(team_id="home", team_name="Philadelphia 76ers",
                            player_id="pg", player_name="Paul George", status="Out",
                            source="ESPN", status_updated_at_utc=990),
                        dict(team_id="away", team_name="Milwaukee Bucks",
                            player_id="tp", player_name="Taurean Prince", status="Out",
                            source="ESPN", status_updated_at_utc=990),
                    ])

        target=dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"], fixture_start_utc=30000,
            prediction_generated_at_utc=950, model_digest="d"*64,
            home_team_id="home", away_team_id="away",
            home={"provider_id":"home","official_name":"Boston Celtics"},
            away={"provider_id":"away","official_name":"Brooklyn Nets"})
        packet=_collect_roster_evidence(target, Reviewer())
        self.assertEqual(packet["pre_signals"], [])
        self.assertEqual(packet["diagnostics"]["cross_team_rejected_count"], 2)

    def test_cross_team_counter_is_rendered_exactly_once(self):
        snapshot=self._snapshot()
        snapshot["evidence_diagnostics"]["roster"]["cross_team_rejected_count"]=2
        roster=_sections(snapshot, "test")["roster"]
        self.assertEqual(roster.count("Maç dışı takım kayıtları reddedildi: 2"), 1)

    def test_authentication_fallback_state_is_visible_without_credentials(self):
        snapshot=self._snapshot()
        snapshot["market_snapshot"]=[]
        snapshot["evidence_diagnostics"]["market"].update(
            status="AUTHENTICATION_FAILED", provider_status="AUTHENTICATION_FAILED",
            error_code="AUTHENTICATION_FAILED", http_status=401,
            auth_fallback_status="NO_APPROVED_FALLBACK_CONFIGURED")
        market=_sections(snapshot, "test")["market"]
        self.assertIn("HTTP: 401", market)
        self.assertIn("The Odds API yedek anahtar durumu: NO_APPROVED_FALLBACK_CONFIGURED", market)
        self.assertNotIn("SYNTHETIC_SECRET", market)

    def test_summary_includes_bettor_facing_market_state_without_inventing_lines(self):
        from hybrid_engine.universal_premium_ui import present
        snapshot=self._snapshot()
        report=present({"status":"ANALYSIS_OK","snapshot":snapshot}, {}, chat_id=17)
        self.assertIn("Piyasa: TEK KAYNAK", report["html"])
        self.assertIn("NOT_CALIBRATED", report["html"])
        self.assertIn("LEAN — PLAY DEĞİL", report["html"])

    def test_authentication_failure_never_renders_error_yok(self):
        snapshot=self._snapshot()
        snapshot["market_snapshot"]=[]
        snapshot["evidence_diagnostics"]["market"].update(
            status="AUTHENTICATION_FAILED", provider_status="AUTHENTICATION_FAILED",
            error_code=None, http_status=401)
        market=_sections(snapshot, "test")["market"]
        self.assertIn("piyasa sonucu: AUTHENTICATION_FAILED", market)
        self.assertIn("mevcut adım hatası: AUTHENTICATION_FAILED", market)
        self.assertNotIn("hata: YOK", market)
        self.assertIn("HTTP: 401", market)



    def test_verified_espn_fallback_does_not_inherit_odds_api_401_as_current_step_error(self):
        snapshot=self._snapshot()
        snapshot["market_snapshot"]=[
            {"payload":{"source_provider":"ESPN","period":"FULL","market":"TOTAL","line":208.5}}
        ]
        market_diag=snapshot["evidence_diagnostics"]["market"]
        market_diag.update(
            status="VERIFIED_PREMATCH_QUOTES",
            error_code=None,
            provider_status="AUTHENTICATION_FAILED",
            http_status=None,
            provider_failures=[{"provider":"THE_ODDS_API","status":"AUTHENTICATION_FAILED",
                                "error_code":"AUTHENTICATION_FAILED","http_status":401}],
            iddaa_status="IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE",
            source_summary={"status":"SINGLE_SOURCE_UNCONFIRMED","source_count":1,
                            "sources":["ESPN"]})
        market=_sections(snapshot,"test")["market"]
        self.assertIn("piyasa sonucu: VERIFIED_PREMATCH_QUOTES",market)
        self.assertIn("Teklif kaynağı: ESPN",market)
        self.assertIn("THE_ODDS_API: AUTHENTICATION_FAILED (HTTP 401)",market)
        self.assertIn("İddaa kapsamı: kaynak erişimi veya veri şeması doğrulanamadı",market)
        self.assertNotIn("mevcut adım hatası:",market)
        self.assertNotIn("| hata: AUTHENTICATION_FAILED",market)
        self.assertIn("LEAN — PLAY DEĞİL",market)

    def test_distribution_card_heading_is_rendered_once_in_cached_section(self):
        from hybrid_engine.universal_premium_ui import present
        snapshot=self._snapshot()
        snapshot["prediction"]["simulation"]={"total_quantiles":{
            "p05":190.0,"p25":202.0,"p50":210.0,"p75":218.0,"p95":230.0}}
        report=present({"status":"ANALYSIS_OK","snapshot":snapshot},{},chat_id=17)
        token=report["reply_markup"].inline_keyboard[0][1].callback_data.split(":")[1]
        # The cached card is a single canonical section, not an extra message
        # appended to the forecast summary.
        self.assertEqual(report["html_parts"],[report["html"]])
        self.assertNotIn("DAĞILIM ARALIKLARI",report["html"])
        self.assertEqual(report["html"].count("DAĞILIM ARALIKLARI"),0)
        from hybrid_engine.telegram_premium_ui import page_view
        entry_cache={}
        present({"status":"ANALYSIS_OK","snapshot":snapshot},entry_cache,chat_id=17)
        entry=next(iter(entry_cache.values()))
        ranges,_=page_view(entry,"ranges",0,now=1000)
        self.assertEqual(ranges.count("🎯 <b>DAĞILIM ARALIKLARI</b>"),1)

    def test_repeated_distribution_card_fragment_is_collapsed(self):
        from hybrid_engine.universal_premium_ui import _dedupe_distribution_card
        card=("🎯 <b>DAĞILIM ARALIKLARI</b>\\nP05: 190\\nP50: 210\\nP95: 230")
        result=_dedupe_distribution_card(card+"\\n\\n"+card)
        self.assertEqual(result.count("🎯 <b>DAĞILIM ARALIKLARI</b>"),1)
        self.assertIn("P95: 230",result)


class PremiumFourAtomicRegressionTests(unittest.TestCase):
    def _espn_snapshot(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=PremiumEvidenceMaturityPresentationTests()._snapshot()
        snapshot["market_snapshot"]=[
            {"payload":{"source_provider":"ESPN","period":"FULL","market":"TOTAL","line":205.5,
                "fixture_id":"fixture-x","fixture_start_utc":2000}},
            {"payload":{"source_provider":"ESPN","period":"FULL","market":"HOME_HANDICAP","line":-3.5,
                "fixture_id":"fixture-x","fixture_start_utc":2000,"handicap_orientation_verified":True}},
        ]
        snapshot["prediction"]["multilayer"]["market_decision"].update(
            market_verified=True,market_total=None,market_spread=None,market_implied_home_margin=None)
        snapshot["evidence_diagnostics"]["market"].update(
            source_summary={"status":"SINGLE_SOURCE_UNCONFIRMED","source_count":1,"sources":["ESPN"]},
            market_state={"status":"TEK KAYNAK","line_consensus_status":"SINGLE_SOURCE_UNCONFIRMED",
                "full_game_total_and_home_handicap":"TEK KAYNAK","full_game_pair_provider_count":1,
                "full_game_pair_providers":["ESPN"]})
        return snapshot

    def test_card5_prefers_named_pre_signals_and_preserves_source_maturity(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        snapshot["roster_evidence"]={"records":[
            {"status":"OUT"},{"status":"OUT"},{"status":"OUT"}],
            "pre_signals":[
                {"player":"Kon Knueppel","status":"OUT","source_status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"],"model_effect_applied":False},
                {"player":"Collin Murray-Boyles","status":"OUT","source_status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"],"model_effect_applied":False},
                {"player":"Trayce Jackson-Davis","status":"OUT","source_status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"],"model_effect_applied":False}]}
        card5=_five_card_blocks(snapshot,"Arşiv commit makbuzu: DOĞRULANDI")[4]
        for name in ("Kon Knueppel","Collin Murray-Boyles","Trayce Jackson-Davis"):
            self.assertIn(name,card5)
        self.assertEqual(card5.count("SINGLE_SOURCE_UNCONFIRMED"),3)
        self.assertEqual(card5.count("kaynak ESPN"),3)
        self.assertIn("Ön Sinyal",card5)
        self.assertNotIn("Oyuncu kimliği yok",card5)
        self.assertIn("Skor etkisi: 0.0 · model_input=False",card5)
        self.assertIn("UNVERIFIED_NO_PLAYER_INPUTS",card5)
        self.assertIn("Arşiv commit makbuzu: DOĞRULANDI",card5)

    def test_single_source_espn_lines_render_explicit_non_calibrated_tendencies(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        # 02.01.2027: the fixture's QUESTIONABLE pre-signal is named next to the direction, which stays.
        blocked=_five_card_blocks(snapshot,"test")
        self.assertIn("TEK KAYNAK (ESPN) · KALİBRE DEĞİL | Toplam farkı +2.50 · model toplamı çizginin üstünde · KADRO RİSKİ: 1 oyuncu modele yansımadı",blocked[0])
        snapshot["roster_evidence"]["pre_signals"]=[]
        from tests.card_fixture_pr3 import known_roster
        with known_roster():
            cards=_five_card_blocks(snapshot,"test")
        self.assertIn("TEK KAYNAK (ESPN) · KALİBRE DEĞİL",cards[0])
        self.assertIn("model toplamı çizginin üstünde",cards[0])
        self.assertIn("model ev marjı piyasanın ima ettiğinden düşük",cards[0])
        self.assertIn("ESPN 205.50",cards[3])
        self.assertIn("Fark +2.50",cards[3])
        self.assertIn("piyasa ima ev marjı +3.50",cards[3])
        self.assertIn("fark -1.50",cards[3])
        self.assertIn("No-vig ÜST (piyasa olasılığı): VERİ YOK",cards[3])
        self.assertIn("LEAN — PLAY DEĞİL · NOT_CALIBRATED",cards[3])

    def test_single_source_market_comparison_fails_closed_without_both_exact_lines(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        snapshot["market_snapshot"]=snapshot["market_snapshot"][:1]
        cards=_five_card_blocks(snapshot,"test")
        self.assertIn("Toplam çizgisi/farkı: VERİ YOK",cards[3])
        self.assertIn("Handikap karşılaştırması: VERİ YOK",cards[3])
        self.assertIn("Piyasa toplam yönü: VERİ YOK",cards[0])
        self.assertIn("LEAN — PLAY DEĞİL",cards[3])
        self.assertNotIn("PLAY sinyali",cards[3])

    def test_single_source_market_comparison_rejects_unverified_handicap_orientation(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        snapshot["market_snapshot"][1]["payload"].pop("handicap_orientation_verified")
        cards=_five_card_blocks(snapshot,"test")
        self.assertIn("Toplam çizgisi/farkı: VERİ YOK",cards[3])
        self.assertIn("Handikap karşılaştırması: VERİ YOK",cards[3])
        self.assertIn("Piyasa toplam yönü: VERİ YOK",cards[0])
        self.assertIn("LEAN — PLAY DEĞİL",cards[3])

    def test_card2_exposes_rest_b2b_and_each_quarter_variance_snr(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        layer=snapshot["prediction"]["multilayer"]
        layer["rest_adjustment"]={"home":{"rest_days":1,"b2b":False},
            "away":{"rest_days":0,"b2b":True}}
        layer["historical_profile"]={"matchup":[
            {"period":"1Q","margin_variance":44.92,"signal_to_noise":0.047},
            {"period":"2Q","margin_variance":17.35,"signal_to_noise":0.255},
            {"period":"3Q","margin_variance":58.68,"signal_to_noise":0.083},
            {"period":"4Q","margin_variance":51.05,"signal_to_noise":0.168}]}
        card2=_five_card_blocks(snapshot,"test")[1]
        self.assertIn("Ev dinlenme: 1 gün",card2)
        self.assertIn("Dep dinlenme: 0 gün · B2B",card2)
        # Faz 2.3: one table, the same values at the same precision.
        self.assertIn("S/G   0.047  0.255  0.083  0.168",card2)
        self.assertIn("VAR   44.92  17.35  58.68  51.05",card2)
        self.assertNotIn("\nVERİ YOK: ",card2)                              # nothing missing, nothing listed

    def test_card2_missing_rest_and_variance_remains_explicitly_missing(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        snapshot["prediction"]["multilayer"]["historical_profile"]={"matchup":[
            {"period":"1Q"},{"period":"2Q"},{"period":"3Q"},{"period":"4Q"}]}
        card2=_five_card_blocks(snapshot,"test")[1]
        self.assertIn("Ev dinlenme: VERİ YOK",card2)
        self.assertIn("Dep dinlenme: VERİ YOK",card2)
        # Faz 2.3: a missing value is "—" in the table and named below as VERİ YOK, never filled in.
        self.assertIn("S/G       —      —      —      —",card2)
        self.assertIn("VAR       —      —      —      —",card2)
        self.assertIn("VERİ YOK: 1Q S/G, 2Q S/G, 3Q S/G, 4Q S/G, 1Q varyans, 2Q varyans, 3Q varyans, 4Q varyans",card2)

    def test_card3_missing_percentile_is_a_dash_and_named(self):
        from hybrid_engine.universal_premium_ui import _five_card_blocks
        snapshot=self._espn_snapshot()
        snapshot["prediction"].setdefault("simulation",{})["total_quantiles"]={"p05":200.0,"p25":210.0,"p75":230.0,"p95":240.0}
        card3=_five_card_blocks(snapshot,"test")[2]
        self.assertIn("P50       —   P75  230.00",card3)
        self.assertIn("VERİ YOK: P50",card3)

    def test_verified_fallback_hides_stale_step_error_but_keeps_provider_401(self):
        snapshot=self._espn_snapshot()
        market_diag=snapshot["evidence_diagnostics"]["market"]
        market_diag.update(status="VERIFIED_PREMATCH_QUOTES",error_code="AUTHENTICATION_FAILED",
            http_status=401,provider_failures=[{"provider":"THE_ODDS_API",
                "status":"AUTHENTICATION_FAILED","error_code":"AUTHENTICATION_FAILED","http_status":401}])
        market=_sections(snapshot,"test")["market"]
        self.assertIn("piyasa sonucu: VERIFIED_PREMATCH_QUOTES",market)
        self.assertNotIn("mevcut adım hatası:",market)
        self.assertNotIn("| HTTP: 401",market)
        self.assertIn("THE_ODDS_API: AUTHENTICATION_FAILED (HTTP 401)",market)

    def test_failed_market_step_still_shows_its_own_error_and_http_status(self):
        snapshot=PremiumEvidenceMaturityPresentationTests()._snapshot()
        market_diag=snapshot["evidence_diagnostics"]["market"]
        market_diag.update(status="AUTHENTICATION_FAILED",error_code="AUTHENTICATION_FAILED",http_status=401)
        market=_sections(snapshot,"test")["market"]
        self.assertIn("mevcut adım hatası: AUTHENTICATION_FAILED",market)
        self.assertIn("HTTP: 401",market)

    def test_espn_home_handicap_orientation_is_pinned_only_after_native_pair_validation(self):
        from verified_analysis import _admit_espn_market_quotes
        from core.team_identity import digest
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=2000,
            home_team_id="h1",away_team_id="a1")
        url="https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261214"
        document={"events":[]}
        receipt={"provider":"ESPN","status":"DOCUMENT_RECEIVED","http_status":200,
            "source_url":url,"document":document,"document_sha256":digest(document)}
        payload={"league":"NBA","season":"2026/2027","fixture_id":"fixture-x",
            "provider_fixture_id":"fixture-provider","fixture_start_utc":2000,
            "home_team_id":"h1","away_team_id":"a1","market":"HOME_HANDICAP","line":-3.5,
            "observed_at_utc":1100,"ingested_at_utc":1110,"source_url":url}
        quote={"payload":payload,"sha256":digest(payload)}
        with patch("hybrid_engine.observed_markets.observe_espn",return_value={"quotes":[quote]}):
            admitted,rejected=_admit_espn_market_quotes([receipt],target,1200)
        self.assertEqual(rejected,0)
        self.assertTrue(admitted[0]["payload"]["handicap_orientation_verified"])
        self.assertEqual(admitted[0]["payload"]["period"],"FULL")
        self.assertEqual(admitted[0]["sha256"],digest(admitted[0]["payload"]))


class RosterTeamLabelTests(unittest.TestCase):
    def test_pre_signals_are_bound_to_det_bkn_and_foreign_team_rows_are_rejected(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        class Reviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=1000,
                    official_pdf_clock_verified=False, official_report=None,
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",
                                  body_sha256="a"*64, observed_at_utc=995)],
                    records=[
                        dict(team_id="home", team_name="Detroit Pistons",
                             player_id="cade", player_name="Cade Cunningham",
                             status="Out", source="ESPN", status_updated_at_utc=990),
                        dict(team_id="away", team_name="Brooklyn Nets",
                             player_id="nolan", player_name="Nolan Traore",
                             status="Out", source="ESPN", status_updated_at_utc=990),
                        dict(team_id="home", team_name="Philadelphia 76ers",
                             player_id="foreign", player_name="Foreign Player",
                             status="Out", source="ESPN", status_updated_at_utc=990),
                    ])

        target=dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"], fixture_start_utc=30000,
            prediction_generated_at_utc=950, model_digest="d"*64,
            home_team_id="home", away_team_id="away",
            home={"provider_id":"home", "official_name":"Detroit Pistons"},
            away={"provider_id":"away", "official_name":"Brooklyn Nets"})
        packet=_collect_roster_evidence(target, Reviewer())
        signals={row["player"]:row for row in packet["pre_signals"]}
        self.assertEqual(set(signals), {"Cade Cunningham", "Nolan Traore"})
        self.assertEqual(signals["Cade Cunningham"]["team_abbreviation"], "DET")
        self.assertEqual(signals["Nolan Traore"]["team_abbreviation"], "BKN")
        self.assertEqual(signals["Cade Cunningham"]["team_name"], "Detroit Pistons")
        self.assertEqual(signals["Nolan Traore"]["team_name"], "Brooklyn Nets")
        self.assertEqual(packet["diagnostics"]["cross_team_rejected_count"], 1)
        self.assertEqual(packet["player_candidates"], [])
        self.assertFalse(packet["model_input"])



    def test_same_player_two_source_doubtful_consensus_is_not_an_out_candidate(self):
        from verified_analysis import _collect_roster_evidence
        from hybrid_engine.current_roster import PREFIX

        pdf_url="https://official.nba.com/injury-report/test.pdf"
        class Reviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS",observed_at_utc=1000,
                    official_pdf_clock_verified=True,
                    official_report=dict(source_url=pdf_url,report_timestamp_utc=980),
                    sources=[
                        dict(url=PREFIX+"summary?event=fixture-provider",body_sha256="a"*64,observed_at_utc=995),
                        dict(url=pdf_url,body_sha256="b"*64,observed_at_utc=1000),
                    ],
                    records=[
                        dict(team_id="home",team_name="Detroit Pistons",player_id="cade",
                             player_name="Cade Cunningham",status="Doubtful",source="ESPN",
                             status_updated_at_utc=990),
                        dict(team_id="home",team_name="Detroit Pistons",player_id="cade",
                             player_name="Cade Cunningham",status="Doubtful",source="NBA_OFFICIAL_PDF"),
                    ])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=30000,
            prediction_generated_at_utc=950,model_digest="d"*64,
            home_team_id="home",away_team_id="away",
            home={"provider_id":"home","official_name":"Detroit Pistons"},
            away={"provider_id":"away","official_name":"Brooklyn Nets"})
        packet=_collect_roster_evidence(target,Reviewer())
        self.assertEqual(packet["player_candidates"],[])
        self.assertFalse(packet["model_input"])


class ProviderFailureFallbackDiagnosticsTests(unittest.TestCase):
    def test_provider_failure_keeps_unrecorded_fallback_distinct_from_not_configured(self):
        from verified_analysis import _provider_failure_records
        rows = _provider_failure_records("THE_ODDS_API", {
            "status": "AUTHENTICATION_FAILED",
            "error_codes": ["AUTHENTICATION_FAILED"],
            "http_status": 401,
        })
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["auth_fallback_status"], "NOT_RECORDED")
        self.assertEqual(rows[0]["http_status"], 401)

    def test_explicit_fallback_state_is_preserved(self):
        from verified_analysis import _provider_failure_records
        rows = _provider_failure_records("THE_ODDS_API", {
            "status": "AUTHENTICATION_FAILED",
            "error_codes": ["AUTHENTICATION_FAILED"],
            "http_status": 401,
            "auth_fallback_status": "NO_APPROVED_FALLBACK_CONFIGURED",
        })
        self.assertEqual(rows[0]["auth_fallback_status"], "NO_APPROVED_FALLBACK_CONFIGURED")

    def test_non_failure_provider_status_does_not_create_failure_row(self):
        from verified_analysis import _provider_failure_records
        self.assertEqual(_provider_failure_records("THE_ODDS_API", {
            "status": "OK",
            "http_status": 200,
        }), [])

    def test_verified_espn_evidence_and_odds_provider_failure_render_as_separate_states(self):
        snapshot = PremiumEvidenceMaturityPresentationTests()._snapshot()
        market = snapshot["evidence_diagnostics"]["market"]
        market.update(
            status="VERIFIED_PREMATCH_QUOTES",
            provider_status="AUTHENTICATION_FAILED",
            http_status=None,
            auth_fallback_status="NOT_RECORDED",
            provider_failures=[{
                "provider": "THE_ODDS_API",
                "status": "AUTHENTICATION_FAILED",
                "error_code": "AUTHENTICATION_FAILED",
                "http_status": 401,
                "auth_fallback_status": "NOT_RECORDED",
            }],
            source_summary={"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 1, "sources": ["ESPN"]},
        )
        snapshot["market_snapshot"] = [
            {"payload": {"source_provider": "ESPN", "period": "FULL", "market": "TOTAL", "line": 208.5}}
        ]
        rendered = _sections(snapshot, "test")["market"]
        self.assertIn("piyasa sonucu: VERIFIED_PREMATCH_QUOTES", rendered)
        self.assertIn("The Odds API durumu: AUTHENTICATION_FAILED", rendered)
        self.assertIn("THE_ODDS_API: AUTHENTICATION_FAILED (HTTP 401)", rendered)
        self.assertIn("The Odds API yedek anahtar durumu: NOT_RECORDED", rendered)
        self.assertIn("Piyasa: TEK KAYNAK", rendered)

    def test_legacy_snapshot_without_fallback_field_is_not_retroactively_relabelled(self):
        snapshot = PremiumEvidenceMaturityPresentationTests()._snapshot()
        market = snapshot["evidence_diagnostics"]["market"]
        market.update(status="AUTHENTICATION_FAILED", provider_status="AUTHENTICATION_FAILED", http_status=401)
        market.pop("auth_fallback_status", None)
        rendered = _sections(snapshot, "test")["market"]
        self.assertNotIn("yedek anahtar durumu:", rendered)



class OddsApiReasonLabelTests(unittest.TestCase):
    """HTTP 401 from The Odds API: show the provider's documented reason (live 25.12: credits ran out)."""

    def render(self, error_code, *, status="AUTHENTICATION_FAILED"):
        snapshot = PremiumEvidenceMaturityPresentationTests()._snapshot()
        market = snapshot["evidence_diagnostics"]["market"]
        market.update(
            status="VERIFIED_PREMATCH_QUOTES", error_code=None, provider_status=status, http_status=401,
            auth_fallback_status="NO_APPROVED_FALLBACK_CONFIGURED",
            provider_failures=[{"provider": "THE_ODDS_API", "status": status, "error_code": error_code,
                                "http_status": 401, "auth_fallback_status": "NO_APPROVED_FALLBACK_CONFIGURED"}],
            source_summary={"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 1, "sources": ["ESPN"]})
        snapshot["market_snapshot"] = [
            {"payload": {"source_provider": "ESPN", "period": "FULL", "market": "TOTAL", "line": 208.5}}]
        return _sections(snapshot, "test")["market"]

    def test_exhausted_credits_are_named_not_reported_as_an_authentication_failure(self):
        market = self.render("OUT_OF_USAGE_CREDITS")
        self.assertIn("THE_ODDS_API: OUT_OF_USAGE_CREDITS · Sağlayıcı hesabının kullanım kredisi bitmiş (HTTP 401)", market)
        self.assertIn("The Odds API durumu: OUT_OF_USAGE_CREDITS · Sağlayıcı hesabının kullanım kredisi bitmiş", market)
        self.assertNotIn("AUTHENTICATION_FAILED (HTTP 401)", market)
        # a fallback key on another account may still have credits: its status stays visible
        self.assertIn("The Odds API yedek anahtar durumu: NO_APPROVED_FALLBACK_CONFIGURED", market)
        self.assertIn("LEAN — PLAY DEĞİL", market)

    def test_other_documented_reasons_are_named_too(self):
        for code in ("INVALID_KEY", "DEACTIVATED_KEY", "MISSING_KEY", "PROVIDER_REPORTED_ZERO_REMAINING"):
            with self.subTest(code):
                self.assertIn(f"THE_ODDS_API: {code} · ", self.render(code))

    def test_without_a_documented_reason_the_status_is_unchanged(self):
        for code in (None, "AUTHENTICATION_FAILED", "SOME_PROVIDER_TEXT"):
            with self.subTest(code):
                market = self.render(code)
                self.assertIn("THE_ODDS_API: AUTHENTICATION_FAILED (HTTP 401)", market)
                self.assertIn("The Odds API durumu: AUTHENTICATION_FAILED", market)
                self.assertNotIn("SOME_PROVIDER_TEXT", market)


if __name__ == "__main__":
    unittest.main()
