"""Two market sources with different full-game total lines: show each line, never 'VERİ YOK'.

Mirrors the 24 Dec 2026 production record Atlanta Hawks – Detroit Pistons: ESPN and İddaa
both supplied totals (14 quotes) but not on one exact line, so the record carries
MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS. The exact production lines are not known here;
219.5 / 218.5 reproduce its recorded median (219.0) and edges (+2.15, -3.05).
"""
import copy
import unittest

from tests.card_fixture_pr3 import known_roster
from hybrid_engine.universal_premium_ui import _five_card_blocks, _sections
from tests.test_market_summary_consistency import TIMELINE, iddaa_snapshot
from hybrid_engine.universal_premium_ui import DIRECTION_PHRASES, MARGIN_HIGHER, MARGIN_LOWER, MARGIN_EQUAL


def disagreement_snapshot(model_total=221.15, espn_total=219.5, iddaa_total=218.5, margin=-0.55):
    snap = iddaa_snapshot(model_total=model_total, line=219.0, league="NBA")
    snap["home"], snap["away"] = {"official_name": "Atlanta Hawks"}, {"official_name": "Detroit Pistons"}
    snap["prediction"]["margin"] = margin

    def q(provider, market, line, **extra):
        return {"payload": dict(source_provider=provider, period="FULL", market=market, line=line,
                                fixture_id="fx", fixture_start_utc=2000, **extra)}
    snap["market_snapshot"] = [
        q("ESPN", "TOTAL", espn_total, prices={"over": 1.91, "under": 1.91}),
        q("ESPN", "HOME_HANDICAP", -2.5, handicap_orientation_verified=True),
        q("IDDAA", "TOTAL", iddaa_total, prices={"over": 1.85, "under": 1.85}),
        q("IDDAA", "HOME_HANDICAP", -2.5, handicap_orientation_verified=False),
    ]
    totals = sorted([espn_total, iddaa_total])
    median = (totals[0] + totals[1]) / 2
    snap["prediction"]["multilayer"]["market_decision"].update(
        market_verified=False, market_status="TEK KAYNAK", market_total=median, market_spread=-2.5,
        market_implied_home_margin=2.5, p_fair_total_over=None, no_vig_total_books=0,
        edge_total_points=model_total - median, edge_home_cover_points=margin - 2.5)
    market = snap["evidence_diagnostics"]["market"]
    market["source_summary"] = {"status": "MULTI", "source_count": 2, "sources": ["IDDAA", "ESPN"]}
    market["market_state"] = {"status": "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK",
                              "line_consensus_status": "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS",
                              "full_game_total_and_home_handicap": "TEK KAYNAK",
                              "full_game_pair_provider_count": 1, "full_game_pair_providers": ["ESPN"]}
    return snap


class DisagreeingLinesTests(unittest.TestCase):
    def setUp(self):
        known = known_roster()                   # subject here: the market text, with the roster list known
        known.start(); self.addCleanup(known.stop)

    def test_cards_show_each_provider_line_instead_of_no_data(self):
        cards = _five_card_blocks(disagreement_snapshot(), TIMELINE)
        self.assertIn("Piyasa toplamı (aynı barem teyidi yok): ESPN 219.50 · İddaa 218.50 · "
                      "model toplamı tüm baremlerin üstünde · KALİBRE DEĞİL", cards[0])
        self.assertIn("Toplam · Model 221.15 | ESPN 219.50 · İddaa 218.50 | Fark +1.65 … +2.65", cards[3])
        self.assertIn("Yön: model toplamı tüm baremlerin üstünde · AYNI BAREM TEYİDİ YOK · KALİBRE DEĞİL", cards[3])
        self.assertNotIn("Toplam çizgisi/farkı: VERİ YOK", cards[3])
        self.assertNotIn("Piyasa toplam yönü: VERİ YOK", cards[0])

    def test_below_every_line(self):
        cards = _five_card_blocks(disagreement_snapshot(model_total=210.0), TIMELINE)
        self.assertIn("model toplamı tüm baremlerin altında", cards[0])
        self.assertIn("Fark -9.50 … -8.50", cards[3])

    def test_model_between_lines_derives_no_direction(self):
        cards = _five_card_blocks(disagreement_snapshot(model_total=219.0), TIMELINE)
        self.assertIn("ESPN 219.50 · İddaa 218.50 · model baremler arasında; yön türetilmedi.", cards[0])
        self.assertIn("Yön: model baremler arasında; yön türetilmedi · AYNI BAREM TEYİDİ YOK", cards[3])
        market = _sections(disagreement_snapshot(model_total=219.0), TIMELINE)["market"]
        for text in (cards[0], cards[3], market):
            self.assertFalse(any(phrase in text for phrase in DIRECTION_PHRASES))

    def test_model_equal_to_a_line_derives_no_direction(self):
        cards = _five_card_blocks(disagreement_snapshot(model_total=219.5), TIMELINE)
        self.assertFalse(any(phrase in cards[0] + cards[3] for phrase in DIRECTION_PHRASES))

    def test_detail_panel_matches_cards_and_names_the_median_basis(self):
        market = _sections(disagreement_snapshot(), TIMELINE)["market"]
        self.assertIn("Toplam · Model 221.15 | ESPN 219.50 · İddaa 218.50 | Fark +1.65 … +2.65 · "
                      "Yön: model toplamı tüm baremlerin üstünde", market)
        self.assertIn("Model − tüm toplam tekliflerinin medyanı: +2.15 sayı "
                      "(kaynaklar aynı bareme inmedi; yön bu medyandan türetilmez)", market)
        self.assertNotIn("Model − piyasa toplam farkı", market)

    def test_handicap_difference_names_its_only_verified_source(self):
        snap = disagreement_snapshot()
        market = _sections(snap, TIMELINE)["market"]
        self.assertIn("Model − yönü doğrulanmış handikap tekliflerinin (ESPN) ima ettiği ev marjı farkı: "
                      "-3.05 sayı · tek başına taraf kararı değildir", market)
        self.assertIn("Handikap: İddaa handikap yönü doğrulanmadı; taraf türetilmedi.", market)
        cards = _five_card_blocks(snap, TIMELINE)
        self.assertIn("Piyasa handikap tarafı: İddaa handikap yönü doğrulanmadı · taraf türetilmedi.", cards[0])
        self.assertFalse(any(phrase in cards[0] + cards[3] for phrase in (MARGIN_HIGHER, MARGIN_LOWER, MARGIN_EQUAL)))          # card handicap rules unchanged

    def test_same_provider_with_several_lines_is_listed_not_averaged(self):
        snap = disagreement_snapshot()
        extra = copy.deepcopy(snap["market_snapshot"][0])
        extra["payload"]["line"] = 220.5
        snap["market_snapshot"].append(extra)
        cards = _five_card_blocks(snap, TIMELINE)
        self.assertIn("ESPN 219.50/220.50 · İddaa 218.50", cards[3])

    def test_no_numeric_total_quotes_still_reports_no_data(self):
        snap = disagreement_snapshot()
        snap["market_snapshot"] = [r for r in snap["market_snapshot"] if r["payload"]["market"] != "TOTAL"]
        cards = _five_card_blocks(snap, TIMELINE)
        self.assertIn("Toplam çizgisi/farkı: VERİ YOK", cards[3])
        self.assertIn("Piyasa toplam yönü: VERİ YOK", cards[0])

    def test_other_labels_are_untouched(self):
        # Single-source İddaa record keeps its existing texts exactly.
        cards = _five_card_blocks(iddaa_snapshot(), TIMELINE)
        market = _sections(iddaa_snapshot(), TIMELINE)["market"]
        self.assertIn("Piyasa toplam farkı: +2.57 sayı · model toplamı çizginin üstünde · TEK KAYNAK (IDDAA) · KALİBRE DEĞİL",
                      cards[0])
        self.assertIn("Model − piyasa toplam farkı: +2.57 sayı", market)
        self.assertNotIn("aynı barem teyidi yok", cards[0])
        verified = disagreement_snapshot()
        verified["prediction"]["multilayer"]["market_decision"]["market_verified"] = True
        verified["evidence_diagnostics"]["market"]["market_state"]["line_consensus_status"] = "VERIFIED_MULTI_SOURCE_LINE"
        self.assertNotIn("aynı barem teyidi yok", "\n".join(_five_card_blocks(verified, TIMELINE)))
