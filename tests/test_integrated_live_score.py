"""Synthetic integration tests for the real production candidate, not accuracy evidence."""
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from core.team_identity import digest
from historical_research import historical_rows
from hybrid_engine.distributions import Budget, gaussian_forecast
from projection_integrity import assert_projection
from tests.test_historical_research import cohort
from verified_analysis import compare_observed_quotes, project_live_scores, project_scores


class IntegratedLiveScoreTests(TestCase):
    def test_hierarchy_replaces_baseline_and_both_samplers_agree(self):
        bundles=cohort()
        rows=[v[0] for v in historical_rows(bundles)]
        target=rows[-1]
        cutoff=target['fixture_start_utc']-1
        history=[dict(canonical_id=r['fixture_id'],start_ts_utc=r['fixture_start_utc'],
            home_team_id=r['home_team_id'],away_team_id=r['away_team_id'],
            periods=r['periods'],provider_fixture_ids=r['provider_fixture_ids']) for r in rows[:-1]]
        with patch('time.time',return_value=cutoff):
            p,series=project_live_scores(history,target['home_team_id'],target['away_team_id'],
                [b for b,pin in bundles[:-1]],target,cutoff)
            fallback,_=project_live_scores(history,target['home_team_id'],target['away_team_id'],
                [],target,cutoff)
        self.assertEqual(p['components']['team_model'],'BAYES_TEAM_ATTACK_DEFENSE_V1')
        self.assertEqual(p['components']['training_games'],len(history))
        self.assertTrue(assert_projection(p))
        self.assertLess(p['components']['mc_qmc_home_gap'],.03)
        self.assertAlmostEqual(sum(p['qmc'][key] for key in ('home_regulation_win_probability',
            'away_regulation_win_probability','regulation_tie_probability')),1.)
        self.assertIn('player_impact',p['missing_data'])
        self.assertEqual(fallback['components']['team_model'],'FAZ13_POINT_FALLBACK')
        self.assertIsNone(fallback['home_win_probability'])
        self.assertTrue(assert_projection(fallback))
        old,_=project_scores(history,target['home_team_id'],target['away_team_id'])
        self.assertEqual(fallback['home'],old['home'])

    def test_quote_binding_sign_and_unknown_scope(self):
        forecast=gaussian_forecast([115,108],[10,10],[[28,27]]*4,
            method='RQMC_HALTON',budget=Budget(),correlation=.15)
        target=dict(league='NBA',season='SYNTHETIC',fixture_id='target',fixture_start_utc=200,
                    home_team_id='H',away_team_id='A')
        p=dict(target,market='HOME_HANDICAP',line=-5.5,bookmaker='SYNTHETIC_TEST',
            observed_at_utc=100,ingested_at_utc=101,settlement_scope='UNKNOWN')
        def wrap(payload):
            return dict(payload=payload,sha256=digest(payload))
        other=wrap(dict(p,fixture_id='wrong'))
        future=wrap(dict(p,ingested_at_utc=199))
        switched=wrap(dict(p,home_team_id='A',away_team_id='H'))
        quote=wrap(p)
        quotes=compare_observed_quotes([other,future,switched,quote,quote],target,forecast,150)
        self.assertEqual(len(quotes),1)
        expected=forecast.market('MARGIN',5.5)
        self.assertEqual(quotes[0]['probabilities'],expected)
        self.assertAlmostEqual(quotes[0]['delta'],float(forecast.scores[0]-forecast.scores[1])-5.5)
        self.assertTrue(quotes[0]['conditional_only'])
        self.assertAlmostEqual(sum(expected.values()),1.)
        self.assertGreater(expected['over'],expected['under'])

    def test_probability_direction_not_swapped(self):
        for method in ('MC','RQMC_HALTON'):
            for means,idx in [([125,100],0),([100,125],2)]:
                f=gaussian_forecast(means,[8,8],[[25,25]]*4,method=method)
                p=f.probabilities()
                self.assertGreater(p[idx],.95)
                self.assertAlmostEqual(sum(p),1.)

    def test_verified_possession_paths_are_not_fixed_quarter_allocations(self):
        from hybrid_engine.integrated_possession import paired_possession
        from hybrid_engine.data import feature_cut
        from hybrid_engine.boxes import checked_stats
        from tests.test_hybrid_models import synthetic_cohort
        rows=synthetic_cohort(30)
        for versions in rows:
            row=versions[0];b=row['box']
            for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'):
                b[k]=row[k]
            # Use the synthetic arithmetic-consistent box totals as labels.
            for side,stats in b['teams'].items():
                stats.pop('possessions_estimate')
                b['teams'][side]=checked_stats(stats)
                points=stats['points']
                row['periods'][side]=[points//4]*3+[points-3*(points//4)]
        cut=feature_cut(rows,rows[-1][0])
        mc,qmc=paired_possession(cut)
        for f in (mc,qmc):
            self.assertTrue(assert_projection(f.summary()))
            self.assertAlmostEqual(sum(f.probabilities()),1.)
            self.assertEqual(f.samples.shape,(10000,4,2))
            self.assertGreater(float(np.std(f.samples[:,0,0]-f.samples[:,1,0])),1.)
            self.assertEqual(f.metadata['pace_definition'],'BOX_ESTIMATE_NOT_MEASURED_PBP')
            np.testing.assert_allclose(f.samples.sum(axis=1).mean(axis=0),f.scores,atol=1.)
        np.testing.assert_allclose(mc.probabilities(),qmc.probabilities(),atol=.04)
        self.assertEqual(mc.metadata['analytic_winner'],qmc.metadata['analytic_winner'])
