"""PR-3 (matrix 0.4, 0.6, 0.7): roster warning and suppressed position, labels and scopes, regressions.

The numeric regression compares against tests/fixtures/card_numbers_main_653bbbb.json: every number
the cards and detail sections showed on main 653bbbb for the same fixture, captured before PR-3 with
Python 3.11 and 3.13 (identical). The fixture's period sums avoid .x5 rounding boundaries, because
sum() of floats differs between Python 3.11 and 3.12+.
"""
import asyncio
import json
from collections import Counter
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from hybrid_engine import universal_premium_ui as ui
from hybrid_engine.telegram_premium_ui import page_view
from hybrid_engine.universal_premium_ui import _five_card_blocks, _sections, present
from tests.card_fixture_pr3 import PRE_SIGNALS, TIMELINE, known_roster, quote, snapshot

ROOT = Path(__file__).resolve().parents[1]
NUM = re.compile(r"[-+]?\d+(?:\.\d+)?")
GOLDEN = json.loads((ROOT / "tests/fixtures/card_numbers_main_653bbbb.json").read_text())
BETTING_WORDS = ("TARAFINDA", "taraf eğilimi", "KARAR ÖZETİ")


def render(snap):
    return _five_card_blocks(snap, TIMELINE), _sections(snap, TIMELINE)


def positions(text):
    return [phrase for phrase in ui.DIRECTION_PHRASES if phrase in text]


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


class NumberRegressionTests(TestCase):
    """Same input, same digest, same code path: no number may change."""

    def numbers(self, snap):
        cards, sections = render(snap)
        return [NUM.findall(c) for c in cards], {k: NUM.findall(sections[k]) for k in ("market", "period", "ranges")}

    def assert_card2_values_kept(self, new, old):
        """Faz 2.3: card 2 is one table, so its numbers keep their values and precision but not their order;
        only the repeated period labels (1Q..4Q written once instead of twice) may drop out."""
        values = lambda xs: Counter(x for x in xs if "." in x)
        self.assertEqual(values(new), values(old))
        labels = Counter(x for x in new if "." not in x)
        self.assertFalse(labels - Counter(x for x in old if "." not in x))

    def test_without_roster_signals_every_number_is_identical_to_main(self):
        cards, sections = self.numbers(snapshot())
        self.assert_card2_values_kept(cards[1], GOLDEN["plain"]["cards"][1])
        self.assertEqual(cards[:1] + cards[2:], GOLDEN["plain"]["cards"][:1] + GOLDEN["plain"]["cards"][2:])
        for key in ("market", "period", "ranges"):
            self.assertEqual(sections[key], GOLDEN["plain"][key], key)

    def test_with_roster_signals_only_the_warning_lines_are_added(self):
        """Kadro uyarısı (30.12.2026): card 1, card 5 and the market section gain the warning lines; without
        them every number is exactly main's."""
        cards, sections = self.numbers(snapshot(pre_signals=PRE_SIGNALS))
        gold = GOLDEN["signals"]
        self.assert_card2_values_kept(cards[1], gold["cards"][1])
        self.assertEqual(cards[2], gold["cards"][2])
        snap = snapshot(pre_signals=PRE_SIGNALS)
        added = set(re.sub(r"<[^>]+>", "", l) for l in ui._roster_warning_lines(ui._roster_warning(snap)))
        texts, sections_text = render(snap)
        for text, old in ((texts[0], gold["cards"][0]), (texts[3], gold["cards"][3]), (texts[4], gold["cards"][4]), (sections_text["market"], gold["market"])):
            rest = "\n".join(l for l in text.splitlines() if re.sub(r"<[^>]+>", "", l) not in added)
            # 02.01.2027: the player count next to the direction is the only other addition
            self.assertEqual(NUM.findall(re.sub(r"KADRO RİSKİ: \d+ oyuncu", "", rest)), old)
        for key in ("period", "ranges"):
            self.assertEqual(sections[key], gold[key], key)


class RosterWarningTests(TestCase):
    def test_uncertain_and_unidentified_players_stand_next_to_every_position(self):
        cards, sections = render(snapshot(pre_signals=PRE_SIGNALS))
        self.assertIn("<b>KADRO UYARISI:</b> QUESTIONABLE/DOUBTFUL/GTD/DAY-TO-DAY: 2 · katılımı belirlenemeyen: 1", cards[0])
        self.assertIn("Kadro: katılım doğrulanamadı · INJURY_DATA_UNVERIFIED · geri dönüşler kontrol edilmez", cards[4])
        self.assertIn("Kadro: katılım doğrulanamadı · INJURY_DATA_UNVERIFIED (ESPN tek kaynak) · geri dönüşler"
                      " kontrol edilmez", sections["market"])
        self.assertIn("oyuncu etkisi hesaplanmadı; skor, toplam, handikap ve simülasyon değişmedi (model_input=False)",
                      sections["market"])
        for text in (cards[0], cards[3], sections["market"]):
            self.assertIn(ui.DIRECTION_BELOW + " · KADRO RİSKİ: 3 oyuncu modele yansımadı", text)
            self.assertNotIn("YÖN GÖSTERİLMEZ", text)
        self.assertIn("Piyasa toplam farkı: -6.60 sayı · " + ui.DIRECTION_BELOW, cards[0])
        self.assertIn("Piyasa handikapına göre: -12.92 sayı · " + ui.MARGIN_LOWER + " · KADRO RİSKİ", cards[0])

    def test_doubtful_only_and_questionable_only_both_count_as_risk(self):
        for signal in (PRE_SIGNALS[1], PRE_SIGNALS[2]):                    # DOUBTFUL, QUESTIONABLE (option a)
            cards, _ = render(snapshot(pre_signals=[dict(signal)]))
            self.assertIn("QUESTIONABLE/DOUBTFUL/GTD/DAY-TO-DAY: 1", cards[0])
            self.assertIn(ui.DIRECTION_BELOW + " · KADRO RİSKİ: 1 oyuncu modele yansımadı", cards[0])

    def test_without_signals_positions_are_neutral_and_no_betting_vocabulary_remains(self):
        with known_roster():
            cards, sections = render(snapshot())
        self.assertIn("Piyasa toplam farkı: -6.60 sayı · " + ui.DIRECTION_BELOW, cards[0])
        self.assertIn("Piyasa handikapına göre: -12.92 sayı · " + ui.MARGIN_LOWER, cards[0])
        self.assertIn("Yön: " + ui.DIRECTION_BELOW, cards[3])
        everything = "\n".join(cards) + "\n".join(sections.values())
        for word in BETTING_WORDS:
            self.assertNotIn(word, everything)
        self.assertIn("<b>1/5 · 🏀 ANA MAÇ ÖZETİ</b>", cards[0])

    def test_single_source_signal_is_never_called_verified_and_two_sources_drop_the_single_source_note(self):
        _, sections = render(snapshot(pre_signals=PRE_SIGNALS))
        line = next(l for l in sections["market"].splitlines() if l.startswith("Kadro: "))
        self.assertIn("INJURY_DATA_UNVERIFIED (ESPN tek kaynak)", line)
        self.assertNotIn("resmî kanıt", line)
        both = [dict(PRE_SIGNALS[0], sources=["ESPN", "NBA_OFFICIAL_PDF"])]
        _, sections = render(snapshot(pre_signals=both))
        line = next(l for l in sections["market"].splitlines() if l.startswith("Kadro: "))
        self.assertIn("INJURY_DATA_UNVERIFIED (ESPN, NBA_OFFICIAL_PDF)", line)
        self.assertNotIn("tek kaynak", line)

    def test_records_repeating_a_signal_or_without_a_name_are_not_double_counted(self):
        records = [{"player_name": "Player One", "status": "OUT", "source": "ESPN"}, {"status": "OUT"}]
        cards, _ = render(snapshot(pre_signals=PRE_SIGNALS, records=records))
        self.assertIn("QUESTIONABLE/DOUBTFUL/GTD/DAY-TO-DAY: 2 · katılımı belirlenemeyen: 1", cards[0])
        cards, _ = render(snapshot(records=[{"player_name": "Solo", "status": "OUT", "source": "ESPN"}]))
        self.assertIn("katılımı belirlenemeyen: 1", cards[0])

    def test_archived_replay_follows_the_same_rule(self):
        report = {"status": "ABSTAIN", "archived_snapshot": True, "snapshot": snapshot(pre_signals=PRE_SIGNALS),
                  "html": "archived"}
        cache = {}
        result = present(report, cache, 7, TIMELINE)
        self.assertIn("KADRO UYARISI", result["html"])
        self.assertIn(ui.DIRECTION_BELOW + " · KADRO RİSKİ: 3 oyuncu modele yansımadı", result["html"])
        self.assertIn("YENİ TAHMİN ÜRETİLMEDİ · ARŞİV OKUMASI", result["html"])


class LabelTests(TestCase):
    REQUIRED = {
        0: ("LEAN — PLAY DEĞİL · NOT_CALIBRATED",),
        1: ("NOT_CALIBRATED",),
        2: ("NOT_CALIBRATED", "OUT_OF_SAMPLE_NOT_VERIFIED"),
        3: ("LEAN — PLAY DEĞİL", "NOT_CALIBRATED", "CLV_NOT_VERIFIED"),
        4: ("Kalibrasyon: NOT_CALIBRATED", "UNVERIFIED_NO_PLAYER_INPUTS"),
    }
    SECTION_REQUIRED = {
        "market": ("NOT_CALIBRATED", "CLV_NOT_VERIFIED", "LEAN — PLAY DEĞİL"),
        "audit": ("NOT_CALIBRATED", "OUT_OF_SAMPLE_NOT_VERIFIED", "CLV_NOT_VERIFIED"),
        "period": ("NOT_CALIBRATED",),
        "ranges": ("NOT_CALIBRATED",),
    }

    def test_every_card_and_section_carries_its_required_labels(self):
        for name, snap in (("plain", snapshot()), ("signals", snapshot(pre_signals=PRE_SIGNALS)),
                           ("euroleague", snapshot(league="EUROLEAGUE"))):
            cards, sections = render(snap)
            for index, labels in self.REQUIRED.items():
                for label in labels:
                    with self.subTest(snapshot=name, card=index + 1, label=label):
                        self.assertIn(label, cards[index])
            for key, labels in self.SECTION_REQUIRED.items():
                for label in labels:
                    with self.subTest(snapshot=name, section=key, label=label):
                        self.assertIn(label, sections[key])

    def test_probability_lines_name_their_kind(self):
        cards, sections = render(snapshot())
        for text in (cards[3], sections["market"]):
            lines = [l for l in text.splitlines() if "No-vig" in l]
            self.assertTrue(lines)
            for line in lines:
                self.assertIn("(piyasa olasılığı)", line)
        self.assertIn("Senaryo payları (model simülasyonu · normal süre · kalibre değil):", cards[2])

    def test_overtime_scope_is_stated_per_market(self):
        def scope(quotes):
            return next(l for l in render(snapshot(quotes=quotes))[0][0].splitlines() if l.startswith("Kapsam:"))
        overtime = [quote("IDDAA", "TOTAL", 228.5, {"over": 1.85, "under": 1.85}, include_overtime=True),
                    quote("IDDAA", "HOME_HANDICAP", -11.5, {"home": 1.85, "away": 1.85}, include_overtime=True)]
        self.assertEqual(scope(overtime), "Kapsam: model normal süre · toplam çizgisi uzatma dahil · handikap çizgisi uzatma dahil")
        regulation = [quote("IDDAA", "TOTAL", 228.5, {}, settlement_scope="REGULATION_ONLY"),
                      quote("IDDAA", "HOME_HANDICAP", -11.5, {}, include_overtime=False)]
        self.assertEqual(scope(regulation), "Kapsam: model normal süre · toplam çizgisi normal süre · handikap çizgisi normal süre")
        mixed = [quote("IDDAA", "TOTAL", 228.5, {}, include_overtime=True), quote("ESPN", "TOTAL", 228.5, {}),
                 quote("ESPN", "HOME_HANDICAP", -11.5, {})]
        self.assertEqual(scope(mixed), "Kapsam: model normal süre · toplam çizgisi uzatma kapsamı tüm tekliflerde "
                                       "doğrulanmadı · handikap çizgisi uzatma kapsamı tüm tekliflerde doğrulanmadı")
        total_only = [quote("IDDAA", "TOTAL", 228.5, {}, include_overtime=True)]
        self.assertEqual(ui._scope_line(snapshot(quotes=total_only)), "Kapsam: model normal süre · toplam çizgisi uzatma dahil")
        cards, sections = render(snapshot(quotes=overtime))
        for text in (cards[0], cards[3], sections["market"]):
            self.assertIn("Kapsam: model normal süre · toplam çizgisi uzatma dahil · handikap çizgisi uzatma dahil", text)

    def test_unrecognised_calibration_status_is_never_shown_as_calibrated(self):
        for stored in ("CALIBRATED", "calibrated", "VERIFIED", 1):
            with self.subTest(stored=stored):
                card5 = render(snapshot(calibration_status=stored))[0][4]
                self.assertIn("Kalibrasyon: NOT_CALIBRATED · kayıttaki kalibrasyon değeri tanınmadı", card5)
                self.assertNotIn("Kalibrasyon: CALIBRATED", card5)
        for stored in ("NOT_CALIBRATED", None):
            card5 = render(snapshot(calibration_status=stored))[0][4]
            self.assertIn("Kalibrasyon: NOT_CALIBRATED\n", card5)


class ProbabilityTests(TestCase):
    def test_regulation_win_tie_and_loss_probabilities_sum_to_one(self):
        from prematch_monte_carlo import PrematchMonteCarloEngine, PrematchSimulationInput
        for seed, corr in ((20261108, 0.0), (7, 0.3)):
            result = PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
                home_mean=110.25, away_mean=111.65, home_std=11.0, away_std=12.0,
                score_correlation=corr, shared_pace_std=0.0, simulations=10000, seed=seed))
            total = (result.home_regulation_win_probability + result.away_regulation_win_probability
                     + result.regulation_tie_probability)
            self.assertAlmostEqual(total, 1.0, delta=1e-9)

    def test_no_vig_removes_the_margin_and_normalises(self):
        from hybrid_engine.period_decision_layer import _no_vig_pair, market_consensus
        over, under = _no_vig_pair({"over": 1.8, "under": 2.1}, ("over",), ("under",))
        self.assertAlmostEqual(over + under, 1.0, delta=1e-12)
        self.assertAlmostEqual(over, (1 / 1.8) / (1 / 1.8 + 1 / 2.1), delta=1e-12)
        decision = market_consensus([quote("IDDAA", "TOTAL", 228.5, {"over": 1.8, "under": 2.1}),
                                     quote("ESPN", "TOTAL", 228.5, {"over": 1.9, "under": 1.9})])
        self.assertAlmostEqual(decision["p_fair_total_over"], ((1 / 1.8) / (1 / 1.8 + 1 / 2.1) + 0.5) / 2, delta=1e-12)


class MessageBudgetTests(TestCase):
    def crowded(self):
        signals = [dict(PRE_SIGNALS[0], player="Uzun İsimli Oyuncu " + "X" * 40 + f" {i}", team_abbreviation="CLE")
                   for i in range(40)]
        return snapshot(pre_signals=signals, records=[dict(player_name=f"Record {i}", status="OUT", source="ESPN")
                                                      for i in range(40)])

    def test_first_reply_and_the_summary_button_stay_within_telegram_limits(self):
        cache = {}
        result = present({"status": "ANALYSIS_OK", "snapshot": self.crowded(), "html": "x"}, cache, 7, TIMELINE)
        for part in result["html_parts"]:
            self.assertLessEqual(utf16(part), 4096)
        entry = next(iter(cache.values()))
        first, pages = page_view(entry, "summary", 0, now=0)
        self.assertEqual(pages, len(result["html_parts"]))
        for page in range(pages):
            text, _ = page_view(entry, "summary", page, now=0)
            self.assertLessEqual(utf16(text), 4096)
            self.assertEqual(text, result["html_parts"][page])
        for section in entry["sections"]:
            for page in range(len(entry["section_pages"][section])):
                self.assertLessEqual(utf16(page_view(entry, section, page, now=0)[0]), 4096)

    def test_entries_from_before_summary_pages_still_open(self):
        entry = {"summary": "eski özet", "sections": {}, "section_pages": {}}
        self.assertEqual(page_view(entry, "summary", 0, now=0), ("eski özet", 1))


class ServiceBehaviourTests(IsolatedAsyncioTestCase):
    """Current safe behaviour of the analysis service, documented before later phases change it."""

    async def run_service(self, transform=None, concurrent=1):
        from live_analysis_ledger import LiveAnalysisLedger
        from tests.test_release_integration import nba_fetcher
        from tests.test_season_archive_audit import NOW
        from verified_analysis import VerifiedAnalyzeService
        base = nba_fetcher()

        def fetch(provider, url):
            receipt = base(provider, url)
            return transform(url, receipt) if transform else receipt
        import verified_analysis
        no_market = dict(status="MARKET_EVIDENCE_UNAVAILABLE", quotes=[], rejected=0, source_pin=None)
        no_roster = dict(status="ROSTER_REVIEW_UNAVAILABLE", records=[], player_candidates=[], pre_signals=[],
                         model_input=False, source_count=0, diagnostics={})
        # No network: market and roster collection are replaced; the analysis and the ledger are real.
        with patch("time.time", return_value=NOW), TemporaryDirectory() as tmp, \
                patch.object(verified_analysis, "_collect_market_evidence", lambda *a, **k: deepcopy(no_market)), \
                patch.object(verified_analysis, "_collect_roster_evidence", lambda *a, **k: deepcopy(no_roster)):
            path = Path(tmp) / "ledger.sqlite"
            service = VerifiedAnalyzeService(LiveAnalysisLedger(path), fetch)
            results = await asyncio.gather(*[service.analyze("NBA", "2026-11-11", "SH", "Synthetic Bears")
                                             for _ in range(concurrent)], return_exceptions=True)
            import sqlite3
            with sqlite3.connect(path) as db:
                rows = db.execute("SELECT COUNT(*) FROM live_analysis_snapshots").fetchone()[0]
        return results, rows

    async def test_two_concurrent_analyses_of_one_match_write_one_seal(self):
        results, rows = await self.run_service(concurrent=2)
        self.assertEqual(rows, 1)
        ok = [r for r in results if isinstance(r, dict) and r.get("status") == "ANALYSIS_OK"]
        self.assertEqual(len(ok), 2, results)
        self.assertEqual(sorted(r.get("new_record") for r in ok), [False, True])
        self.assertEqual(ok[0]["snapshot"], ok[1]["snapshot"])

    def scoreboard_with(self, extra_event):
        def transform(url, receipt):
            document = receipt.get("document") if isinstance(receipt, dict) else None
            if "scoreboard" in url and isinstance(document, dict) and document.get("events"):
                receipt = deepcopy(receipt)
                receipt["document"]["events"].append(extra_event(deepcopy(document["events"][0])))
                from core.team_identity import digest
                receipt["document_sha256"] = digest(receipt["document"])
            return receipt
        return transform

    async def test_a_non_regular_season_row_on_the_day_stops_the_analysis_without_a_seal(self):
        # The extra row repeats the target pair on the same day as a playoff game. Since Faz 2.7a
        # non-regular rows are filtered at discovery, so this is a coded phase conflict (still no seal).
        def playoff(event):
            event["id"] = event["competitions"][0]["id"] = "401999999"
            event["season"] = {"year": 2027, "type": 3}
            return event
        results, rows = await self.run_service(self.scoreboard_with(playoff))
        self.assertEqual(rows, 0)
        self.assertEqual(results[0].get("status"), "ABSTAIN", results[0])
        self.assertIn("CONFLICTING_FIXTURE_PHASE", results[0]["html"])

    async def test_a_postponed_row_on_the_day_stops_the_analysis_without_binding_a_forecast(self):
        def postponed(event):
            event["id"] = event["competitions"][0]["id"] = "401999998"
            status = {"type": {"state": "post", "completed": False, "name": "STATUS_POSTPONED"}}
            event["status"] = deepcopy(status); event["competitions"][0]["status"] = status
            return event
        results, rows = await self.run_service(self.scoreboard_with(postponed))
        self.assertEqual(rows, 0)
        self.assertEqual(results[0].get("status"), "ABSTAIN", results[0])
        self.assertIn("Analiz durduruldu: unverified_game_status", results[0]["html"])


class Faz23LayoutTests(TestCase):
    """Faz 2.3: the gate leads card 1, card 4 is a market reference, card 5 keeps every identity label on one line."""

    def test_layout(self):
        for snap in (snapshot(), snapshot(pre_signals=PRE_SIGNALS)):
            cards, _ = render(snap)
            lines = cards[0].splitlines()
            gate = next(i for i, l in enumerate(lines) if l.startswith("Karar kapısı: LEAN — PLAY DEĞİL · NOT_CALIBRATED"))
            score = next(i for i, l in enumerate(lines) if l.startswith("<b>Beklenen skor: "))
            self.assertEqual((gate, score), (3, 4))
            self.assertTrue(lines[5].startswith("Toplam: ") and " · Ev marjı: " in lines[5])
            self.assertEqual(sum("Karar kapısı" in l for l in lines), 1)
            self.assertTrue(cards[3].startswith("<b>4/5 · 📈 PİYASA REFERANSI</b>"))
            self.assertNotIn("FİYAT FARKI", "\n".join(cards))
            identity = [l for l in cards[4].splitlines() if l.startswith("Tahmin motoru: ")]
            self.assertEqual(len(identity), 1)
            for label in ("IDENTITY_UNVERIFIED", "Model kimliği: TANIMLI DEĞİL", "LEGACY_IDENTITY", "V3.4.1 yayın durumu: NOT_READY"):
                self.assertIn(label, identity[0])
