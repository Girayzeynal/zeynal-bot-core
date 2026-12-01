"""Synthetic integration tests; actual device evidence is a separate gate."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.conditional_rotation import conditional_rotation
from hybrid_engine.conditional_score import exposure_cases,score_cases
from hybrid_engine.rotation_efficiency import VERSION as FV
from hybrid_engine.rotation_periods import VERSION as PV,POLICY
from hybrid_engine.causal_probability_trial import fit,probabilities,trial
from tests.test_player_minutes import inputs,NOW


class ConditionalScoreTests(TestCase):
    def test_existing_fitted_models_score_four_joint_availability_cases(self):
        d=inputs()
        ctx=d['context'];review=d['review']
        snapshot=dict(league='NBA',season=ctx['season'],fixture_id=ctx['fixture_id'],
            fixture_start_utc=ctx['fixture_start_utc'],prediction_generated_at_utc=NOW-100,
            home=dict(provider_id='1'),away=dict(provider_id='2'))
        pin=digest(snapshot);ctx['original_snapshot_sha256']=pin;review['original_snapshot_sha256']=pin
        review['records']=[dict(team_id='1',player_id='100',source='ESPN',status='Questionable',status_updated_at_utc=NOW-10),
            dict(team_id='2',player_id='200',source='ESPN',status='Probable',status_updated_at_utc=NOW-10)]
        review['records'].extend(dict(team_id='1',player_id='101',source=s,status='Out',status_updated_at_utc=NOW-10)
                                 for s in ('ESPN','NBA_OFFICIAL_PDF'))
        d.pop('generated_at_utc')
        scenario=conditional_rotation(**d,now=NOW-1)
        players=d['rosters']['home']['players']+d['rosters']['away']['players']
        n=1+4+2*len(players)
        coeff=[0.]*n;coeff[5]=10.
        common=dict(season=ctx['season'],cutoff_utc=NOW-200,teams=['1','2'],
                    players=players,training_fixture_ids=['past'])
        fm=dict(common,format=FV,pace=dict(center=100.,coefficients=[0.]*n),
                rating=dict(center=110.,coefficients=coeff))
        pm=dict(common,format=PV,policy=POLICY,center=[0.]*4,
                coefficients=[[0.]*4 for _ in range(n)],
                paired_residuals=[[[.01,-.01,.01,-.01],[.01,-.01,.01,-.01]]])
        factor=dict(fixture_id=ctx['fixture_id'],original_snapshot_sha256=pin,model_sha256=digest(fm))
        period=dict(fixture_id=ctx['fixture_id'],original_snapshot_sha256=pin,
                    factor_sha256=digest(factor),model_sha256=digest(pm))
        pool=[dict(errors=[[v,v] for _ in range(4)]) for v in (-2.,2.)]
        receipt=(NOW-3, NOW-2, 'c'*64,dict(fixture_id=ctx['fixture_id'],
            fixture_start_utc=ctx['fixture_start_utc'],original_snapshot_sha256=pin,
            period_sha256=digest(period),residual_pool_sha256=digest(pool)),{})
        assets={'period-score-':period,'factor-score-':factor,'factor-model-':fm,
                'period-model-':pm,'joint-pool-':pool}
        with patch('hybrid_engine.conditional_score.read',side_effect=lambda f,k,p:assets[k]),patch('time.time',return_value=NOW):
            out=score_cases(snapshot,scenario,review,Path('.'),receipt,now=NOW)
        self.assertEqual(len(out['cases']),4)
        self.assertFalse(out['production_enabled'])
        self.assertIsNone(out['availability_probability'])
        self.assertGreater(len({c['scores']['home'] for c in out['cases']}),1)
        for case in out['cases']:
            self.assertEqual(case['status'],'SCORED')
            self.assertEqual(case['minutes'][0]['101'],0.)
            self.assertAlmostEqual(sum(case['minutes'][0].values()),240.)
            self.assertAlmostEqual(sum(case['minutes'][1].values()),240.)
            self.assertEqual(case['simulation']['scenarios'],8192)
            self.assertAlmostEqual(sum(sum(q) for q in case['quarters']),case['scores']['total'])

    def test_capacity_failure_does_not_discard_other_scenarios(self):
        d=inputs()
        d['review']['records']=[dict(team_id='1',player_id=str(i),source='ESPN',
            status='Questionable',status_updated_at_utc=NOW-10) for i in (100,101,102)]
        d.pop('generated_at_utc');scenario=conditional_rotation(**d,now=NOW)
        cases=list(exposure_cases(scenario,d['review'],NOW))
        self.assertEqual(len(cases),8)
        self.assertTrue(any(rot is None for _,rot in cases))
        self.assertTrue(any(rot is not None for _,rot in cases))


class ProbabilityTrialTests(TestCase):
    def test_causal_and_normalized(self):
        self.assertEqual(fit([]),1.)
        self.assertAlmostEqual(sum(probabilities([.8,.02,.18],1.5)),1.)
        def row(fid,g,s,l):
            return dict(fixture_id=fid*64,model_digest='a'*64,winner=[.8,.02,.18],
                actual=[100,110],prediction_generated_at_utc=g,first_archived_at_utc=g,
                fixture_start_utc=s,label_available_utc=l,eligible_for_live_performance=True)
        x=trial([row('b',10,20,30),row('c',30,40,50),row('d',51,60,70)])
        self.assertEqual(x['cohorts'][0]['with_prior'],1)
        self.assertFalse(x['automatic_promotion'])

    def test_fly_refuses_unconfigured_runtime(self):
        from hybrid_engine.fly_staging_supervisor import main
        with patch.dict('os.environ',{'ZEYNAL_FLY_STAGING_ENABLED':'0'}):
            with self.assertRaisesRegex(SystemExit,'EXPLICIT_STAGING_ENABLE'):
                main()
