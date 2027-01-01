"""Summary cards and market detail show the same recorded market facts, honestly labelled.

Fixture mirrors the 23 Dec 2026 production record La Laguna Tenerife – Skyliners Frankfurt:
İddaa supplied a verified full-game total (173.5) but its handicap orientation is unverified.
"""
import unittest

from tests.card_fixture_pr3 import known_roster
from hybrid_engine.universal_premium_ui import _five_card_blocks, _sections
from hybrid_engine.universal_premium_ui import DIRECTION_PHRASES, MARGIN_HIGHER, MARGIN_LOWER, MARGIN_EQUAL

TIMELINE = ("Üretim: 23.12.2026 19:27:42 TSİ\nİlk kalıcı arşiv: 23.12.2026 19:27:43 TSİ\n"
            "Arşiv SHA-256: x\nArşiv commit makbuzu: DOĞRULANDI")


def iddaa_snapshot(model_total=176.07, line=173.5, league="EUROCUP"):
    def q(market, line_, **extra):
        return {"payload": dict(source_provider="IDDAA", period="FULL", market=market, line=line_,
                                fixture_id="fx", fixture_start_utc=2000, **extra)}
    return dict(
        league=league, fixture_id="fx", fixture_start_utc=2000, created_at_utc=1000,
        home={"official_name": "La Laguna Tenerife"}, away={"official_name": "Skyliners Frankfurt"},
        model_version="V1", model_digest="a" * 64, provider="EUROLEAGUE_LIVE",
        prediction={
            "home": 92.55, "away": model_total - 92.55, "total": model_total, "margin": 9.03,
            "quarters": {"home": [22.31, 21.61, 24.61, 24.01], "away": [20.52, 20.97, 21.02, 21.02]},
            "multilayer": {"market_decision": {
                "market_verified": False, "market_status": "TEK KAYNAK", "market_total": line,
                "market_spread": None, "market_implied_home_margin": None,
                "p_fair_total_over": 0.488, "no_vig_total_books": 1,
                "edge_total_points": model_total - line, "decision": "LEAN — PLAY DEĞİL"}},
        },
        market_snapshot=[
            q("TOTAL", line, prices={"over": 1.9, "under": 1.8}),
            q("HOME_HANDICAP", -8.5, handicap_orientation_verified=False),
            q("WINNER", 0.0, prices={"home": 1.3, "away": 3.4}),
        ],
        roster_evidence={"status": "ROSTER_SOURCE_NOT_CONFIGURED_FOR_LEAGUE", "records": [], "source_count": 0},
        player_input_assessment={"eligible": False, "status": "UNVERIFIED_NO_PLAYER_INPUTS",
                                 "signals": {"S1": False, "S2": False, "S0_CAL": False}},
        evidence_diagnostics={
            "sources": {"status": "SOURCE_INVENTORY_ONLY", "source_count": 4,
                        "sources": ["EUROLEAGUE_LIVE", "API_BASKETBALL", "THE_ODDS_API", "IDDAA"]},
            "model_sources": {"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 1,
                              "sources": ["EUROLEAGUE_LIVE"]},
            "roster": {"outcome": "COMPLETED"},
            "rotation": {"outcome": "NOT_RUN_NO_CANDIDATES"},
            "market": {
                "stage": "MARKET_QUOTES", "status": "VERIFIED_PREMATCH_QUOTES", "outcome": "VERIFIED",
                "accepted": 3, "rejected": 0, "iddaa_status": "IDDAA_QUOTES_VERIFIED",
                "provider_status": "LEAGUE_NOT_AVAILABLE_FROM_PROVIDER", "auth_fallback_status": "NOT_RECORDED",
                "source_summary": {"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 1, "sources": ["IDDAA"]},
                "market_state": {"status": "TEK KAYNAK", "line_consensus_status": "SINGLE_SOURCE_UNCONFIRMED",
                                 "full_game_total_and_home_handicap": "TEK KAYNAK",
                                 "full_game_pair_provider_count": 1, "full_game_pair_providers": ["IDDAA"]},
            },
        },
    )


class TotalDirectionTests(unittest.TestCase):
    def setUp(self):
        known = known_roster()                   # subject here: the market text, with the roster list known
        known.start(); self.addCleanup(known.stop)

    def test_total_direction_is_shown_from_the_recorded_verified_total(self):
        cards = _five_card_blocks(iddaa_snapshot(), TIMELINE)
        self.assertIn("Piyasa toplam farkı: +2.57 sayı · model toplamı çizginin üstünde · TEK KAYNAK (IDDAA) · KALİBRE DEĞİL",
                      cards[0])
        self.assertIn("Toplam · Model 176.07 | Piyasa (IDDAA) 173.50 | Fark +2.57", cards[3])
        self.assertIn("Yön: model toplamı çizginin üstünde · TEK KAYNAK · KALİBRE DEĞİL", cards[3])
        self.assertIn("No-vig ÜST (piyasa olasılığı): %48.8 (1 eşleşmiş fiyat çifti · tek pazar)", cards[3])
        self.assertIn("LEAN — PLAY DEĞİL · NOT_CALIBRATED", cards[3])
        self.assertIn("Karar kapısı: LEAN — PLAY DEĞİL · NOT_CALIBRATED", cards[0])
        self.assertNotIn("Toplam çizgisi/farkı: VERİ YOK", cards[3])

    def test_alt_and_equal(self):
        self.assertIn("model toplamı çizginin altında", _five_card_blocks(iddaa_snapshot(model_total=170.0), TIMELINE)[0])
        self.assertIn("Fark -3.50", _five_card_blocks(iddaa_snapshot(model_total=170.0), TIMELINE)[3])
        equal = _five_card_blocks(iddaa_snapshot(model_total=173.5), TIMELINE)
        self.assertIn("Piyasa toplam farkı: +0.00 sayı · model toplamı çizgiyle eşit", equal[0])
        self.assertIn("Yön: model toplamı çizgiyle eşit", equal[3])

    def test_handicap_side_is_never_derived_from_unverified_orientation(self):
        cards = _five_card_blocks(iddaa_snapshot(), TIMELINE)
        self.assertIn("Piyasa handikap tarafı: İddaa handikap yönü doğrulanmadı · taraf türetilmedi.", cards[0])
        self.assertIn("Handikap karşılaştırması: İddaa handikap yönü doğrulanmadı; taraf türetilmedi.", cards[3])
        self.assertIn("No-vig ev handikap (piyasa olasılığı): VERİ YOK", cards[3])
        for text in cards[0] + cards[3], _sections(iddaa_snapshot(), TIMELINE)["market"]:
            self.assertNotIn("EV sahibi taraf", text)
            self.assertNotIn("DEPLASMAN taraf", text)

    def test_detail_and_summary_show_the_same_numbers(self):
        market = _sections(iddaa_snapshot(), TIMELINE)["market"]
        self.assertIn("Toplam · Model 176.07 | Piyasa (IDDAA) 173.50 | Fark +2.57 · Yön: model toplamı çizginin üstünde", market)
        self.assertIn("Handikap: İddaa handikap yönü doğrulanmadı; taraf türetilmedi.", market)
        self.assertIn("No-vig toplam ÜST p_fair (piyasa olasılığı): %48.8 (1 eşleşmiş fiyat çifti)", market)
        self.assertIn("Model − piyasa toplam farkı: +2.57 sayı", market)

    def test_nothing_is_shown_without_a_recorded_total_or_quotes_or_on_conflict(self):
        no_total = iddaa_snapshot()
        no_total["prediction"]["multilayer"]["market_decision"]["market_total"] = None
        no_quotes = iddaa_snapshot()
        no_quotes["market_snapshot"] = []
        no_quotes["evidence_diagnostics"]["market"]["market_state"] = {"status": "VERİ YOK", "line_consensus_status": "VERİ YOK"}
        conflict = iddaa_snapshot()
        conflict["evidence_diagnostics"]["market"]["market_state"]["status"] = "ÇELİŞKİ"
        handicap_only = iddaa_snapshot()
        handicap_only["market_snapshot"] = handicap_only["market_snapshot"][1:]
        for snap in (no_total, no_quotes, conflict, handicap_only):
            cards = _five_card_blocks(snap, TIMELINE)
            self.assertIn("Piyasa toplam yönü: VERİ YOK", cards[0])
            self.assertIn("Toplam çizgisi/farkı: VERİ YOK", cards[3])
            self.assertIn("No-vig ÜST (piyasa olasılığı): VERİ YOK", cards[3])
            self.assertFalse(any(phrase in cards[0] + cards[3] for phrase in DIRECTION_PHRASES))


class SourceCountTests(unittest.TestCase):
    def test_delivered_sources_are_separate_from_the_queried_inventory(self):
        card5 = _five_card_blocks(iddaa_snapshot(), TIMELINE)[4]
        self.assertIn("Veri veren kaynaklar: 2 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa) · farklı veri türleri; bağımsız piyasa sağlayıcısı: 1", card5)
        self.assertIn("Sorgulanan kaynak envanteri: 4 kaynak · EUROLEAGUE_LIVE, API_SPORTS, THE_ODDS_API, IDDAA"
                      " (sayım üst sınırı 16) · veri vermeyenler dahil; bağımsız doğrulama değildir", card5)
        self.assertNotIn("Aktif kanıt kapsamı", card5)
        audit = _sections(iddaa_snapshot(), TIMELINE)["audit"]
        self.assertIn("Veri veren kaynaklar: 2 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa) · farklı veri türleri; bağımsız piyasa sağlayıcısı: 1", audit)

    def test_endpoints_and_wrappers_of_one_upstream_count_once(self):
        snap = iddaa_snapshot()
        snap["evidence_diagnostics"]["sources"]["sources"] = [
            "EUROLEAGUE_LIVE", "API-LIVE.EUROLEAGUE.NET", "ESPN", "SITE.API.ESPN.COM",
            "SPORTS.CORE.API.ESPN.COM", "API_BASKETBALL", "V1.BASKETBALL.API-SPORTS.IO", "IDDAA"]
        snap["evidence_diagnostics"]["model_sources"]["sources"] = ["EUROLEAGUE_LIVE", "API-LIVE.EUROLEAGUE.NET"]
        card5 = _five_card_blocks(snap, TIMELINE)[4]
        self.assertIn("Sorgulanan kaynak envanteri: 4 kaynak · EUROLEAGUE_LIVE, ESPN, API_SPORTS, IDDAA (sayım üst sınırı 16)", card5)
        self.assertIn("Veri veren kaynaklar: 2 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa) · farklı veri türleri; bağımsız piyasa sağlayıcısı: 1", card5)


class SourceLabelHonestyTests(unittest.TestCase):
    """25.12 live output: raw API_BASKETBALL in one card and API_SPORTS in another, a "/16" read as
    "out of 16 sources", and an ESPN injury pre-signal missing from the delivered-source line."""

    def all_text(self, snap):
        sections = _sections(snap, TIMELINE)
        return "\n".join(_five_card_blocks(snap, TIMELINE)) + "\n" + "\n".join(str(v) for v in sections.values())

    def test_one_provider_name_in_every_card_and_no_sixteen_denominator(self):
        snap = iddaa_snapshot()
        audit = _sections(snap, TIMELINE)["audit"]
        card5 = _five_card_blocks(snap, TIMELINE)[4]
        self.assertIn("Çok kaynaklı kanıt havuzu: SOURCE_INVENTORY_ONLY | 4 kaynak · EUROLEAGUE_LIVE, API_SPORTS, "
                      "THE_ODDS_API, IDDAA · veri vermeyenler dahil; bağımsız doğrulama değildir", audit)
        self.assertIn("API_SPORTS", card5)
        self.assertIn("Kaynak sayım üst sınırı: 16 · sorgulanan kaynak listesi değildir", audit)
        text = self.all_text(snap)
        self.assertNotIn("API_BASKETBALL", text)
        self.assertNotIn("/16", text)

    def test_single_source_status_is_kept_exactly_as_recorded(self):
        snap = iddaa_snapshot()
        audit = _sections(snap, TIMELINE)["audit"]
        self.assertIn("Model tarihsel girdileri: SINGLE_SOURCE_UNCONFIRMED | 1 kaynak · EUROLEAGUE_LIVE", audit)
        # endpoints of one upstream are shown once, but the recorded status is never rewritten
        snap["evidence_diagnostics"]["model_sources"] = {"status": "SINGLE_SOURCE_UNCONFIRMED", "source_count": 2,
                                                         "sources": ["ESPN", "SITE.API.ESPN.COM"]}
        audit = _sections(snap, TIMELINE)["audit"]
        self.assertIn("Model tarihsel girdileri: SINGLE_SOURCE_UNCONFIRMED | 1 kaynak · ESPN", audit)
        snap["evidence_diagnostics"]["model_sources"] = {}
        self.assertIn("Model tarihsel girdileri: VERİ YOK | VERİ YOK", _sections(snap, TIMELINE)["audit"])

    def test_rendering_does_not_change_the_stored_record(self):
        from core.team_identity import digest
        snap = iddaa_snapshot()
        snap["roster_evidence"]["pre_signals"] = [{"player": "Amari Williams", "status": "OUT", "sources": ["ESPN"]}]
        before = digest(snap)
        self.all_text(snap)
        self.assertEqual(before, digest(snap))

    def test_injury_pre_signal_is_named_as_such_never_as_model_input(self):
        snap = iddaa_snapshot()
        snap["roster_evidence"]["pre_signals"] = [{"player": "Amari Williams", "status": "OUT",
                                                   "sources": ["ESPN"], "source_status": "SINGLE_SOURCE_UNCONFIRMED"}]
        card5 = _five_card_blocks(snap, TIMELINE)[4]
        self.assertIn("Veri veren kaynaklar: 3 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa), ESPN (kadro ön sinyali)", card5)
        self.assertIn("bağımsız piyasa sağlayıcısı: 1", card5)
        self.assertIn("model etkisi YOK", card5)

    def roster_card(self, records):
        snap = iddaa_snapshot()
        snap["roster_evidence"]["records"] = records
        return _five_card_blocks(snap, TIMELINE)[4]

    def test_known_publishers_match_only_on_a_domain_boundary(self):
        def rec(url):
            return {"team_id": "1", "player_id": "p", "status": "OUT", "source_url": url}
        card5 = self.roster_card([rec("https://www.espn.com/nba/injuries"), rec("https://espn.com/x"),
                                  rec("https://ak-static.cms.nba.com/referee/injury/r.pdf")])
        self.assertIn("Veri veren kaynaklar: 4 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa), ESPN (kadro), "
                      "NBA_OFFICIAL_PDF (kadro) · farklı veri türleri", card5)
        self.assertNotIn("TANIMSIZ YAYINCI", card5)
        for lookalike in ("https://fake-espn.com/x", "https://espn.com.evil.net/x", "https://notnba.com/x",
                          "https://nba.com-injury.org/x"):
            with self.subTest(lookalike):
                card5 = self.roster_card([rec(lookalike)])
                self.assertIn("Veri veren kaynaklar: 2 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa)", card5)
                self.assertIn("TANIMSIZ YAYINCI: 1 (", card5)
                self.assertNotIn("ESPN (kadro)", card5)
                self.assertNotIn("NBA_OFFICIAL_PDF", card5)

    def test_unknown_publishers_are_shown_separately_never_hidden(self):
        card5 = self.roster_card([
            {"team_id": "1", "player_id": "p1", "status": "OUT", "source_url": "https://www.rotowire.com/a"},
            {"team_id": "1", "player_id": "p2", "status": "OUT", "source_url": "https://www.espn.com/b",
             "source_urls": ["https://www.espn.com/b", "https://news.example.org/c", "https://www.rotowire.com/d"]}])
        self.assertIn("Veri veren kaynaklar: 3 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa), ESPN (kadro)", card5)
        self.assertIn("TANIMSIZ YAYINCI: 2 (www.rotowire.com, news.example.org; kadro; "
                      "güvenilirlik veya bağımsızlık kanıtı değildir)", card5)

    def test_invalid_or_missing_urls_are_counted_not_dropped(self):
        records = [{"team_id": "1", "player_id": "p1", "status": "OUT", "source_url": "http://www.espn.com/a"},
                   {"team_id": "1", "player_id": "p2", "status": "OUT"},
                   {"team_id": "1", "player_id": "p3", "status": "OUT", "source_url": "https:///nohost"},
                   {"team_id": "1", "player_id": "p4", "status": "OUT", "source_url": "https://[bad"},
                   {"team_id": "1", "player_id": "p5", "status": "OUT", "source_url": 42}]
        card5 = self.roster_card(records)
        self.assertIn("KAYNAK URL&#x27;Sİ GEÇERSİZ/EKSİK: 5 kadro kaydı", card5)
        self.assertNotIn("ESPN (kadro)", card5)
        card5 = self.roster_card(records[:1])
        self.assertIn("KAYNAK URL&#x27;Sİ GEÇERSİZ/EKSİK: 1 kadro kaydı", card5)

    def test_legacy_named_record_and_only_unclassified_roster(self):
        card5 = self.roster_card([{"team_id": "2", "player_id": "p4", "status": "OUT", "source": "LEGACY_FEED"}])
        self.assertIn("LEGACY_FEED (kadro)", card5)
        self.assertNotIn("GEÇERSİZ", card5)
        snap = iddaa_snapshot()
        snap["evidence_diagnostics"]["model_sources"] = {}
        snap["market_snapshot"] = []
        snap["roster_evidence"]["records"] = [{"team_id": "1", "player_id": "p", "status": "OUT",
                                               "source_url": "https://www.rotowire.com/a"}]
        card5 = _five_card_blocks(snap, TIMELINE)[4]
        self.assertIn("Veri veren kaynaklar: 0 tanımlı kaynak · farklı veri türleri; bağımsız piyasa sağlayıcısı: 0"
                      " · TANIMSIZ YAYINCI: 1 (www.rotowire.com;", card5)

    def test_hostile_host_text_is_escaped(self):
        card5 = self.roster_card([{"team_id": "1", "player_id": "p", "status": "OUT",
                                   "source_url": "https://<script>.example/a"}])
        self.assertIn("TANIMSIZ YAYINCI: 1 (&lt;script&gt;.example;", card5)
        self.assertNotIn("<script>", card5)


class IddaaQueriedInventoryTests(unittest.TestCase):
    """İddaa read but no accepted quote: shown in the queried-source lines, never as a data source."""

    def snap(self, code, sources=("ESPN", "API_BASKETBALL", "THE_ODDS_API"), status="SOURCE_INVENTORY_ONLY",
             set_code=True):
        snap = iddaa_snapshot()
        snap["market_snapshot"] = [{"payload": {"source_provider": "ESPN", "period": "FULL", "market": "TOTAL",
                                                "line": 173.5, "fixture_id": "fx", "fixture_start_utc": 2000}}]
        snap["evidence_diagnostics"]["sources"] = {"status": status, "source_count": len(sources),
                                                   "sources": list(sources)}
        if set_code:
            snap["evidence_diagnostics"]["market"]["iddaa_status"] = code
        else:
            snap["evidence_diagnostics"]["market"].pop("iddaa_status", None)
        return snap

    def lines(self, snap):
        card5 = _five_card_blocks(snap, TIMELINE)[4]
        audit = _sections(snap, TIMELINE)["audit"]
        inventory = next(l for l in card5.splitlines() if l.startswith("Sorgulanan kaynak envanteri: "))
        pool = next(l for l in audit.splitlines() if l.startswith("Çok kaynaklı kanıt havuzu: "))
        delivered = next(l for l in card5.splitlines() if l.startswith("Veri veren kaynaklar: "))
        return inventory, pool, delivered

    GROUPS = {
        "IDDAA (bülten okundu, eşleşen veri yok)": (
            "IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS", "IDDAA_TEAMS_NOT_FOUND", "IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED",
            "IDDAA_TEAMS_NOT_FOUND_CATALOG_UNAVAILABLE", "IDDAA_TEAMS_FOUND_START_DIFFERS",
            "IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET", "NO_EXACT_IDDAA_QUOTES"),
        "IDDAA (bülten okundu, kimlik/bağlama çelişkisi)": (
            "CONFLICT", "IDDAA_FIXTURE_MATCH_AMBIGUOUS", "IDDAA_LEAGUE_IDENTITY_CONFLICT",
            "IDDAA_QUOTE_CHECK_IDDAA_TOTAL_LINE_INVALID", "IDDAA_QUOTE_CHECK_KEYERROR"),
        "IDDAA (erişim/işlem hatası — teklif doğrulanmadı)": (
            "IDDAA_HTTP_403_ACCESS_DENIED", "IDDAA_HTTP_429_RATE_LIMITED", "IDDAA_HTTP_401_AUTHENTICATION_FAILED",
            "IDDAA_HTTP_ERROR", "IDDAA_SOURCE_RESPONSE_INVALID", "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE",
            "IDDAA_LOCAL_ARCHIVE_CAPACITY", "IDDAA_SCHEMA_OR_TRANSPORT_ERROR_KEYERROR", "IDDAA_UNEXPECTED_RUNTIMEERROR"),
    }

    def test_each_known_code_gets_its_group_label_in_both_lines_and_is_not_a_data_source(self):
        for label, codes in self.GROUPS.items():
            for code in codes:
                with self.subTest(code=code):
                    inventory, pool, delivered = self.lines(self.snap(code))
                    self.assertIn(f"4 kaynak · ESPN, API_SPORTS, THE_ODDS_API, {label} (sayım üst sınırı 16)", inventory)
                    self.assertIn(f"SOURCE_INVENTORY_ONLY | 4 kaynak · ESPN, API_SPORTS, THE_ODDS_API, {label} · "
                                  "veri vermeyenler dahil; bağımsız doğrulama değildir", pool)
                    self.assertEqual(delivered, "Veri veren kaynaklar: 2 · EUROLEAGUE_LIVE (geçmiş), ESPN (piyasa) · "
                                                "farklı veri türleri; bağımsız piyasa sağlayıcısı: 1")

    def test_not_read_ambiguous_legacy_or_unknown_codes_add_nothing(self):
        for code in ("NOT_CONFIGURED", "IDDAA_REQUEST_CONTEXT_INVALID", "IDDAA_COOLDOWN_OR_BUSY",
                     "IDDAA_PREMATCH_CUTOFF", "IDDAA_NO_EXACT_FIXTURE", "IDDAA_NO_VERIFIED_EXACT_QUOTE",
                     "IDDAA_COMPARISON_INDEX_NOT_INSTALLED", "IDDAA_SOMETHING_NEW", "IDDAA_HTTP_",
                     "IDDAA_QUOTE_CHECK_", "iddaa_http_403", "IDDAA_HTTP_<b>", "", None, 5, ["IDDAA_HTTP_ERROR"],
                     "IDDAA_QUOTES_VERIFIED"):
            with self.subTest(code=code):
                inventory, pool, _ = self.lines(self.snap(code))
                self.assertIn("3 kaynak · ESPN, API_SPORTS, THE_ODDS_API (sayım üst sınırı 16)", inventory)
                self.assertNotIn("IDDAA", inventory + pool)
        inventory, pool, _ = self.lines(self.snap(None, set_code=False))               # legacy: field absent
        self.assertNotIn("IDDAA", inventory + pool)

    def test_never_claims_a_new_request(self):
        for label, codes in self.GROUPS.items():
            inventory, pool, _ = self.lines(self.snap(codes[0]))
            self.assertNotIn("sorgulandı", inventory + pool)

    def test_recorded_status_label_is_kept_and_listed_iddaa_is_not_duplicated(self):
        inventory, pool, _ = self.lines(self.snap("IDDAA_TEAMS_NOT_FOUND", sources=("ESPN",),
                                                  status="SINGLE_SOURCE_UNCONFIRMED"))
        self.assertIn("Çok kaynaklı kanıt havuzu: SINGLE_SOURCE_UNCONFIRMED | 2 kaynak · ESPN, "
                      "IDDAA (bülten okundu, eşleşen veri yok)", pool)
        # İddaa already recorded (it gave quotes): no second, conflicting label
        inventory, pool, _ = self.lines(self.snap("IDDAA_TEAMS_NOT_FOUND", sources=("ESPN", "IDDAA")))
        self.assertIn("2 kaynak · ESPN, IDDAA (sayım üst sınırı 16)", inventory)
        self.assertNotIn("bülten okundu", inventory + pool)

    def test_only_a_read_iddaa_with_an_empty_recorded_inventory(self):
        inventory, pool, _ = self.lines(self.snap("IDDAA_TEAMS_NOT_FOUND", sources=()))
        self.assertIn("Sorgulanan kaynak envanteri: 1 kaynak · IDDAA (bülten okundu, eşleşen veri yok) "
                      "(sayım üst sınırı 16)", inventory)
        inventory, _, _ = self.lines(self.snap("NOT_CONFIGURED", sources=()))
        self.assertEqual(inventory, "Sorgulanan kaynak envanteri: VERİ YOK · veri vermeyenler dahil; "
                                    "bağımsız doğrulama değildir")

    def test_rendering_does_not_change_the_record(self):
        from core.team_identity import digest
        snap = self.snap("IDDAA_TEAMS_NOT_FOUND")
        before = digest(snap)
        self.lines(snap)
        self.assertEqual(digest(snap), before)


class LabelCleanupTests(unittest.TestCase):
    def test_odds_api_status_is_named_and_fallback_shown_only_on_auth_failure(self):
        market = _sections(iddaa_snapshot(), TIMELINE)["market"]
        self.assertIn("The Odds API durumu: LEAGUE_NOT_AVAILABLE_FROM_PROVIDER", market)
        self.assertNotIn("sağlayıcı durumu:", market)
        self.assertNotIn("yedek anahtar durumu", market)
        self.assertNotIn("Kimlik doğrulama yedeği", market)

    def test_roster_not_configured_is_stated_plainly_and_nba_pdf_lines_only_for_nba(self):
        roster = _sections(iddaa_snapshot(), TIMELINE)["roster"]
        self.assertIn("Kadrolar: bu lig için kadro/sakatlık kaynağı bağlı değil · oyuncu verisi toplanmadı "
                      "(ROSTER_SOURCE_NOT_CONFIGURED_FOR_LEAGUE)", roster)
        self.assertNotIn("COMPLETED", roster)
        self.assertNotIn("Resmî PDF", roster)
        self.assertNotIn("Resmî kaynak aşaması", roster)
        nba = iddaa_snapshot(league="NBA")
        nba["roster_evidence"]["status"] = "CURRENT_SOURCE_OBSERVATIONS"
        nba_roster = _sections(nba, TIMELINE)["roster"]
        self.assertIn("Resmî PDF: PDF_NOT_REACHED", nba_roster)
        self.assertIn("Kadrolar: COMPLETED | CURRENT_SOURCE_OBSERVATIONS", nba_roster)

    def test_archive_stamp_is_shown_in_the_archive_section_not_repeated_in_audit(self):
        sections = _sections(iddaa_snapshot(), TIMELINE)
        self.assertNotIn("İlk kalıcı arşiv", sections["audit"])
        self.assertIn("🗃 İlk Tahmin — Arşiv bölümünde", sections["audit"])
        self.assertIn("Snapshot SHA-256: ", sections["audit"])
        self.assertIn("İlk kalıcı arşiv: 23.12.2026 19:27:43 TSİ", sections["archive"])
        self.assertIn("Arşiv commit makbuzu: DOĞRULANDI", _five_card_blocks(iddaa_snapshot(), TIMELINE)[4])

    def test_safety_labels_are_preserved(self):
        cards = _five_card_blocks(iddaa_snapshot(), TIMELINE)
        market = _sections(iddaa_snapshot(), TIMELINE)["market"]
        self.assertIn("Piyasa: TEK KAYNAK", cards[3])
        self.assertIn("NOT_CALIBRATED", cards[3])
        self.assertIn("LEAN — PLAY DEĞİL", market)
        self.assertIn("Bu farklar kalibre bahis olasılığı veya PLAY sinyali değildir.", market)
        self.assertNotIn("PLAY —", " ".join(cards))


if __name__ == "__main__":
    unittest.main()


class DeliveredMeaningTests(unittest.TestCase):
    def test_count_is_distinct_upstreams_with_roles_not_independent_market_providers(self):
        card5 = _five_card_blocks(iddaa_snapshot(), TIMELINE)[4]
        self.assertIn("farklı veri türleri; bağımsız piyasa sağlayıcısı: 1", card5)
        two_books = iddaa_snapshot()
        two_books["market_snapshot"].append({"payload": dict(source_provider="ESPN", period="FULL", market="TOTAL",
                                                             line=173.5, fixture_id="fx", fixture_start_utc=2000)})
        self.assertIn("Veri veren kaynaklar: 3 · EUROLEAGUE_LIVE (geçmiş), IDDAA (piyasa), ESPN (piyasa)"
                      " · farklı veri türleri; bağımsız piyasa sağlayıcısı: 2",
                      _five_card_blocks(two_books, TIMELINE)[4])
        history_only = iddaa_snapshot()
        history_only["market_snapshot"] = []
        self.assertIn("Veri veren kaynaklar: 1 · EUROLEAGUE_LIVE (geçmiş) · farklı veri türleri; bağımsız piyasa sağlayıcısı: 0",
                      _five_card_blocks(history_only, TIMELINE)[4])


class LegacyArchiveTests(unittest.TestCase):
    """Older records: missing or inconsistent fields must never be completed into a direction."""

    def assert_no_direction(self, snap):
        cards = _five_card_blocks(snap, TIMELINE)
        market = _sections(snap, TIMELINE)["market"]
        for text in (cards[0], cards[3], market):
            self.assertFalse(any(phrase in text for phrase in DIRECTION_PHRASES))
            self.assertNotIn("Yön: model toplamı çizgiyle eşit", text)
            self.assertNotIn("Piyasa (IDDAA) ", text)
        self.assertIn("Toplam çizgisi/farkı: VERİ YOK", cards[3])

    def test_record_without_a_recorded_market_total(self):
        snap = iddaa_snapshot()
        del snap["prediction"]["multilayer"]["market_decision"]["market_total"]
        self.assert_no_direction(snap)

    def test_record_without_multilayer_or_decision(self):
        snap = iddaa_snapshot()
        del snap["prediction"]["multilayer"]
        self.assert_no_direction(snap)
        snap = iddaa_snapshot()
        snap["prediction"]["multilayer"] = {}
        self.assert_no_direction(snap)

    def test_recorded_total_without_any_quote(self):
        snap = iddaa_snapshot()
        snap["market_snapshot"] = []
        self.assert_no_direction(snap)
        snap = iddaa_snapshot()
        snap.pop("market_snapshot")
        self.assert_no_direction(snap)

    def test_recorded_total_not_backed_by_this_records_quotes(self):
        snap = iddaa_snapshot()
        snap["prediction"]["multilayer"]["market_decision"]["market_total"] = 180.0   # quotes say 173.5
        self.assert_no_direction(snap)

    def test_quote_without_numeric_line_or_missing_model_total(self):
        snap = iddaa_snapshot()
        snap["market_snapshot"][0]["payload"]["line"] = None
        self.assert_no_direction(snap)
        snap = iddaa_snapshot()
        snap["prediction"]["total"] = None
        self.assert_no_direction(snap)

    def test_legacy_state_without_line_consensus_falls_back_without_direction(self):
        snap = iddaa_snapshot()
        snap["evidence_diagnostics"]["market"]["market_state"] = {}
        snap["prediction"]["multilayer"]["market_decision"].pop("market_status")
        self.assert_no_direction(snap)

    def test_legacy_snapshot_without_diagnostics_renders_without_error(self):
        snap = iddaa_snapshot()
        snap.pop("evidence_diagnostics")
        cards = _five_card_blocks(snap, TIMELINE)
        self.assertIn("Veri veren kaynaklar: 1 · IDDAA (piyasa)", cards[4])
        self.assertIn("Sorgulanan kaynak envanteri: VERİ YOK", cards[4])
        _sections(snap, TIMELINE)


class PairedLegacyTests(unittest.TestCase):
    def setUp(self):
        known = known_roster()                   # subject here: the market text, with the roster list known
        known.start(); self.addCleanup(known.stop)

    def test_paired_record_detail_adds_direction_only_when_quote_backed(self):
        snap = iddaa_snapshot()
        snap["prediction"]["multilayer"]["market_decision"].update(market_verified=True, market_total=173.5, market_spread=-8.5,
                                                                market_implied_home_margin=8.5)
        self.assertIn("Fark +2.57 · Yön: model toplamı çizginin üstünde", _sections(snap, TIMELINE)["market"])
        snap["market_snapshot"] = [q for q in snap["market_snapshot"] if q["payload"]["market"] != "TOTAL"]
        market = _sections(snap, TIMELINE)["market"]
        self.assertIn("Toplam · Model 176.07 | Piyasa medyanı 173.50", market)
        self.assertFalse(any(phrase in market for phrase in DIRECTION_PHRASES))


class CardRosterLimitTests(unittest.TestCase):
    """25.12 Timberwolves–Thunder: pool 9, card showed 8 and said nothing about Cason Wallace."""

    PLAYERS = [("Donte DiVincenzo", "MIN"), ("Terrence Shannon Jr.", "MIN"), ("Bones Hyland", "MIN"),
               ("Joan Beringer", "MIN"), ("Jaylin Williams", "OKC"), ("Ajay Mitchell", "OKC"),
               ("Jalen Williams", "OKC"), ("Thomas Sorber", "OKC"), ("Cason Wallace", "OKC")]

    def snap(self, players, records=()):
        snap = iddaa_snapshot()
        snap["roster_evidence"]["pre_signals"] = [
            {"player": name, "team_abbreviation": team, "status": "OUT", "sources": ["ESPN"],
             "source_status": "SINGLE_SOURCE_UNCONFIRMED", "delta_seconds": 24782} for name, team in players]
        snap["roster_evidence"]["records"] = list(records)
        return snap

    def card5(self, snap):
        return _five_card_blocks(snap, TIMELINE)[4]

    def test_the_live_case_names_the_hidden_pre_signal(self):
        snap = self.snap(self.PLAYERS)
        card5 = self.card5(snap)
        self.assertEqual(card5.count("Ön Sinyal · "), 8)
        self.assertNotIn("Ön Sinyal · Cason Wallace", card5)
        self.assertIn("Gösterilen ön sinyal 8/9 · gösterilmeyen 1: Cason Wallace (OKC) · tamamı KADRO bölümünde"
                      " · model etkisi YOK", card5)
        self.assertIn("model_input=False", card5)

    def test_the_detail_section_shows_every_pre_signal(self):
        many = [(f"Player {i:02d}", "AAA") for i in range(15)]
        roster = _sections(self.snap(many), TIMELINE)["roster"]
        self.assertEqual(roster.count("ÖN SİNYAL · "), 15)
        self.assertIn("ÖN SİNYAL · Player 14 (AAA)", roster)
        self.assertEqual(roster.count("model etkisi YOK"), 15)

    def test_at_most_five_names_then_plus_n(self):
        many = [(f"Player {i:02d}", "AAA") for i in range(15)]
        card5 = self.card5(self.snap(many))
        self.assertIn("Gösterilen ön sinyal 8/15 · gösterilmeyen 7: Player 08 (AAA), Player 09 (AAA), "
                      "Player 10 (AAA), Player 11 (AAA), Player 12 (AAA) +2 · tamamı KADRO bölümünde", card5)
        self.assertNotIn("Player 13", card5)

    def test_no_notice_when_everything_fits(self):
        for n in (0, 1, 8):
            with self.subTest(n=n):
                card5 = self.card5(self.snap(self.PLAYERS[:n]))
                self.assertNotIn("Gösterilen ön sinyal", card5)
                self.assertNotIn("gösterilmeyen", card5)
                self.assertEqual(card5.count("Ön Sinyal · "), n)

    def test_records_beyond_the_card_limit_are_counted_separately(self):
        records = [{"player_name": f"Record {i}", "status": "OUT", "source": "ESPN"} for i in range(4)]
        card5 = self.card5(self.snap(self.PLAYERS[:6], records))
        self.assertEqual(card5.count("Ön Sinyal · "), 6)
        self.assertEqual(card5.count("Oyuncu: Record"), 2)
        self.assertIn("kart sınırı nedeniyle gösterilmeyen kadro kaydı: 2 · model etkisi YOK", card5)
        self.assertNotIn("Gösterilen ön sinyal", card5)
        card5 = self.card5(self.snap(self.PLAYERS, records))
        self.assertIn("Gösterilen ön sinyal 8/9 · gösterilmeyen 1: Cason Wallace (OKC) · tamamı KADRO bölümünde · "
                      "kart sınırı nedeniyle gösterilmeyen kadro kaydı: 4 · model etkisi YOK", card5)

    def test_a_record_repeating_a_hidden_pre_signal_is_not_counted_as_a_separate_record(self):
        records = [{"player_name": "Cason Wallace", "status": "OUT", "source": "ESPN"}]
        card5 = self.card5(self.snap(self.PLAYERS, records))
        self.assertNotIn("kadro kaydı", card5)
        self.assertNotIn("Oyuncu: Cason Wallace", card5)

    def test_hidden_names_are_escaped(self):
        players = self.PLAYERS[:8] + [("<b>X</b>", "<i>")]
        card5 = self.card5(self.snap(players))
        self.assertIn("gösterilmeyen 1: &lt;b&gt;X&lt;/b&gt; (&lt;i&gt;)", card5)
        self.assertNotIn("<b>X</b>", card5)

    def test_rendering_does_not_change_the_record(self):
        from core.team_identity import digest
        snap = self.snap(self.PLAYERS)
        before = digest(snap)
        self.card5(snap)
        _sections(snap, TIMELINE)
        self.assertEqual(digest(snap), before)


class MalformedRosterRowTests(unittest.TestCase):
    """A stored roster row that is not a dict must not crash the whole /analyze reply; it is
    counted and shown, never rendered or dropped silently."""

    GOOD = {"player": "Cason Wallace", "team_abbreviation": "OKC", "status": "OUT", "sources": ["ESPN"],
            "source_status": "SINGLE_SOURCE_UNCONFIRMED", "delta_seconds": 1}

    def render(self, pre_signals, records):
        snap = iddaa_snapshot()
        snap["roster_evidence"]["pre_signals"] = pre_signals
        snap["roster_evidence"]["records"] = records
        return _five_card_blocks(snap, TIMELINE)[4], _sections(snap, TIMELINE)["roster"], snap

    def test_rows_of_another_shape_are_counted_not_rendered(self):
        card5, roster, _ = self.render([dict(self.GOOD), "x", None], ["not-a-record", 5,
                                       {"player_name": "Record A", "status": "OUT", "source": "ESPN"}])
        self.assertEqual(card5.count("Ön Sinyal · "), 1)
        self.assertIn("Oyuncu: Record A · OUT", card5)
        self.assertIn("Geçersiz biçimli kayıt gösterilmedi: ön sinyal 2 · kadro 2 · model etkisi YOK", card5)
        self.assertEqual(roster.count("ÖN SİNYAL · "), 1)
        self.assertIn("Ön sinyal havuzu: 1 |", roster)
        self.assertIn("Geçersiz biçimli ön sinyal kaydı: 2 · gösterilmedi, sayılmadı · model etkisi YOK", roster)
        self.assertIn("model_input=False", card5)

    def test_a_container_of_another_shape_does_not_crash(self):
        for value in ("text", 5, {"a": 1}):
            with self.subTest(value=value):
                card5, roster, _ = self.render(value, value)
                self.assertIn("Geçersiz biçimli kayıt gösterilmedi: ön sinyal 1 · kadro 1", card5)
                self.assertIn("Geçersiz biçimli ön sinyal kaydı: 1", roster)
                self.assertIn("Oyuncu / ön sinyal kaydı: VERİ YOK", card5)

    def test_source_names_of_another_shape_do_not_crash(self):
        odd = [dict(self.GOOD, sources=["ESPN", None, 3]), dict(self.GOOD, player="B", sources="ESPN"),
               dict(self.GOOD, player="C", sources=None)]
        card5, roster, _ = self.render(odd, [])
        self.assertIn("kaynak ESPN, None, 3", card5)
        self.assertIn("Ön Sinyal · B (OKC) · OUT · SINGLE_SOURCE_UNCONFIRMED · kaynak VERİ YOK", card5)
        self.assertEqual(roster.count("ÖN SİNYAL · "), 3)

    def test_valid_rows_render_exactly_as_before_and_nothing_extra_appears(self):
        card5, roster, _ = self.render([dict(self.GOOD)], [])
        self.assertIn("Ön Sinyal · Cason Wallace (OKC) · OUT · SINGLE_SOURCE_UNCONFIRMED · kaynak ESPN · "
                      "model etkisi YOK", card5)
        self.assertIn("ÖN SİNYAL · Cason Wallace (OKC) | OUT | SINGLE_SOURCE_UNCONFIRMED | kaynak ESPN | Δt 1 sn | "
                      "model etkisi YOK", roster)
        self.assertNotIn("Geçersiz biçimli", card5 + roster)
        card5, roster, _ = self.render([], [])
        self.assertNotIn("Geçersiz biçimli", card5 + roster)

    def test_whole_presentation_survives_and_the_record_is_unchanged(self):
        from core.team_identity import digest
        from hybrid_engine.universal_premium_ui import present
        snap = iddaa_snapshot()
        snap["roster_evidence"]["pre_signals"] = ["x", dict(self.GOOD)]
        snap["roster_evidence"]["records"] = [None]
        before = digest(snap)
        cache = {}
        present({"status": "ANALYSIS_OK", "snapshot": snap, "html": "old"}, cache, 123)
        entry = next(iter(cache.values()))
        self.assertIn("Geçersiz biçimli kayıt gösterilmedi", entry["summary"])
        self.assertEqual(digest(snap), before)
