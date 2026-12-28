"""Faz 3.0: PRODUCTION_V1 reference candidate equals the live projection and sees only the pre-cutoff slice."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from historical_research import historical_rows
from hybrid_engine import walkforward as wf
from hybrid_engine.data import Abstain, feature_cut
from tests.test_research_production_equivalence import NOW, cohort
from verified_analysis import project_scores


class ProductionV1Tests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.c = historical_rows(cohort())
        self.cut = feature_cut(self.c, self.c[-1][0])

    def live(self, cut):
        history = [dict(canonical_id=r['fixture_id'], start_ts_utc=r['fixture_start_utc'], home_team_id=r['home_team_id'],
                        away_team_id=r['away_team_id'], periods=r['periods'], provider_fixture_ids=r['provider_fixture_ids'])
                   for r in cut.history]
        p, _ = project_scores(deepcopy(history), cut.target['home_team_id'], cut.target['away_team_id'],
                              fixture_start_utc=cut.target['fixture_start_utc'])
        return p

    def test_equals_the_live_projection_including_the_rest_adjustment(self):
        f = wf.production_v1_forecast(self.cut)
        p = self.live(self.cut)
        np.testing.assert_array_equal(f.quarter_means, np.array([p['quarters'][s] for s in ('home', 'away')]).T)
        self.assertEqual(tuple(f.scores), (p['home'], p['away']))
        self.assertEqual(f.probabilities(), [p['simulation']['home_regulation_win_probability'],
                                             p['simulation']['regulation_tie_probability'],
                                             p['simulation']['away_regulation_win_probability']])
        self.assertEqual({k: v['score_delta'] for k, v in f.metadata['rest_adjustment'].items()},
                         {'home': -2.0, 'away': 2.0})                                 # the fixture exercises rest
        self.assertEqual(f.metadata['player_inputs'], 'NONE')

    def test_differs_from_the_research_v1_reference_by_the_rest_delta(self):
        from hybrid_engine.data import reference
        f, ref = wf.production_v1_forecast(self.cut), reference(self.cut)
        self.assertAlmostEqual(float(f.scores[0]) - ref['home'], -2.0, places=12)
        self.assertAlmostEqual(float(f.scores[1]) - ref['away'], 2.0, places=12)

    def test_no_player_inputs_are_passed(self):
        seen = {}

        def spy(*args, **kwargs):
            seen.update(kwargs, history=args[0])
            return project_scores(*args, **kwargs)
        with patch('verified_analysis.project_scores', spy):
            wf.production_v1_forecast(self.cut)
        self.assertNotIn('player_inputs', seen)
        teams = {self.cut.target['home_team_id'], self.cut.target['away_team_id']}
        self.assertNotIn('market_quotes', seen)
        self.assertEqual(seen['fixture_start_utc'], self.cut.target['fixture_start_utc'])

    def test_a_row_at_or_after_the_fixture_start_is_refused(self):
        late = dict(self.cut.history[-1], fixture_start_utc=self.cut.target['fixture_start_utc'])
        with self.assertRaisesRegex(ValueError, 'PRODUCTION_V1_HISTORY_AFTER_CUTOFF'):
            wf.production_v1_forecast(replace(self.cut, history=self.cut.history + (late,)))

    def test_a_row_available_only_after_the_cutoff_is_refused(self):
        row = dict(self.cut.history[-1], observed_at_utc=self.cut.cutoff_utc + 10, ingested_at_utc=self.cut.cutoff_utc + 10)
        with self.assertRaisesRegex(ValueError, 'PRODUCTION_V1_HISTORY_AFTER_CUTOFF'):
            wf.production_v1_forecast(replace(self.cut, history=self.cut.history[:-1] + (row,)))

    def test_other_teams_games_do_not_change_the_projection(self):
        other = dict(self.cut.history[0], fixture_id='other', home_team_id='901', away_team_id='902')
        widened = replace(self.cut, history=(other,) + self.cut.history)
        seen = {}

        def spy(history, *args, **kwargs):
            seen['ids'] = [r['canonical_id'] for r in history]
            return project_scores(history, *args, **kwargs)
        with patch('verified_analysis.project_scores', spy):
            wf.production_v1_forecast(widened)
        self.assertNotIn('other', seen['ids'])                               # like /analyze: both teams only
        a, b = wf.production_v1_forecast(self.cut), wf.production_v1_forecast(widened)
        np.testing.assert_array_equal(a.quarter_means, b.quarter_means)
        self.assertEqual(a.probabilities(), b.probabilities())

    def test_too_little_history_is_an_abstain(self):
        short = replace(self.cut, history=self.cut.history[-5:])
        with self.assertRaisesRegex(Abstain, 'PRODUCTION_V1:INSUFFICIENT_VERIFIED_HISTORY'):
            wf.production_v1_forecast(short)

    def test_line_markets_are_not_available(self):
        f = wf.production_v1_forecast(self.cut)
        with self.assertRaisesRegex(Abstain, 'PRODUCTION_V1_NO_SAMPLE_PATHS'):
            f.market('TOTAL', 210.5)

    def test_forecast_all_includes_it_as_a_reference_never_selected_or_ensembled(self):
        forecasts, elapsed = wf.forecast_all(self.cut, None, {}, Counter())
        self.assertIn('PRODUCTION_V1', forecasts)
        self.assertIn('PRODUCTION_V1', wf.MODELS)
        self.assertEqual(wf.REFERENCE_MODELS, ('PRODUCTION_V1',))
        source = open(wf.__file__, encoding='utf-8').read()
        self.assertIn("candidates = names-{'FAZ13_MC', 'FAZ13_QMC', 'FAZ13_ANALYTIC'}-set(BASELINES)-set(REFERENCE_MODELS)\n", source)
        self.assertIn("for n in sorted(names-set(BASELINES)-set(REFERENCE_MODELS))}) for r in validation_predictions]", source)
