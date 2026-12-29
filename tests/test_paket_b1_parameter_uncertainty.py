"""Paket B1 research: parameter uncertainty in the coupled single simulation (research only)."""
from unittest import TestCase

import numpy as np

from hybrid_engine import parameter_uncertainty as pu
from hybrid_engine import simulation_comparison as sc
from hybrid_engine.period_decision_layer import _covariance
import tests.test_faz3_assumed_research as faz30
import run_faz3_walkforward as rr

HOME = [[25, 27, 24, 28], [30, 22, 26, 25], [27, 29, 23, 30], [24, 25, 28, 27], [29, 26, 25, 24],
        [26, 28, 27, 29], [28, 24, 30, 26], [27, 26, 25, 28], [25, 29, 26, 27], [30, 25, 27, 24]]
AWAY = [[22, 26, 25, 27], [27, 25, 24, 28], [24, 23, 29, 26], [26, 28, 22, 25], [25, 24, 27, 30],
        [28, 27, 26, 23], [23, 25, 28, 26], [26, 24, 25, 29], [27, 28, 24, 25], [24, 26, 27, 28]]
X = dict(means=np.array([27.0, 26.0, 27.5, 26.5, 26.0, 27.0, 26.5, 27.5]), home_vectors=HOME, away_vectors=AWAY,
         pace_correlation=0.3)


class OptionTests(TestCase):
    def test_mean_uncertainty_is_each_teams_covariance_over_n(self):
        expected = np.zeros((8, 8))
        expected[:4, :4] = np.asarray(_covariance(HOME)) / 10
        expected[4:, 4:] = np.asarray(_covariance(AWAY)) / 10
        np.testing.assert_allclose(pu.mean_covariance(HOME, AWAY), expected + 1e-6 * np.eye(8), atol=1e-12)

    def test_coupled_is_the_production_replica_and_the_others_only_widen_it(self):
        by_option, nu = pu.samples(X, 'g1', 20000)
        self.assertEqual(nu, 9)
        reference = sc.simulate(X['means'], sc.covariance(HOME, AWAY, 0.3), sc.draws('g1', 20000))
        np.testing.assert_array_equal(by_option['COUPLED'], reference)
        var = {k: v.sum(axis=1).var() for k, v in by_option.items()}
        self.assertLess(var['COUPLED'], var['COUPLED_MEAN'])
        self.assertLess(var['COUPLED_MEAN'], var['COUPLED_MEAN_T'])
        for k, v in by_option.items():
            self.assertEqual(v.dtype.kind, 'i')
            self.assertGreaterEqual(v.min(), 0)

    def test_options_are_built_from_shared_noise_an_independent_mean_offset_and_the_t_scale(self):
        from hybrid_engine.period_decision_layer import _cholesky
        by_option, nu = pu.samples(X, 'g2', 3000)
        noise = sc.draws('g2', 3000) @ np.asarray(_cholesky(sc.covariance(HOME, AWAY, 0.3)), dtype=float).T
        offset = pu._rng('g2', 'MEAN').standard_normal((3000, 8)) @ np.asarray(
            _cholesky(pu.mean_covariance(HOME, AWAY).tolist()), dtype=float).T
        scale = np.sqrt(nu / pu._rng('g2', 'T').chisquare(nu, 3000))[:, None]
        whole = lambda v: np.rint(np.maximum(0.0, v)).astype(np.int64)
        np.testing.assert_array_equal(by_option['COUPLED_MEAN'], whole(X['means'] + offset + noise))
        np.testing.assert_array_equal(by_option['COUPLED_MEAN_T'], whole(X['means'] + offset + scale * noise))
        self.assertFalse(np.array_equal(pu._rng('g2', 'MEAN').standard_normal(8), pu._rng('g2', 'T').standard_normal(8)))


class ReportTests(TestCase):
    def test_coverage_interval_score_and_brier(self):
        q = dict(p05=190, p25=200, p50=210, p75=220, p95=230)
        option = dict(total_quantiles=q, winner=[0.6, 0.1, 0.3])
        row = dict(start_utc=1798000000, actual=[120, 115], degrees_of_freedom=9,       # total 235: outside both bands
                   options={o: option for o in pu.OPTIONS})
        scores = pu._game_scores(row, 'COUPLED')
        np.testing.assert_allclose(scores, [0, 0, 20 + 4 * 15, 40 + 20 * 5, 0.16 + 0.01 + 0.09])
        on_bound = dict(row, actual=[110, 110])                                          # 220 = P75: inside, bounds inclusive
        self.assertEqual(list(pu._game_scores(on_bound, 'COUPLED')[:2]), [1.0, 1.0])
        rep = pu.uncertainty_report([row], iterations=50)
        self.assertEqual(rep['paired_difference_minus_coupled']['COUPLED_MEAN']['brier']['value'], 0.0)
        self.assertEqual(pu.uncertainty_report([])['status'], 'NOT_EVALUABLE')


class RunnerWiringTests(TestCase):
    setUpClass = classmethod(faz30.AssumedRunnerTests.setUpClass.__func__)
    tearDownClass = classmethod(faz30.AssumedRunnerTests.tearDownClass.__func__)

    def test_three_options_on_the_reference_games_and_in_the_summary(self):
        c = self.report['cohorts']['NBA 2026/2027']
        rep = c['parameter_uncertainty']
        self.assertEqual(rep['status'], 'MEASURED_UNDER_ASSUMPTION')
        self.assertEqual(rep['games'], len(c['model_rows']['PRODUCTION_V1']))
        self.assertEqual(set(rep['metrics']), set(pu.OPTIONS))
        lines = '\n'.join(rr.uncertainty_lines(rep, c['abstentions']))
        for text in ('| Bağlı (production) |', '| + ortalama belirsizliği |', '| + ortalama ve kovaryans (t) |',
                     'Dışlanan test maçı: 0.'):
            self.assertIn(text, lines)
