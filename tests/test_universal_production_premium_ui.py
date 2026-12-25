import unittest
import unicodedata

from hybrid_engine.universal_premium_ui import present


class UniversalProductionPremiumUITests(unittest.TestCase):
    @staticmethod
    def _fold_turkish(value):
        decomposed = unicodedata.normalize("NFKD", value.casefold())
        return "".join(char for char in decomposed if unicodedata.category(char) != "Mn")

    def snapshot(self, league):
        return {
            "league": league,
            "fixture_id": "fixture-1",
            "fixture_start_utc": 1900000000,
            "created_at_utc": 1800000000,
            "prediction_generated_at_utc": 1800000000,
            "model_version": "FAZ13_SCORE_MATCHUP_PERIODS_V1",
            "model_digest": "a" * 64,
            "provider": "VERIFIED_PROVIDER",
            "home": {"official_name": "Home"},
            "away": {"official_name": "Away"},
            "prediction": {
                "home": 88.0, "away": 84.0, "total": 172.0, "margin": 4.0,
                "quarters": {"home": [20, 22, 23, 23], "away": [19, 21, 22, 22]},
                "halves": {"home": [42, 46], "away": [40, 44]},
                "simulation": {"total_quantiles": {"p05": 150.0, "p95": 194.0}},
                "multilayer": {
                    "historical_profile": {
                        "clearest_period": "2Q", "riskiest_period": "4Q",
                        "first_half_confidence": "MEDIUM",
                        "matchup": [
                            {"period": "1Q", "home_expected": 20.5, "away_expected": 19.5, "expected_margin": 1.0},
                            {"period": "2Q", "home_expected": 22.5, "away_expected": 21.5, "expected_margin": 1.0},
                            {"period": "3Q", "home_expected": 23.0, "away_expected": 22.0, "expected_margin": 1.0},
                            {"period": "4Q", "home_expected": 23.5, "away_expected": 22.5, "expected_margin": 1.0},
                        ],
                    },
                    "injury_rotation": {
                        "home": {"raw_quarters": [20, 22, 23, 23], "adjusted_quarters": [20, 22, 23, 23],
                                 "status": "UNVERIFIED_NO_PLAYER_INPUTS", "reasons": ["Oyuncu girdisi yok."]},
                        "away": {"raw_quarters": [19, 21, 22, 22], "adjusted_quarters": [19, 21, 22, 22],
                                 "status": "UNVERIFIED_NO_PLAYER_INPUTS", "reasons": ["Oyuncu girdisi yok."]},
                    },
                    "covariance_simulation": {
                        "simulations": 10000, "home_total": 88.0, "away_total": 84.1,
                        "home_1h": 42.0, "away_1h": 40.0, "home_2h": 46.0, "away_2h": 44.0,
                        "cumulative_margin": [1.0, 2.0, 3.0, 4.0],
                        "scenario_counts": {"TEMEL_KONTROL": 5000, "DIRENIS_SON_TOP": 3000, "KOPARMA": 2000},
                        "covariance_assumption": "CROSS_TEAM_PACE_COVARIANCE",
                    },
                    "market_decision": {"market_status": "DOĞRULANMADI", "decision": "LEAN — PLAY DEĞİL"},
                },
            },
        }

    def test_all_league_ids_use_same_presentation_contract(self):
        for league in ("NBA", "EUROLEAGUE", "EUROCUP", "FUTURE_LEAGUE"):
            with self.subTest(league=league):
                report = {"status": "ANALYSIS_OK", "snapshot": self.snapshot(league),
                          "html": "original report"}
                cache = {}
                result = present(report, cache, 123, "timeline")
                self.assertEqual(result["presentation_version"],
                                 "UNIVERSAL_V1_V3_PRODUCTION_V1")
                self.assertEqual(len(result["html_parts"]), 1)
                self.assertIn(league, result["html"])
                entry = next(iter(cache.values()))
                self.assertEqual(set(entry["sections"]),
                                 {"period", "ranges", "market", "audit", "roster", "archive"})
                self.assertIn("1. çeyrek", entry["sections"]["period"])
                self.assertIn("ÇOK KATMANLI PERİYOT DENETİMİ", entry["sections"]["period"])
                self.assertIn("2Q tarihsel eşleşme", entry["sections"]["period"])
                self.assertIn("UNVERIFIED_NO_PLAYER_INPUTS", entry["sections"]["period"])
                self.assertIn("10,000 senaryo", entry["sections"]["period"])
                self.assertIn("Deterministik periyot toplamı: 88.00 – 84.00", entry["sections"]["period"])
                self.assertIn("Simülasyon örneklem ortalaması: 88.0 – 84.1", entry["sections"]["period"])
                self.assertNotIn("Merkez skor:", entry["sections"]["period"])
                self.assertIn("Kümülatif fark", entry["sections"]["period"])
                self.assertIn("LEAN — PLAY DEĞİL", entry["sections"]["period"])
                self.assertIn("Çok katmanlı periyot: AKTİF", result["html"])
                self.assertIn("P05", entry["sections"]["ranges"])
                self.assertIn("VERİ YOK", entry["sections"]["market"])
                self.assertIn("S1", entry["sections"]["roster"])
                self.assertIn("S2", entry["sections"]["roster"])
                self.assertIn("S0_CAL", entry["sections"]["roster"])
                self.assertIn("VERİ YOK", entry["sections"]["archive"])

    def test_archive_hash_and_market_and_player_gate_are_dynamic(self):
        snapshot = self.snapshot("NBA")
        snapshot["market_snapshot"] = [{"sha256": "c" * 64}]
        snapshot["player_input_assessment"] = {
            "eligible": True, "status": "VERIFIED_PLAYER_INPUTS_ELIGIBLE",
            "signals": {"S1": False, "S2": True, "S0_CAL": False},
        }
        snapshot["prediction"]["multilayer"]["market_decision"] = {
            "market_status": "DOĞRULANDI", "market_verified": True,
            "market_total": 170.5, "market_spread": 3.5,
            "decision": "LEAN — PLAY DEĞİL",
        }
        snapshot["evidence_diagnostics"] = {"market": {"market_state": {
            "status": "TEK KAYNAK",
            "full_game_total_and_home_handicap": "TEK KAYNAK",
            "full_game_pair_provider_count": 1,
        }}}
        cache = {}
        present({"status": "ANALYSIS_OK", "snapshot": snapshot, "html": "old"}, cache, 123)
        sections = next(iter(cache.values()))["sections"]
        from core.team_identity import digest
        self.assertIn("Kayıt SHA-256: " + digest(snapshot), sections["archive"])
        self.assertIn("1 maç ve zaman penceresi doğrulanmış teklif", sections["market"])
        self.assertIn("Piyasa: TEK KAYNAK", sections["market"])
        self.assertIn("Model 172.00 | Piyasa medyanı 170.50", sections["market"])
        self.assertIn("Model +4.00 | ham ev handikap çizgisi +3.50", sections["market"])
        self.assertIn("Ortak piyasa durumu: TEK KAYNAK", sections["period"])
        self.assertIn("LEAN — PLAY DEĞİL", sections["market"])
        self.assertIn("S2 koşullu OUT: KANIT VAR", sections["roster"])
        self.assertIn("S1 tarihsel rotasyon: ADAY HAZIR DEĞİL", sections["roster"])

    def test_live_evidence_diagnostics_and_uncalibrated_risk_are_visible(self):
        snapshot = self.snapshot("NBA")
        snapshot["prediction"]["simulation"]["total_quantiles"].update({"p50": 172.0})
        snapshot["prediction"]["multilayer"]["historical_profile"]["matchup"][0].update(
            {"margin_variance": 18.25, "signal_to_noise": 0.42})
        snapshot["evidence_diagnostics"] = {
            "model_sources": {"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 1,
                              "sources": ["ESPN"]},
            "sources": {"status": "MULTI_SOURCE", "source_count": 3,
                        "sources": ["ESPN", "NBA_OFFICIAL_PDF", "THE_ODDS_API"]},
            "market": {"stage": "EVENT_DISCOVERY", "status": "EXACT_FIXTURE_MATCH_REQUIRED",
                       "error_code": "REVERSED_NATIVE_EVENT_CONFLICT", "accepted": 0, "rejected": 0,
                       "iddaa_status": "NO_EXACT_IDDAA_QUOTES",
                       "source_summary": {"status": "VERİ YOK", "source_count": 0, "sources": []},
                       "fixture_reason": "REVERSED_NATIVE_EVENT_CONFLICT",
                       "fixture_diagnostic": {"target": {"start_utc": "2026-12-14T00:00:00Z"},
                           "candidates": [{"home": "Boston Celtics", "away": "Brooklyn Nets",
                                           "start_utc": "2026-12-14T00:00:00Z", "delta_seconds": 0}]}},
            "roster": {"outcome": "COMPLETED", "official_extraction_status": "PARSED_TABLE_ROWS",
                       "official_fixture_rows": 2, "official_pdf_clock_verified": True,
                       "candidate_block_reason": "NO_VERIFIED_OFFICIAL_OUT_DOUBTFUL_PLAYER_IDS"},
        }
        cache = {}
        present({"status": "ANALYSIS_OK", "snapshot": snapshot, "html": "old"}, cache, 123)
        sections = next(iter(cache.values()))["sections"]
        self.assertIn("Fixture sağlayıcısı: VERIFIED_PROVIDER", sections["audit"])
        self.assertIn("Çok kaynaklı kanıt havuzu: MULTI_SOURCE | 4 kaynak · ESPN, NBA_OFFICIAL_PDF, THE_ODDS_API, "
                      "IDDAA (bülten okundu, eşleşen veri yok)", sections["audit"])
        self.assertIn("Model güveni: NOT_CALIBRATED", sections["audit"])
        self.assertIn("gözlenen fark varyansı 18.25", sections["period"])
        self.assertIn("Dağılım riski · P05–P95 genişliği", sections["ranges"])
        self.assertIn("REVERSED_NATIVE_EVENT_CONFLICT", sections["market"])
        self.assertIn("Boston Celtics – Brooklyn Nets", sections["market"])
        self.assertIn("Kadrolar: COMPLETED", sections["roster"])
        self.assertIn("aday engeli NO_VERIFIED_OFFICIAL_OUT_DOUBTFUL_PLAYER_IDS", sections["roster"])

    def test_missing_multilayer_is_explicit_and_not_recomputed(self):
        snapshot = self.snapshot("NBA")
        snapshot["prediction"].pop("multilayer")
        result = present({"status": "ANALYSIS_OK", "snapshot": snapshot, "html": "old"},
                         {}, 123)
        self.assertIn(self._fold_turkish("çok katmanlı periyot: bu kayıtta veri yok"),
                      self._fold_turkish(result["html"]))
        entry_text = next(iter(result["html_parts"]))
        self.assertNotIn("10 MAÇ", entry_text)
        cache = {}
        present({"status": "ANALYSIS_OK", "snapshot": snapshot, "html": "old"}, cache, 123)
        self.assertIn(self._fold_turkish("çok katmanlı periyot çıktısı bulunmuyor: veri yok"),
                      self._fold_turkish(next(iter(cache.values()))["sections"]["period"]))

    def test_abstained_league_gets_status_card_without_fabricated_forecast(self):
        report = {"status": "ABSTAIN", "requested_league": "EUROCUP",
                  "html": "LEAGUE_MODEL_NOT_CONFIGURED"}
        cache = {}
        result = present(report, cache, 123)
        self.assertIn("TAHMİN ÜRETİLMEDİ", result["html"])
        self.assertNotIn("Skor:", result["html"])
        entry = next(iter(cache.values()))
        self.assertIn("S1", entry["sections"]["roster"])
        self.assertIn("S2", entry["sections"]["roster"])
        self.assertIn("S0_CAL", entry["sections"]["roster"])
        self.assertIn("VERİ YOK", entry["sections"]["period"])

    def test_non_analysis_report_is_not_rewritten(self):
        report = {"status": "FAILED", "html": "no forecast"}
        self.assertIs(present(report, {}, 123), report)


    def test_half_rows_are_rebuilt_from_quarters_not_stale_half_fields(self):
        snapshot = self.snapshot("NBA")
        snapshot["prediction"]["halves"] = {"home": [999, 1], "away": [999, 1]}
        cache = {}
        present({"status": "ANALYSIS_OK", "snapshot": snapshot}, cache, 123)
        period = next(iter(cache.values()))["sections"]["period"]
        self.assertIn("<b>İlk yarı</b>: 42.00 – 40.00", period)
        self.assertIn("<b>İkinci yarı</b>: 46.00 – 44.00", period)
        self.assertNotIn("999.00", period)

if __name__ == "__main__":
    unittest.main()


    def test_premium_timeline_uses_real_newline_characters(self):
        from telegram_delivery import render_timeline

        rendered = render_timeline("MODEL / KAYNAK", {
            "prediction_generated_at_utc": 1800000000,
            "first_archived_at_utc": 1800000001,
            "response_prepared_at_utc": 1800000002,
        })
        self.assertIn("\nÜretim:", rendered)
        self.assertIn("\nİlk kalıcı arşiv:", rendered)
        self.assertIn("\nYanıt hazırlandı:", rendered)
        self.assertNotIn("\\\\nÜretim:", rendered)
