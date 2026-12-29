"""Faz 3.2 research: coupled vs independent single simulation (research only)."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from hybrid_engine import period_decision_layer as pdl
from hybrid_engine import simulation_comparison as sc
import tests.test_faz3_assumed_research as faz30
import run_faz3_walkforward as rr

HOME = [[25, 27, 24, 28], [30, 22, 26, 25], [27, 29, 23, 30], [24, 25, 28, 27], [29, 26, 25, 24], [26, 28, 27, 29], [28, 24, 30, 26]]
AWAY = [[22, 26, 25, 27], [27, 25, 24, 28], [24, 23, 29, 26], [26, 28, 22, 25], [25, 24, 27, 30], [28, 27, 26, 23]]


class CovarianceTests(TestCase):
    def production_matrix(self, rho):
        captured = []
        real = pdl._cholesky

        def spy(matrix):
            captured.append([row[:] for row in matrix])
            return real(matrix)
        with patch.object(pdl, '_cholesky', spy):
            pdl.covariance_simulation([25.0] * 4, [24.0] * 4, HOME, AWAY, simulations=100, cross_team_pace_correlation=rho)
        return captured[0]

    def test_coupled_is_the_period_layer_covariance_and_independent_drops_only_the_tempo_term(self):
        for rho in (0.2, -0.3, 0.9):                                   # 0.9 is clipped to 0.35 by both
            with self.subTest(rho=rho):
                np.testing.assert_allclose(sc.covariance(HOME, AWAY, rho), self.production_matrix(rho), atol=1e-12)
        np.testing.assert_allclose(sc.covariance(HOME, AWAY, 0.0), self.production_matrix(0.0), atol=1e-12)
        cross = np.asarray(sc.covariance(HOME, AWAY, 0.0))[:4, 4:]
        self.assertTrue(np.all(cross == 0))
        self.assertFalse(np.all(np.asarray(sc.covariance(HOME, AWAY, 0.2))[:4, 4:] == 0))


class ScenarioTests(TestCase):
    def test_thresholds_cover_every_whole_point_margin_exactly_once(self):
        expected = {0: 'TEMEL_KONTROL', 6: 'TEMEL_KONTROL', 7: 'DIRENIS_SON_TOP', 12: 'DIRENIS_SON_TOP', 13: 'KOPARMA', 60: 'KOPARMA'}
        for margin, name in expected.items():
            self.assertEqual(sc.scenario(margin), name)
        for margin in range(0, 80):
            self.assertEqual(sum(lo <= margin and (hi is None or margin <= hi) for _, lo, hi in sc.SCENARIOS), 1)


class CardOutputTests(TestCase):
    def test_every_output_comes_from_the_one_sample_set(self):
        samples = np.array([[30, 25, 25, 20, 25, 25, 25, 25],      # 100-100 tie
                            [30, 30, 30, 30, 25, 25, 25, 25],      # 120-100, margin 20
                            [20, 20, 20, 20, 25, 25, 25, 30],      # 80-105, margin -25
                            [26, 26, 26, 26, 25, 25, 25, 25]])     # 104-100, margin 4
        out = sc.card_outputs(samples)
        self.assertEqual(out['simulations'], 4)
        self.assertEqual(out['scores'], [101.0, 101.25])
        self.assertAlmostEqual(sum(out['quarters']['home']), out['scores'][0])
        self.assertAlmostEqual(sum(out['halves']['away']), out['scores'][1])
        self.assertEqual(out['winner'], [0.5, 0.25, 0.25])
        self.assertEqual(out['scenario_shares'], {'TEMEL_KONTROL': 0.5, 'DIRENIS_SON_TOP': 0.0, 'KOPARMA': 0.5})
        totals = samples.sum(axis=1)
        self.assertEqual(out['total_quantiles']['p50'], float(np.quantile(totals, .5)))
        self.assertEqual(out['margin_quantiles']['p05'], float(np.quantile(samples[:, :4].sum(1) - samples[:, 4:].sum(1), .05)))

    def test_draws_are_fixed_per_game_and_scores_are_whole_non_negative_points(self):
        np.testing.assert_array_equal(sc.draws('g1', 50), sc.draws('g1', 50))
        self.assertFalse(np.array_equal(sc.draws('g1', 50), sc.draws('g2', 50)))
        q = sc.simulate(np.full(8, 1.0), sc.covariance(HOME, AWAY, 0.2), sc.draws('g1', 2000))
        self.assertEqual(q.dtype.kind, 'i')
        self.assertGreaterEqual(q.min(), 0)


class CompareGameTests(TestCase):
    def test_options_share_one_draw_matrix_and_differ_only_in_the_tempo_term(self):
        means = np.array([27.0, 26.0, 27.5, 26.5, 26.0, 27.0, 26.5, 27.5])
        x = dict(means=means, home_vectors=HOME, away_vectors=AWAY, pace_correlation=0.3, pace_method='TEST')
        cut = SimpleNamespace(target=dict(fixture_id='g9', fixture_start_utc=1798000000))
        row = dict(periods=dict(home=[27, 26, 28, 25], away=[25, 27, 26, 27]))
        real = sc.draws
        calls = []

        def spy(fixture_id, simulations=sc.SIMULATIONS):
            calls.append(fixture_id)
            return real(fixture_id, 3000)
        with patch.object(sc, 'inputs', return_value=x), patch.object(sc, 'draws', spy):
            out = sc.compare_game(cut, object(), row)
        self.assertEqual(calls, ['g9'])                                   # one matrix for both options
        z = real('g9', 3000)
        for option, rho in (('COUPLED', 0.3), ('INDEPENDENT', 0.0)):
            expected = sc.card_outputs(sc.simulate(means, sc.covariance(HOME, AWAY, rho), z))
            self.assertEqual(out['options'][option]['total_quantiles'], expected['total_quantiles'])
            self.assertEqual(out['options'][option]['winner'], expected['winner'])
        self.assertNotEqual(out['options']['COUPLED']['total_quantiles'], out['options']['INDEPENDENT']['total_quantiles'])
        self.assertEqual(out['actual'], [106, 105])


class ReportTests(TestCase):
    def row(self, day, actual, q, winner):
        option = dict(total_quantiles=q, winner=winner, scenario_shares={})
        return dict(start_utc=1798000000 + day * 86400, actual=actual, options={'COUPLED': option, 'INDEPENDENT': dict(option)})

    def test_coverage_uses_inclusive_bounds_and_brier_sums_three_classes(self):
        q = dict(p05=190, p25=200, p50=210, p75=220, p95=230)
        rows = [self.row(0, [110, 110], q, [0.5, 0.0, 0.5]),           # total 220: on the P75 bound, inside both
                self.row(1, [120, 115], q, [0.6, 0.1, 0.3]),           # 235: outside both
                self.row(2, [100, 95], q, [1.0, 0.0, 0.0])]            # 195: inside P05-P95 only
        rep = sc.comparison_report(rows, iterations=200)
        m = rep['metrics']['COUPLED']
        self.assertAlmostEqual(m['coverage_p25_p75']['value'], 1 / 3)
        self.assertAlmostEqual(m['coverage_p05_p95']['value'], 2 / 3)
        # 110-110 is a regulation tie (truth = middle class): 0.25 + 1 + 0.25; 120-115: 0.16 + 0.01 + 0.09; 100-95: 0.
        self.assertAlmostEqual(m['brier']['value'], (1.5 + 0.26 + 0.0) / 3)
        self.assertEqual((rep['games'], rep['day_clusters']), (3, 3))
        for metric in sc.METRICS:
            low, high = m[metric]['interval']
            self.assertLessEqual(low, m[metric]['value'])
            self.assertGreaterEqual(high, m[metric]['value'])
            self.assertEqual(rep['paired_difference_coupled_minus_independent'][metric]['value'], 0.0)

    def test_no_rows_is_not_evaluable(self):
        self.assertEqual(sc.comparison_report([])['status'], 'NOT_EVALUABLE')

    def test_history_at_or_after_tipoff_is_refused(self):
        cut = SimpleNamespace(target=dict(home_team_id='A', away_team_id='B', fixture_start_utc=100, fixture_id='x'),
                              history=[dict(fixture_id='y', fixture_start_utc=100, home_team_id='A', away_team_id='C', periods={})])
        with self.assertRaisesRegex(ValueError, 'SIMULATION_HISTORY_AFTER_CUTOFF'):
            sc._history(cut)


class RunnerWiringTests(TestCase):
    setUpClass = classmethod(faz30.AssumedRunnerTests.setUpClass.__func__)
    tearDownClass = classmethod(faz30.AssumedRunnerTests.tearDownClass.__func__)

    def test_both_options_on_the_reference_games_and_in_the_summary(self):
        c = self.report['cohorts']['NBA 2026/2027']
        comp = c['simulation_comparison']
        self.assertEqual(comp['status'], 'MEASURED_UNDER_ASSUMPTION')
        self.assertEqual(comp['games'], len(c['model_rows']['PRODUCTION_V1']))
        self.assertEqual(set(comp['metrics']), set(sc.OPTIONS))
        lines = '\n'.join(rr.simulation_lines(comp))
        self.assertIn('| Bağlı (tempo bağı) |', lines)
        self.assertIn('| Bağımsız |', lines)
        self.assertIn('TEMEL_KONTROL 0–6 · DIRENIS_SON_TOP 7–12 · KOPARMA 13+', lines)
        self.assertEqual(rr.simulation_lines(dict(status='NOT_EVALUABLE'))[1], 'Ölçülemedi: maç yok.')
