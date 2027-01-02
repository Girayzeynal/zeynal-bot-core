"""Aday model (shadow): chance, label and the live exam whose rules were fixed before its first game."""
from datetime import date, timedelta
from pathlib import Path
from unittest import TestCase

from hybrid_engine import candidate as cd

ROOT = Path(__file__).resolve().parents[1]
NAMES = dict(home='Ev', away='Dep')


class ViewTests(TestCase):
    def test_the_numbers_are_the_measured_ones(self):
        """Changing one of these after the exam has begun would invalidate it."""
        self.assertEqual((cd.SPREAD, cd.SPREAD_NO_ROSTER, cd.SPREAD_OFFICIAL, cd.HIGH, cd.MIDDLE), (13.05, 13.45, 12.8, .8, .7))
        self.assertEqual((cd.GAMES, cd.DAYS, cd.SURE_GAMES, cd.TOLERANCE), (300, 30, 100, 8.0))

    def test_chance_side_and_absent_players(self):
        v = cd.view(10, -3, 5)
        self.assertEqual((v['margin'], v['side'], v['level'], v['roster'], v['market']), (7, 'home', 'ORTA', True, 'same'))
        self.assertAlmostEqual(v['home'], .7042, 3)
        away = cd.view(-10, 3, -5)
        self.assertAlmostEqual(v['home'] + away['home'], 1)
        self.assertEqual((away['side'], away['low'], away['high']), ('away', -v['high'], -v['low']))

    def test_labels(self):
        for margin, absence, market, level in ((12, 0, 8, 'YÜKSEK'), (12, 0, -1, 'DÜŞÜK'), (12, 0, None, 'ORTA'), (8, 0, 3, 'ORTA'),
                                               (3, 0, 3, 'DÜŞÜK'), (-12, 0, -8, 'YÜKSEK'), (12, 0, 0, 'YÜKSEK')):
            with self.subTest(margin=margin, market=market):
                self.assertEqual(cd.view(margin, absence, market)['level'], level)

    def test_the_line_says_what_is_missing(self):
        self.assertEqual(cd.line(cd.view(12, 0, 8), NAMES), '🎯 Aday tahmin (sınavda): Ev %82 ihtimalle kazanır · güven YÜKSEK')
        text = cd.line(cd.view(-12, None, 2), NAMES)
        self.assertIn('Dep %81', text)
        self.assertIn('güven DÜŞÜK (eksik oyuncu bilgisi yok, piyasa diğer takımı önde görüyor)', text)


def season(days=45, per_day=8, model=-2, rating=9, close=8, actual=lambda i: 9):
    """Notebook rows as auto_scorecard.joined gives them, their roster records and finals."""
    rows, rosters, finals = [], [], {}
    for i in range(days * per_day):
        day, start = (date(2027, 1, 5) + timedelta(days=i // per_day)).isoformat(), 1_800_000_000 + i
        rows.append(dict(game_id=str(i), day=day, start_utc=start, model=dict(margin=model), rating=dict(margin=rating), last=dict(margin=close)))
        rosters.append(dict(game_id=str(i), stage='60', start_utc=start, margin_shift=-1.0))
        finals[str(i)] = (100 + actual(i), 100)
    return rows, rosters, finals


class ExamTests(TestCase):
    good = staticmethod(lambda i: 9 if i % 4 else -3)          # the favourite wins three games in four; %73 is said

    def test_no_verdict_before_the_counts_are_reached(self):
        text = '\n'.join(cd.lines(*season(days=20, actual=self.good)))
        self.assertIn('160/300 maç · 20/30 gün · %70 üstü güven 160/100 maç', text)
        self.assertIn('ara sayılar hüküm değildir', text)
        self.assertNotIn('SONUÇ', text)
        self.assertIn('Henüz sayılan maç yok', '\n'.join(cd.lines([], [], {})))

    def test_it_is_taken_once_on_whole_days(self):
        used, complete = cd.exam(cd.exam_rows(*season(actual=self.good)))
        self.assertEqual((len(used), complete), (304, True))       # 38 whole days of eight games
        later = season(actual=lambda i: self.good(i) if i < 304 else -40)
        self.assertEqual(cd.lines(*later), cd.lines(*season(actual=self.good)))
        self.assertIn('SONUÇ: GEÇTİ', '\n'.join(cd.lines(*later)))

    def test_thirty_days_are_needed_too(self):
        used, complete = cd.exam(cd.exam_rows(*season(per_day=15, actual=self.good)))
        self.assertEqual((len(used), complete), (450, True))

    def test_every_condition_can_fail_it(self):
        cases = {'Son çizgiye': dict(model=8), 'Ev farkı hatası': dict(actual=lambda i: -2 if i % 4 else 5), '%70 üstü': dict(actual=lambda i: 9),
                 'Yüzde hatası': dict(actual=lambda i: 1 if i % 5 < 2 else -1, model=-2)}
        for name, options in cases.items():
            with self.subTest(name):
                text = '\n'.join(cd.lines(*season(**{'actual': self.good, **options})))
                self.assertIn('❌ ' + name, text)
                self.assertIn('GEÇEMEDİ', text)

    def test_which_games_count(self):
        rows, rosters, finals = season(days=1)
        del finals['1']                                            # not finished
        rows[2]['last'] = dict(margin=None)                        # no last line
        del rosters[3], rosters[0]                                 # before the first record; later without one
        used = cd.exam_rows(rows, rosters, finals)
        self.assertEqual(len(used), 5)
        self.assertAlmostEqual(sorted(u['error'] for u in used)[0], 0)        # no record: 9 points, not 8

    def test_overtime_winners_come_from_the_final_score(self):
        rows, rosters, finals = season(days=1, per_day=1)
        finals['0'] = (121, 125)
        self.assertFalse(cd.exam_rows(rows, rosters, finals)[0]['right'])


class BoundaryTests(TestCase):
    def test_nothing_sealed_knows_the_candidate(self):
        for name in ('verified_analysis.py', 'live_analysis_ledger.py', 'prematch_monte_carlo.py', 'hybrid_engine/period_decision_layer.py',
                     'hybrid_engine/player_inputs.py'):
            self.assertNotIn('candidate import', (ROOT / name).read_text(), name)
