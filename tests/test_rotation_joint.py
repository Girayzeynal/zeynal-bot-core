from unittest import TestCase
import numpy as np
from hybrid_engine.rotation_joint import MARKETS,RotationMarketPaths,residual_pool,simulate
from hybrid_engine.data import Abstain
from hybrid_engine.decision_layer import DecisionDistribution,KINDS
from unittest.mock import patch

class JointResearchTests(TestCase):
    def row(self,i,*,label=2000):
        q=[[25.,25.]]*4
        actual=[[25+i,25,25,25],[25,25,25,25]]
        return dict(fixture_id=str(i),league='NBA',season='2026/2027',model_version='V1',
            model_digest='a',snapshot_sha256=str(i),fixture_start_utc=1000,
            prediction_generated_at_utc=500,first_archived_at_utc=501,
            label_available_utc=label,actual=[sum(v) for v in actual],actual_periods=dict(home=actual[0],away=actual[1]),
            prediction=[100,100],predicted_quarters=q)
    def test_past_only_deduplication(self):
        rows=[self.row(1),self.row(2),self.row(3,label=4000),self.row(1)]
        pool=residual_pool(rows,self.row(9),3000)
        self.assertEqual([r['fixture_id'] for r in pool],['1','2'])
    def test_joint_variable_totals_and_repeatable(self):
        pool=residual_pool([self.row(1),self.row(9)],self.row(8),3000)
        a=simulate([[25,25]]*4,pool);b=simulate([[25,25]]*4,pool)
        self.assertGreater(a['unique_game_totals'],1)
        self.assertEqual(a['scenario_sha256'],b['scenario_sha256'])
        self.assertAlmostEqual(sum(a['regulation_outcomes'].values()),1.)
        self.assertEqual(a['point_total'],200.)
        self.assertFalse(a['calibrated'])
    def test_no_history_abstains(self):
        with self.assertRaises(Abstain):residual_pool([],self.row(9),3000)

    def test_market_values_match_team_model_scope_and_handicap_sign(self):
        paths=np.array([[[20,21],[30,29],[27,26],[23,24]],
                        [[29,25],[27,26],[28,27],[26,25]]],dtype=np.int32)
        overtime=np.array([[12,9],[0,0]],dtype=np.int32)
        trace=dict(inputs_available_max_utc=1,prediction_utc=2,tipoff_utc=3)
        with patch('hybrid_engine.decision_layer.sample_paths',return_value=paths):
            team=DecisionDistribution(None,trace,overtime_paths=overtime)
        rotation=RotationMarketPaths(paths,paths.sum(axis=1)+overtime)
        for period in MARKETS:
            for market in KINDS:
                for include_overtime in (False,True):
                    with self.subTest(period=period,market=market,include_overtime=include_overtime):
                        if include_overtime and period not in ('FULL','2H','4Q'):
                            with self.assertRaisesRegex(Abstain,'EARLY_PERIOD_OVERTIME'):
                                rotation.values(period,market,include_overtime=True)
                        else:
                            np.testing.assert_array_equal(
                                team.values(period,market,include_overtime=include_overtime),
                                rotation.values(period,market,include_overtime=include_overtime))
        with self.assertRaisesRegex(Abstain,'NO_VERIFIED_OVERTIME'):
            RotationMarketPaths(paths).values('FULL','WINNER',include_overtime=True)
