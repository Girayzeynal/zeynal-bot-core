"""PR-6c simple baselines: hand-computed values, paired record sets, leakage guard, 1.4 display, real ledger."""
import math
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.live_evaluation as ev
from tests.test_archive_inventory import A, B, Base, payload_for
from tests.test_live_metrics_descriptive import sim
from tests.test_season_archive_audit import START


def side(pf, pa, n=10):
    return dict(n_games=n, points_for=[pf / 4] * 4, points_against=[pa / 4] * 4)


def teams(hpf=100, hpa=108, apf=112, apa=96, n=10):
    return dict(home=side(hpf, hpa, n), away=side(apf, apa, n))


def rec(fid, prediction, actual, simulation, rates=None, naive=None):
    return dict(fixture_id=fid, prediction=list(prediction), actual=list(actual), simulation=simulation,
                rates=rates, rates_code=None if rates else 'BASELINE_B_HISTORY_UNDER_30', history_n=0,
                naive=naive, naive_code=None if naive else 'NAIVE_LAST10_MISSING')


class NaiveLast10Tests(TestCase):
    def test_value_is_the_unadjusted_last10_matchup(self):
        self.assertEqual(ev.naive_last10(teams()), (((100 + 96) / 2, (112 + 108) / 2), None))

    def test_missing_and_invalid_profiles(self):
        bad = teams(); bad['home']['points_for'] = [25, 25, 25]
        nan = teams(); nan['away']['points_against'][2] = float('nan')
        boolean = teams(); boolean['home']['points_against'][0] = True
        negative = teams(); negative['away']['points_for'][1] = -1
        cases = [(None, 'NAIVE_LAST10_MISSING'), ({}, 'NAIVE_LAST10_MISSING'), (dict(home=side(1, 1)), 'NAIVE_LAST10_MISSING'),
                 (teams(n=5), 'NAIVE_LAST10_INVALID'), (teams(n=11), 'NAIVE_LAST10_INVALID'),
                 (bad, 'NAIVE_LAST10_INVALID'), (nan, 'NAIVE_LAST10_INVALID'), (boolean, 'NAIVE_LAST10_INVALID'),
                 (negative, 'NAIVE_LAST10_INVALID')]
        for value, code in cases:
            with self.subTest(code=code):
                self.assertEqual(ev.naive_last10(value), (None, code))
        self.assertIsNotNone(ev.naive_last10(teams(n=6))[0])


class LedgerRatesTests(TestCase):
    def pool(self, n, t0=1000, season='S'):
        outcomes = [0, 0, 1, 2, 2]
        return {('NBA', f'f{i}'): (season, t0 + i, outcomes[i % 5]) for i in range(n)}

    def test_thirty_earlier_matches_are_required(self):
        pool = self.pool(31)
        self.assertEqual(ev.ledger_rates(pool, 'S', 1000 + 29), (None, 29))
        rates, n = ev.ledger_rates(pool, 'S', 1000 + 30)
        self.assertEqual(n, 30)
        self.assertEqual(rates, (12 / 30, 6 / 30, 12 / 30))  # i%5: 0,1 -> home; 2 -> draw; 3,4 -> away

    def test_strictly_before_and_same_season_only(self):
        pool = self.pool(30)
        pool[('NBA', 'late')] = ('S', 5000, 2)
        pool[('NBA', 'other')] = ('T', 1, 1)
        self.assertEqual(ev.ledger_rates(pool, 'S', 5000)[1], 30)     # settled exactly at receipt: not used
        self.assertEqual(ev.ledger_rates(pool, 'S', 5001)[1], 31)


class BaselineCellTests(TestCase):
    def cell(self):
        return ev.baseline_cell([
            rec('f1', (110, 100), (100, 90), sim(.6, .1, .3), rates=(.5, .1, .4), naive=(104, 96)),
            rec('f2', (98, 104), (95, 101), sim(.5, .1, .4), rates=(.5, .1, .4), naive=(101, 100)),
            rec('f3', (105, 100), (100, 100), sim(.45, .1, .45))])          # draw; no B, no naive

    def test_home_always_accuracy(self):
        a = self.cell()['home_always']
        self.assertEqual((a['n'], a['keys'], a['model_hits'], a['baseline_hits']), (3, ['f1', 'f2', 'f3'], 1, 1))

    def test_ledger_rates_brier_and_log_loss_on_the_same_records(self):
        b = self.cell()['ledger_rates']
        self.assertEqual((b['n'], b['keys']), (2, ['f1', 'f2']))
        self.assertAlmostEqual(b['model']['brier'], (.26 + .62) / 2, places=12)
        self.assertAlmostEqual(b['baseline']['brier'], (.42 + .62) / 2, places=12)
        self.assertAlmostEqual(b['model']['log_loss'], (-math.log(.6) - math.log(.4)) / 2, places=12)
        self.assertAlmostEqual(b['baseline']['log_loss'], (-math.log(.5) - math.log(.4)) / 2, places=12)

    def test_naive_errors_and_direction_on_the_same_records(self):
        v = self.cell()['naive_last10']
        self.assertEqual((v['n'], v['keys']), (2, ['f1', 'f2']))
        self.assertEqual(v['model']['total'], dict(n=2, mae=13.0, rmse=math.sqrt((400 + 36) / 2), bias=13.0))
        self.assertEqual(v['baseline']['total'], dict(n=2, mae=7.5, rmse=math.sqrt((100 + 25) / 2), bias=7.5))
        self.assertEqual(v['model']['margin'], dict(n=2, mae=0.0, rmse=0.0, bias=0.0))
        self.assertEqual(v['baseline']['margin'], dict(n=2, mae=4.5, rmse=math.sqrt((4 + 49) / 2), bias=2.5))
        self.assertEqual((v['model']['direction_n'], v['model']['direction_misses']), (2, 0))
        self.assertEqual((v['baseline']['direction_n'], v['baseline']['direction_misses']), (2, 1))

    def test_probability_ties_pick_in_ev_beraberlik_deplasman_order(self):
        c = ev.baseline_cell([rec('f1', (100, 100), (95, 101), sim(.45, .1, .45))])     # away won
        self.assertEqual(c['home_always']['model_hits'], 0)                            # tie -> EV, a miss

    def test_zero_baseline_probability_is_floored_and_counted(self):
        c = ev.baseline_cell([rec('f1', (100, 100), (100, 100), sim(.45, .1, .45), rates=(.6, 0.0, .4))])
        b = c['ledger_rates']
        self.assertEqual(b['baseline']['floor_hits'], 1)
        self.assertAlmostEqual(b['baseline']['log_loss'], -math.log(ev.LOG_FLOOR), places=9)

    def test_exclusions_are_counted_per_comparison(self):
        self.assertEqual(self.cell()['exclusions'], {'BASELINE_B_HISTORY_UNDER_30': 1, 'NAIVE_LAST10_MISSING': 1})

    def test_invalid_model_probabilities_leave_a_and_b_but_not_naive(self):
        c = ev.baseline_cell([rec('f1', (110, 100), (100, 90), sim(.6, .1, .2), rates=(.5, .1, .4), naive=(104, 96))])
        self.assertEqual((c['home_always']['n'], c['ledger_rates']['n'], c['naive_last10']['n']), (0, 0, 1))
        self.assertEqual(c['exclusions'], {'PROBABILITY_SUM_NOT_ONE': 1})

    def test_draws_leave_direction_and_a_zero_margin_projection_is_a_miss(self):
        c = ev.baseline_cell([rec('f1', (100, 100), (100, 90), sim(), naive=(100, 100)),
                              rec('f2', (101, 100), (99, 99), sim(), naive=(101, 100))])
        v = c['naive_last10']
        self.assertEqual((v['model']['direction_n'], v['model']['direction_misses']), (1, 1))
        self.assertEqual((v['baseline']['direction_n'], v['baseline']['direction_misses']), (1, 1))


class BuildTests(TestCase):
    """Synthetic report and notes: B pool, leakage guard, version dedup, set identity."""

    def report(self, forecasts):
        return dict(forecasts=forecasts)

    def forecast(self, fid, digest, label, actual=(100, 90), season='S'):
        return dict(league='NBA', fixture_id=fid, model_digest=digest, model_version='V', season=season,
                    prediction=[105, 95], actual=None if actual is None else list(actual), label_available_utc=label)

    def note(self, receipt, last10=None):
        return dict(receipt_utc=receipt, start_utc=receipt + 3600, simulation=sim(), last10=last10)

    def test_pool_uses_only_matches_settled_before_the_commit_and_counts_each_match_once(self):
        history = [self.forecast(f'h{i}', 'a' * 64, 1000 + i) for i in range(30)]
        twin = self.forecast('h0', 'b' * 64, 1000)                        # same match, another version
        target = self.forecast('t', 'c' * 64, 9000)
        after = self.forecast('late', 'a' * 64, 5000, actual=(90, 100))  # settled after the target's commit
        notes = {('NBA', f['fixture_id'], f['model_digest']): self.note(500) for f in history + [twin, after]}
        notes[('NBA', 't', 'c' * 64)] = self.note(1030)
        out = ev.build_baselines(self.report(history + [twin, target, after]), notes)
        cell = next(c for c in out['cells'] if c['model_digest'] == 'c' * 64)
        b = cell['ledger_rates']
        self.assertEqual((b['n'], b['keys']), (1, ['t']))
        self.assertAlmostEqual(b['baseline']['brier'], 0.0, places=12)     # 30 home wins before, home won
        with patch.object(ev, 'B_MIN_HISTORY', 31):                        # h0 twin is not a 31st match
            again = ev.build_baselines(self.report(history + [twin, target, after]), notes)
        cell = next(c for c in again['cells'] if c['model_digest'] == 'c' * 64)
        self.assertEqual((cell['ledger_rates']['n'], cell['exclusions']), (0, {'BASELINE_B_HISTORY_UNDER_30': 1,
                                                                               'NAIVE_LAST10_MISSING': 1}))

    def test_a_match_settled_between_commit_and_tipoff_is_not_used(self):
        history = [self.forecast(f'h{i}', 'a' * 64, 1000 + i) for i in range(30)]
        between = self.forecast('between', 'a' * 64, 2000)             # after the commit (1030), before tip-off
        target = self.forecast('t', 'c' * 64, 9000)
        notes = {('NBA', f['fixture_id'], f['model_digest']): self.note(500) for f in history + [between]}
        notes[('NBA', 't', 'c' * 64)] = self.note(1030)                  # start_utc = 4630
        with patch.object(ev, 'B_MIN_HISTORY', 31):
            out = ev.build_baselines(self.report(history + [between, target]), notes)
        cell = next(c for c in out['cells'] if c['model_digest'] == 'c' * 64)
        self.assertEqual(cell['ledger_rates']['n'], 0)

    def test_each_league_uses_only_its_own_matches(self):
        history = [self.forecast(f'h{i}', 'a' * 64, 1000 + i) for i in range(30)]
        for f in history:
            f['league'] = 'EUROLEAGUE'
        target = self.forecast('t', 'c' * 64, 9000)
        notes = {(f['league'], f['fixture_id'], f['model_digest']): self.note(500) for f in history}
        notes[('NBA', 't', 'c' * 64)] = self.note(5000)
        out = ev.build_baselines(self.report(history + [target]), notes)
        cell = next(c for c in out['cells'] if c['model_digest'] == 'c' * 64)
        self.assertEqual(cell['ledger_rates']['n'], 0)

    def test_pending_records_are_not_scored_and_missing_result_clocks_are_counted(self):
        settled = self.forecast('s', 'a' * 64, None)
        pending = self.forecast('p', 'a' * 64, None, actual=None)
        notes = {('NBA', 's', 'a' * 64): self.note(500, teams()), ('NBA', 'p', 'a' * 64): self.note(500)}
        out = ev.build_baselines(self.report([settled, pending]), notes)
        self.assertEqual(out['pool_clock_missing'], 1)
        self.assertEqual([c['n'] for c in out['cells']], [1])
        self.assertEqual(out['cells'][0]['naive_last10']['keys'], ['s'])

    def test_a_record_without_a_note_stops(self):
        with self.assertRaisesRegex(ValueError, 'REPORT_EVALUATION_COUNT_SET_MISMATCH'):
            ev.build_baselines(self.report([self.forecast('s', 'a' * 64, 1)]), {})


class RenderTests(TestCase):
    COUNTS = dict(market={c: 0 for c in ev.MARKET_CLASSES})

    def cells(self, n, digest='a' * 64, b=True):
        records = [rec(f'f{i}', (110, 100), (100 + i % 3, 99), sim(.6, .1, .3),
                       rates=(.5, .1, .4) if b else None, naive=(104, 96)) for i in range(n)]
        c = ev.baseline_cell(records)
        c.update(league='NBA', model_digest=digest, model_version='V')
        return c

    def render(self, cells, counts=None, running='a' * 64):
        return ev.render_baselines(dict(cells=cells, pool_clock_missing=0), counts or self.COUNTS, running)

    def test_full_cell_text(self):
        text = self.render([self.cells(12)])
        self.assertTrue(text.startswith('BASİT KIYASLAR (PR-6c) · DESCRIPTIVE · NOT_CALIBRATED'))
        self.assertIn('Piyasa kıyası (1.4): VERİ YOK — bağımsız normal süre çizgisi 0 · CLV_NOT_VERIFIED', text)
        self.assertIn('  A · hep ev sahibi (doğruluk; n=12): model en olası sınıf ', text)
        self.assertIn(ev.SELECTION_BIAS_LABEL, text)
        self.assertIn('  Naif son 10 (modelin ayarsız girdisi; bağımsız model değil; n=12, eksik 0): Toplam MAE model ', text)
        self.assertIn('yön hatası model ', text)

    def test_a_below_threshold(self):
        c = self.cells(12)
        c['home_always'] = dict(n=9, keys=[], model_hits=5, baseline_hits=4)
        self.assertIn('  A · hep ev sahibi: örneklem yetersiz (n=9)', self.render([c]))

    def test_small_comparisons_and_cells(self):
        text = self.render([self.cells(12, b=False), self.cells(4, digest='b' * 64)])
        self.assertIn('  B · defter oranları: örneklem yetersiz (n=0; commit öncesi 30 maç yok: 12)', text)
        self.assertNotIn(ev.SELECTION_BIAS_LABEL, text)
        self.assertIn('… gösterilmeyen 1 eski sürüm (4 sonuçlanmış kayıt; n<10 olan 1)', text)
        self.assertNotIn('NBA·bbbbbbbb', text)

    def test_market_comparison_is_never_computed_here(self):
        counts = dict(market={**self.COUNTS['market'], 'REGULATION_INDEPENDENT': 3})
        self.assertIn('Piyasa kıyası (1.4): hesaplanmadı — bağımsız normal süre çizgisi 3; bu sürümde kıyas kodu yok',
                      self.render([self.cells(12)], counts))

    def test_running_version_without_records_and_message_limit(self):
        past = [self.cells(12, digest=f'{i:02x}' * 32) for i in range(30)]
        text = self.render(past, running='f' * 64)
        self.assertIn('ÇALIŞAN SÜRÜM ffffffff: sonuçlanmış kaydı yok.', text)
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, ev.TEXT_LIMIT)
        self.assertIn('… gösterilmeyen', text)


class EndToEndTests(Base):
    """Real temporary ledger: the sealed last-10 profile is read back and scored; B has no earlier history."""

    def test_sealed_profile_feeds_the_naive_reference(self):
        self.settle()
        p = payload_for(self.games[1], 'c' * 64)
        p['prediction'].update(home=118, away=110, simulation=sim(.7, .1, .2),
                               multilayer=dict(historical_profile=dict(teams=teams())))
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)
        report = ev.EvaluationReader(self.path).read('NBA')
        cells = {c['model_digest']: c for c in report['evaluation_baselines']['cells']}
        self.assertEqual(set(cells), {A, B, 'c' * 64})
        for digest in (A, B):                                             # fixture seals carry no profile
            self.assertEqual(cells[digest]['naive_last10']['n'], 0)
            self.assertEqual(cells[digest]['exclusions']['NAIVE_LAST10_MISSING'], cells[digest]['n'])
        new = cells['c' * 64]
        row = next(f for f in report['forecasts'] if f['model_digest'] == 'c' * 64)
        v = new['naive_last10']
        self.assertEqual(v['keys'], [row['fixture_id']])
        self.assertEqual(v['baseline']['total']['bias'], (98 + 110) - sum(row['actual']))
        self.assertEqual(v['model']['total']['bias'], (118 + 110) - sum(row['actual']))
        self.assertEqual(new['ledger_rates']['n'], 0)                     # nothing settled before the commit
        self.assertEqual(new['exclusions']['BASELINE_B_HISTORY_UNDER_30'], 1)
        self.assertEqual(ev.EvaluationReader(self.path).read('NBA')['evaluation_baselines'],
                         report['evaluation_baselines'])                  # deterministic


from tests.test_live_evaluation import Fixture as _CountsFixture  # noqa: E402  (fixture base, no tests)


class CommandTests(_CountsFixture):
    def test_production_reader_without_baselines_stops_the_reply(self):
        import asyncio
        from hybrid_engine import ledger_report_diagnostics as diag
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from tests.test_accuracy_runtime_reader import context, update
        original = ev.EvaluationReader.read

        def without(self, *a, **k):
            report = original(self, *a, **k)
            report.pop('evaluation_baselines')
            return report
        sent = []
        with self.nba_list(), patch.object(ev.EvaluationReader, 'read', without):
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        text = ''.join(sent)
        self.assertIn('Hata: REPORT_EVALUATION_COUNTS_MISSING', text)
        self.assertNotIn('BASİT KIYASLAR', text)
