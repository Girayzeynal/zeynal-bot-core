"""Synthetic P1 math and production wiring; not observed predictive accuracy."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import numpy as np
from hybrid_engine.data import Abstain
from hybrid_engine.integrated_player import rotation_score_delta
from hybrid_engine.player_minutes import capped_rotation
from verified_analysis import project_live_scores
from historical_research import historical_rows
from tests.test_historical_research import cohort


class P1IntegrationTests(TestCase):
    def setUp(self):
        self.h=[str(i) for i in range(1,9)]
        self.a=[str(i) for i in range(11,19)]
        self.target=dict(league='NBA',season='S',fixture_id='target',home_team_id='H',away_team_id='A')
        self.cut=SimpleNamespace(target=self.target,cutoff_utc=1000)
        self.base=[dict(zip(ids,[30.]*8)) for ids in (self.h,self.a)]
        self.inputs=dict(generated_at_utc=990,valid_until_utc=1100,context=dict(self.target),
            review=dict(status='CURRENT_SOURCE_OBSERVATIONS',records=[]),minutes=None,minute_reason='UNCERTAIN',box_pins=[],
            scenarios=dict(teams={s:dict(baseline_hypothetical_minutes=r) for s,r in zip(('home','away'),self.base)}))
        self.games=[]
        for i in range(8):
            h=dict(zip(self.h,capped_rotation([10+i*5,50-i*4,30,30,30,30,30,30])))
            a=dict(zip(self.a,capped_rotation([40,20+i,30,30,30,30,30,30])))
            self.games.append(dict(fixture_id=str(i),league='NBA',season='S',home_team_id='H',away_team_id='A',
                minutes=dict(home=h,away=a),pace=95.+i,ratings=[99.+i*4,115.-i]))
    def compute(self):
        with patch('hybrid_engine.rotation_efficiency.training_rows',return_value=(self.games,{})):
            return rotation_score_delta(self.cut,[],self.inputs)
    def test_matched_control_and_exact_decomposition(self):
        r=self.compute()
        self.assertEqual(r['rotation_input_kind'],'CONDITIONAL_HISTORICAL_ANCHOR')
        self.assertIsNone(r['availability_probability']);self.assertFalse(r['lineup_verified'])
        self.assertGreater(abs(r['player_delta']['home']),1e-6)
        for s in ('home','away'):
            self.assertAlmostEqual(r['player_delta'][s],r['historical_player_delta'][s]+r['rotation_delta'][s])
            self.assertAlmostEqual(r['player_delta'][s],r['pace_score_delta'][s]+r['rating_score_delta'][s])
            self.assertAlmostEqual(r['rotation_delta'][s],0.)
            self.assertAlmostEqual(r['minutes_total'][s],240.)
    def test_confirmed_out_and_uncertain_are_distinct(self):
        self.inputs['review']['records']=[dict(team_id='H',player_id='1',status='Out',source=s) for s in ('ESPN','NBA_OFFICIAL_PDF')]
        self.inputs['review']['records'].append(dict(team_id='H',player_id='2',status='Questionable',source='ESPN'))
        r=self.compute();self.assertEqual(r['confirmed_absences']['home'],['1'])
        self.assertEqual(r['unresolved_player_ids'],['2']);self.assertIsNone(r['conditional_sensitivity'][0]['probability'])
        self.assertAlmostEqual(r['minutes_total']['home'],240.)
        self.assertGreater(abs(r['conditional_rotation_delta']['home']),1e-6)
        self.assertFalse(r['participation_gate']['eligible'])
    def test_unseen_player_prior_does_not_drop_known_rotation(self):
        self.base[0]['1']=20.
        self.base[0]['999']=10.
        r=self.compute()
        self.assertEqual(r['neutral_prior_player_ids']['home'],['999'])
        self.assertAlmostEqual(r['represented_minutes']['home'],230.)
        self.assertAlmostEqual(r['minutes_total']['home'],240.)
        self.assertTrue(r['active_for_primary_score'])
        self.assertIsNone(r['availability_probability'])
    def test_status_prior_changes_minutes_and_score_once(self):
        self.inputs['review']['records']=[dict(team_id='H',player_id='1',status='Questionable',source='NBA_OFFICIAL_PDF')]
        before=self.compute()
        prior=dict(probability=.511,fit_n=1103,fit_played=564)
        with patch('hybrid_engine.availability_status_prior.status_prior',return_value=prior):
            result=self.compute()
        self.assertEqual(result['rotation_input_kind'],'HISTORICAL_STATUS_WEIGHTED_MINUTE_PRIOR')
        self.assertAlmostEqual(result['minutes_total']['home'],240.)
        self.assertLess(result['expected_minutes']['home']['1'],before['expected_minutes']['home']['1'])
        self.assertEqual(result['primary_expected_minutes'],before['primary_expected_minutes'])
        self.assertEqual(result['player_delta'],before['player_delta'])
        self.assertNotEqual(result['conditional_delta'],before['conditional_delta'])
        self.assertAlmostEqual(result['conditional_sensitivity'][0]['probability'],.489)
        self.assertIsNone(result['availability_probability'])
        self.assertFalse(result['lineup_verified'])

    def test_stale_or_missing_history_abstains(self):
        self.inputs['valid_until_utc']=1000
        with self.assertRaises(Abstain):self.compute()
        self.inputs['valid_until_utc']=1100;self.games=self.games[:5]
        with self.assertRaises(Abstain):self.compute()
    def test_production_single_delta_and_rejects_legacy_archive_fallback(self):
        bundles=cohort();rows=[v[0] for v in historical_rows(bundles)];t=rows[-1];cutoff=t['fixture_start_utc']-1
        history=[dict(canonical_id=r['fixture_id'],start_ts_utc=r['fixture_start_utc'],home_team_id=r['home_team_id'],
            away_team_id=r['away_team_id'],periods=r['periods'],provider_fixture_ids=r['provider_fixture_ids']) for r in rows[:-1]]
        args=(history,t['home_team_id'],t['away_team_id'],[b for b,_ in bundles[:-1]],t,cutoff)
        candidate=dict(player_delta=dict(home=4.,away=-2.),historical_player_delta=dict(home=4.,away=-2.),conditional_delta=dict(home=4.,away=-2.),prediction=dict(home=100.,away=90.),primary_scenario='S1',rotation_input_kind='CONDITIONAL_HISTORICAL_ANCHOR',participation_gate=dict(eligible=False,reasons=['SYNTHETIC_TEST_GATE_NOT_ADMITTED']),source_review={},source_review_sha256='a'*64,training_sha256='b'*64,source_valid_until_utc=cutoff)
        with patch('time.time',return_value=cutoff),patch('hybrid_engine.integrated_player.rotation_score_delta',return_value=candidate):
            p,_=project_live_scores(*args,rotation_inputs={})
        c=p['components'];r=c['player']
        self.assertAlmostEqual(r['primary_after']['home']-r['primary_before']['home'],4.)
        self.assertAlmostEqual(r['primary_after']['away']-r['primary_before']['away'],-2.)
        np.testing.assert_allclose(np.asarray(c['uncorrected_quarters']).sum(axis=0),list(r['primary_after'].values()))
        self.assertIn('unconditional_player_minutes',p['missing_data']);self.assertIn('injuries',p['missing_data'])
        with patch('time.time',return_value=cutoff),patch('hybrid_engine.integrated_player.rotation_score_delta',side_effect=Abstain('NATIVE_FAIL')),patch('hybrid_engine.integrated_player.paired_player',return_value=dict(candidate)) as archive:
            p,_=project_live_scores(*args,rotation_inputs={},player_directory='/synthetic')
        archive.assert_not_called()
        self.assertEqual(p['components']['native_rotation_fit_reason'],'NATIVE_FAIL')
        self.assertEqual(p['components']['player_reason'],'NATIVE_FAIL')
        self.assertNotIn('player',p['components'])
        self.assertEqual(p['components']['player_effect'],'NOT_APPLIED')


class HistoricalAvailabilityPriorTests(TestCase):
    def test_exact_official_report_and_held_out_counts(self):
        from datetime import datetime, timezone
        from hybrid_engine.availability_status_prior import status_prior,COUNTS
        stamp=int(datetime(2026,12,1,23,0,tzinfo=timezone.utc).timestamp())
        url='https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-01_06_00PM.pdf'
        review=dict(official_pdf_clock_verified=True,official_stage='FIXTURE_ROWS',
            official_code='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED',
            official_report=dict(report_timestamp_utc=stamp,source_url=url),
            sources=[dict(url=url,body_sha256='a'*64,observed_at_utc=stamp+10)])
        row=dict(source='NBA_OFFICIAL_PDF',status='Questionable',identity_status='EXACT_ESPN_ROSTER_MATCH',
            status_updated_at_utc=stamp,note='Injury/Illness - Left Knee')
        prior=status_prior(review,[row],stamp+60)
        self.assertAlmostEqual(prior['probability'],564.5/1104)
        self.assertFalse(prior['calibrated_for_target'])
        self.assertEqual(sum(c[0] for c in COUNTS.values()),1700)
        self.assertEqual(sum(c[2] for c in COUNTS.values()),716)
        self.assertIsNone(status_prior(review,[row],stamp+1801))
        self.assertIsNone(status_prior(review,[dict(row,identity_status='PLAYER_ID_NOT_VERIFIED')],stamp+60))
        self.assertIsNone(status_prior(review,[dict(row,note='G League - Two-Way')],stamp+60))
        self.assertIsNone(status_prior(review,[row,dict(source='ESPN',status='Out')],stamp+60))
        self.assertIsNone(status_prior(dict(review,sources=[]),[row],stamp+60))
        self.assertIsNone(status_prior(review,[dict(row,source='ESPN')],stamp+60))
