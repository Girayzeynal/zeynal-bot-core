"""Faz 3.1 offline component measurement: hand-computed formulas and the assumed-runner wiring."""
from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from hybrid_engine import component_ablation as ca
from hybrid_engine.data import Abstain
from hybrid_engine.distributions import Forecast
import tests.test_faz3_assumed_research as faz30
import run_faz3_walkforward as rr

T0 = 1_790_000_000


def q(total):
    base = total // 4
    return [base + (1 if i < total % 4 else 0) for i in range(4)]


def game(i, home, away, hs, as_):
    return dict(league='NBA', fixture_id=f'g{i}', fixture_start_utc=T0 + i * 3600, home_team_id=home, away_team_id=away,
                periods=dict(home=q(hs), away=q(as_)))


# X beats Z at home 100-90 six times; Z hosts W six times and loses 110-124.
HISTORY = [game(i, 'X', 'Z', 100, 90) for i in range(6)] + [game(6 + i, 'Z', 'W', 110, 124) for i in range(6)]
START = T0 + 100 * 3600
FEATURES = dict(home=dict(quarters_for=[25.0] * 4, quarters_against=[26.0] * 4),
                away=dict(quarters_for=[27.0] * 4, quarters_against=[24.0] * 4))


def cut(history=HISTORY, league='NBA', start=START):
    return SimpleNamespace(target=dict(league=league, home_team_id='X', away_team_id='W', fixture_start_utc=start),
                           history=history, features=FEATURES)


class FormulaTests(TestCase):
    """League mean 106; observed home margin -2 over 12 games; Z's rates without X: 110/124, without W: 90/100."""

    def setUp(self):
        self.means, self.stds, self.context = ca.variant_means(cut(), (1.5, -2.0))

    def close(self, got, want):
        np.testing.assert_allclose(got, want, atol=1e-9)

    def test_context(self):
        self.close([self.context['league_mean'], self.context['observed_home_margin']], [106.0, -2.0])
        self.close(self.context['home_advantage'], (100 * 2.5 + 12 * -2.0) / 112)

    def test_base_is_the_production_formula_plus_rest(self):
        self.close(self.means['ABL_BASE'], [(100 + 110) / 2 + 1.5, (124 + 90) / 2 - 2.0])

    def test_home_advantage_splits_evenly(self):
        H = self.context['home_advantage']
        self.close(self.means['ABL_HOME'], [105 + 1.5 + H / 2, 107 - 2.0 - H / 2])

    def test_sos_uses_opponent_rates_without_games_against_the_team(self):
        # X: 100 + (106-124) = 82 for, 90 + (106-110) = 86 against; W: 124 + (106-100) = 130, 110 + (106-90) = 126.
        self.close(self.means['ABL_SOS'], [(82 + 126) / 2 + 1.5, (130 + 86) / 2 - 2.0])

    def test_shrink_pulls_six_games_toward_the_league_mean_with_ten_pseudo_games(self):
        s = lambda v: (6 * v + 10 * 106) / 16
        self.close(self.means['ABL_SHRINK'], [(s(100) + s(110)) / 2 + 1.5, (s(124) + s(90)) / 2 - 2.0])

    def test_combined_is_sos_then_shrink_then_home(self):
        s = lambda v: (6 * v + 10 * 106) / 16
        H = self.context['home_advantage']
        self.close(self.means['ABL_COMBINED'], [(s(82) + s(126)) / 2 + 1.5 + H / 2, (s(130) + s(86)) / 2 - 2.0 - H / 2])

    def test_score_spread_is_the_last_ten_points_for(self):
        self.close(self.stds, [0.0, 0.0])

    def test_window_is_the_last_ten_games_in_time_order(self):
        older = [game(100 + i, 'X', 'Z', 150, 50) for i in range(5)]
        for row in older:
            row['fixture_start_utc'] = T0 - (i := int(row['fixture_id'][1:])) * 3600
        means, _, _ = ca.variant_means(cut(HISTORY + older), (0.0, 0.0))
        raw = ca.components(cut(HISTORY + older))['teams']['home']
        self.assertEqual(raw['n'], 10)                                   # 6 recent + 4 of the 5 old games
        self.close(raw['points_for'], (6 * 100 + 4 * 150) / 10)

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, 'ABLATION_HISTORY_AFTER_CUTOFF'):
            ca.components(cut(start=T0 + 11 * 3600))
        with self.assertRaisesRegex(Abstain, 'ABLATION_INSUFFICIENT_TEAM_HISTORY'):
            ca.components(cut(HISTORY[1:]))
        with self.assertRaisesRegex(Abstain, 'ABLATION_HOME_ADVANTAGE_PRIOR_NOT_DECLARED'):
            ca.variant_means(cut(league='EUROLEAGUE'), (0.0, 0.0))


class ForecastTests(TestCase):
    def history_with_spread(self):
        rows = [game(i, 'X', 'Z', 100 + (i % 3) * 4, 90) for i in range(6)] + [game(6 + i, 'Z', 'W', 110, 124 - (i % 2) * 6) for i in range(6)]
        return rows

    def reference(self, history, shift=0.0, rest=(1.5, -2.0), recorded_rest=None):
        means, _, _ = ca.variant_means(cut(history), rest)
        quarters = np.array([[means['ABL_BASE'][0] / 4 + shift, means['ABL_BASE'][1] / 4]] * 4)
        recorded = rest if recorded_rest is None else recorded_rest
        meta = dict(rest_adjustment=dict(home=dict(score_delta=recorded[0]), away=dict(score_delta=recorded[1])))
        return Forecast('PRODUCTION_V1', quarters, metadata=meta)

    def test_every_variant_shares_one_law_and_differs_only_in_means(self):
        history = self.history_with_spread()
        forecasts, seconds = ca.ablation_forecasts(cut(history), self.reference(history))
        self.assertEqual(tuple(forecasts), ca.VARIANTS + ca.PREDECLARED)
        self.assertGreaterEqual(seconds, 0)
        means, stds, _ = ca.variant_means(cut(history), (1.5, -2.0))
        for name, f in forecasts.items():
            self.assertEqual(f.metadata['latent_normal_locations'], means[name])
            np.testing.assert_allclose(f.law.stds if hasattr(f.law, 'stds') else stds, stds)
            self.assertEqual(f.metadata['method'], 'ANALYTIC')
            self.assertEqual(f.metadata['constants_declared'], 'BEFORE_ANY_RUN_NOT_TUNED_ON_EVALUATED_GAMES')

    def test_base_must_reproduce_production(self):
        history = self.history_with_spread()
        with self.assertRaisesRegex(Abstain, 'ABLATION_BASE_DOES_NOT_REPRODUCE_PRODUCTION'):
            ca.ablation_forecasts(cut(history), self.reference(history, shift=0.01))
        with self.assertRaisesRegex(Abstain, 'ABLATION_BASE_DOES_NOT_REPRODUCE_PRODUCTION'):
            ca.ablation_forecasts(cut(history), self.reference(history, recorded_rest=(0.0, 0.0)))   # rest is read, not assumed

    def test_missing_reference_or_zero_spread_abstains(self):
        with self.assertRaisesRegex(Abstain, 'ABLATION_REFERENCE_UNAVAILABLE'):
            ca.ablation_forecasts(cut(), None)
        with self.assertRaisesRegex(Abstain, 'ABLATION_NO_OBSERVED_SCORE_DISPERSION'):
            ca.ablation_forecasts(cut(), self.reference(HISTORY))


class RunnerWiringTests(TestCase):
    """Same 32-day synthetic season as the Faz 3.0 tests; their own tests are not collected again here."""
    setUpClass = classmethod(faz30.AssumedRunnerTests.setUpClass.__func__)
    tearDownClass = classmethod(faz30.AssumedRunnerTests.tearDownClass.__func__)

    def cohort_report(self):
        return self.report['cohorts']['NBA 2026/2027']

    def test_components_are_measured_on_the_reference_games(self):
        c = self.cohort_report()
        a = c['component_ablation']
        self.assertEqual(a['status'], 'MEASURED_UNDER_ASSUMPTION')
        self.assertEqual(set(a['metrics']), set(ca.VARIANTS))
        self.assertEqual(a['common_games'], len(c['model_rows']['PRODUCTION_V1']))
        self.assertEqual(a['not_measured'], {'TEMPO': 'NOT_MEASURABLE_NO_POSSESSION_DATA'})
        self.assertEqual(set(a['paired_vs_base']), set(ca.VARIANTS) - {'ABL_BASE'})
        self.assertFalse([k for k in c['abstentions'] if k.startswith('ABLATION:ABLATION_BASE')])
        base = {r['fixture_id']: r['prediction'] for r in c['model_rows']['ABL_BASE']}
        for r in c['model_rows']['PRODUCTION_V1']:                  # same team means up to rounding of the law
            self.assertAlmostEqual(base[r['fixture_id']]['total'], r['prediction']['total'], delta=0.05)

    def test_components_stay_out_of_selection_and_the_faz30_tables(self):
        c = self.cohort_report()
        for name in ca.VARIANTS:
            self.assertNotIn(name, c['common_cohort_metrics'])
            self.assertNotIn(name, c['paired_vs_reference'])
            for fold in c['folds']:
                self.assertNotIn(name, fold.get('validation_candidate_mae', {}))
                self.assertNotEqual(fold.get('validation_selected'), name)

    def test_summary_table(self):
        lines = '\n'.join(rr.component_lines(self.cohort_report()['component_ablation']))
        self.assertIn('### Bileşen ölçümü (Faz 3.1, yalnızca varsayım altında)', lines)
        self.assertIn('NBA ev avantajı ön değeri 2.5, ön değer ağırlığı 100 maç, lig ortalamasına çekme 10 maç, pencere 10 maç', lines)
        for name in ca.VARIANTS:
            self.assertIn(f'| {name} |', lines)
        self.assertIn('Ölçülemeyen: TEMPO (NOT_MEASURABLE_NO_POSSESSION_DATA)', lines)
        self.assertEqual(rr.component_lines(dict(status='NOT_EVALUABLE', reason='NO_ABLATION_ROWS'))[-2],
                         'Ölçülemedi: NO_ABLATION_ROWS')

    def test_interval_text(self):
        self.assertEqual(rr._interval(dict(difference=-0.25, interval=[-0.5, 0.1])), '-0.25 [-0.50, +0.10]')
        self.assertEqual(rr._interval(dict(difference=-0.25, interval=None)), 'aralık yok')


class ComponentReportTests(TestCase):
    @staticmethod
    def summarize(rows):
        return dict(n=len(rows), team_scores=dict(mae=1.0), total=dict(mae=2.0), margin=dict(mae=3.0))

    @staticmethod
    def paired(base, candidate):
        assert [r['fixture_id'] for r in base] == [r['fixture_id'] for r in candidate]
        return dict(metrics=dict(team_mae=dict(difference=-0.1, interval=[-0.2, 0.0]),
                                 total_mae=dict(difference=-0.3, interval=[-0.6, 0.1])))

    def test_common_games_drop_a_game_any_variant_missed(self):
        rows = {n: [dict(fixture_id=f, start_utc=0) for f in ('a', 'b', 'c')] for n in ca.VARIANTS}
        rows['ABL_SOS'] = [dict(fixture_id='a', start_utc=0), dict(fixture_id='c', start_utc=0)]
        report = ca.component_report(rows, self.summarize, self.paired)
        self.assertEqual(report['common_games'], 2)
        self.assertEqual({m['n'] for m in report['metrics'].values()}, {2})

    def test_no_base_rows_is_not_evaluable(self):
        report = ca.component_report({n: [] for n in ca.VARIANTS}, self.summarize, self.paired)
        self.assertEqual((report['status'], report['reason']), ('NOT_EVALUABLE', 'NO_ABLATION_ROWS'))

    def test_table_cells_put_team_and_total_differences_in_their_columns(self):
        rows = {n: [dict(fixture_id='a', start_utc=0)] for n in ca.VARIANTS}
        lines = rr.component_lines(ca.component_report(rows, self.summarize, self.paired))
        self.assertIn('| ABL_BASE | 1 | 1.00 | 2.00 | 3.00 | yok | — | — |', lines)
        self.assertIn('| ABL_HOME | 1 | 1.00 | 2.00 | 3.00 | yok | -0.10 [-0.20, +0.00] | -0.30 [-0.60, +0.10] |', lines)


class PredeclaredTests(TestCase):
    """ABL_TOTAL_SHRINK: declared after the first run, judged only on later games."""

    def test_formula_is_shrunk_total_with_base_margin(self):
        others = [game(20 + i, 'Z', 'V', 80, 80) for i in range(6)]          # lowers the league mean only
        means, _, _ = ca.variant_means(cut(HISTORY + others), (1.5, -2.0))
        total, margin = sum(means['ABL_SHRINK']), means['ABL_BASE'][0] - means['ABL_BASE'][1]
        np.testing.assert_allclose(means['ABL_TOTAL_SHRINK'], [(total + margin) / 2, (total - margin) / 2], atol=1e-9)
        np.testing.assert_allclose(sum(means['ABL_TOTAL_SHRINK']), sum(means['ABL_SHRINK']), atol=1e-9)
        self.assertNotAlmostEqual(sum(means['ABL_TOTAL_SHRINK']), sum(means['ABL_BASE']))

    def test_declaration_is_29_december_tsi_and_not_a_main_table_variant(self):
        self.assertEqual(ca.DECLARED_AT_UTC, 1798491600)                       # 2026-12-28 21:00 UTC
        self.assertNotIn('ABL_TOTAL_SHRINK', ca.VARIANTS)

    def rows(self, starts, names=('PRODUCTION_V1', 'ABL_BASE', 'ABL_TOTAL_SHRINK')):
        return {n: [dict(fixture_id=f'f{i}', start_utc=s) for i, s in enumerate(starts)] for n in names}

    def test_only_games_at_or_after_the_declaration_count(self):
        d = ca.DECLARED_AT_UTC
        rows = self.rows([d - 1, d, d + 86400])
        report = ca.predeclared_report(rows, {'f0', 'f1', 'f2'}, ComponentReportTests.summarize, ComponentReportTests.paired)
        self.assertEqual((report['status'], report['games']), ('EVALUATED_AFTER_DECLARATION', 2))
        self.assertEqual(list(report['metrics']), ['PRODUCTION_V1', 'ABL_BASE', 'ABL_TOTAL_SHRINK'])
        self.assertEqual({m['n'] for m in report['metrics'].values()}, {2})
        self.assertEqual(list(report['paired_vs_base']), ['ABL_TOTAL_SHRINK'])

    def test_common_games_and_variant_rows_both_limit_the_set(self):
        d = ca.DECLARED_AT_UTC
        rows = self.rows([d, d + 1, d + 2])
        rows['ABL_TOTAL_SHRINK'] = rows['ABL_TOTAL_SHRINK'][:2]
        report = ca.predeclared_report(rows, {'f1', 'f2'}, ComponentReportTests.summarize, ComponentReportTests.paired)
        self.assertEqual(report['games'], 1)

    def test_no_later_games_says_so(self):
        rows = self.rows([ca.DECLARED_AT_UTC - 1])
        report = ca.predeclared_report(rows, {'f0'}, ComponentReportTests.summarize, ComponentReportTests.paired)
        self.assertEqual((report['status'], report['games']), ('NO_GAMES_AFTER_DECLARATION', 0))
        lines = rr.predeclared_lines(report)
        self.assertIn('Bildirim: 28.12.2026 21:00 UTC; varyant: ABL_TOTAL_SHRINK', lines[1])
        self.assertEqual(lines[-2], 'Bildirimden sonra ortak maç yok (NO_GAMES_AFTER_DECLARATION).')

    def test_table_after_declaration(self):
        rows = self.rows([ca.DECLARED_AT_UTC])
        lines = rr.predeclared_lines(ca.predeclared_report(rows, {'f0'}, ComponentReportTests.summarize, ComponentReportTests.paired))
        self.assertIn('| PRODUCTION_V1 (referans) | 1 | 1.00 | 2.00 | 3.00 | yok | — | — |', lines)
        self.assertIn('| ABL_BASE | 1 | 1.00 | 2.00 | 3.00 | yok | — | — |', lines)
        self.assertIn('| ABL_TOTAL_SHRINK | 1 | 1.00 | 2.00 | 3.00 | yok | -0.10 [-0.20, +0.00] | -0.30 [-0.60, +0.10] |', lines)


class PredeclaredWiringTests(TestCase):
    setUpClass = classmethod(faz30.AssumedRunnerTests.setUpClass.__func__)
    tearDownClass = classmethod(faz30.AssumedRunnerTests.tearDownClass.__func__)

    def test_synthetic_season_ends_before_the_declaration_so_nothing_is_judged(self):
        c = self.report['cohorts']['NBA 2026/2027']
        self.assertEqual(len(c['model_rows']['ABL_TOTAL_SHRINK']), len(c['model_rows']['ABL_BASE']))
        self.assertEqual(c['component_ablation']['predeclared']['status'], 'NO_GAMES_AFTER_DECLARATION')
        self.assertNotIn('ABL_TOTAL_SHRINK', c['component_ablation']['metrics'])
        self.assertNotIn('ABL_TOTAL_SHRINK', c['paired_vs_reference'])
        self.assertNotIn('ABL_TOTAL_SHRINK', c['common_cohort_metrics'])
