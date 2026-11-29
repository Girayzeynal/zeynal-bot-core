from unittest import TestCase
import numpy as np
from hybrid_engine.rotation_periods import fit,predict,allocate
from tests.test_rotation_efficiency import RotationEfficiencyTests

class RotationPeriodTests(TestCase):
    def games(self):
        games=RotationEfficiencyTests().games()
        for i,g in enumerate(games):
            q=[[28+i%3,27,30,25],[25,26,27+i%3,26]]
            g.update(quarters=q,score=[sum(v) for v in q])
        return games
    def test_period_score_and_half_conservation(self):
        games=self.games();m=fit(games,500,players_enabled=True)
        r=predict(m,'1','2',[games[-1]['minutes'][s] for s in ('home','away')],[114.4,110.7])
        np.testing.assert_allclose(np.asarray(r['quarters']).sum(axis=0),[114.4,110.7])
        np.testing.assert_allclose(np.asarray(r['halves']).sum(axis=0),[114.4,110.7])
        self.assertEqual(r['scenarios'],4096)
        self.assertTrue(r['scenario_team_totals_conserved'])
        self.assertFalse(r['intervals_calibrated'])
    def test_integer_allocation_conserves_each_side_each_draw(self):
        shares=np.array([[[.1,.2,.3,.4],[.25,.25,.25,.25]],[[.4,.3,.2,.1],[.15,.35,.2,.3]]])
        paths=allocate(shares,[101,111])
        np.testing.assert_array_equal(paths.sum(axis=-1),[[101,111],[101,111]])
    def test_future_label_rejected(self):
        games=self.games();games[-1]['available_at_utc']=501
        with self.assertRaises(ValueError):fit(games,500,players_enabled=True)

    def test_projected_minutes_replay_into_factor_and_period_scores(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from core.team_identity import digest
        from hybrid_engine.boxes import publish_json
        from hybrid_engine.data import Abstain
        from hybrid_engine.fixture_rotation_input import SOURCE,current_rotation,first_projection_pin
        from hybrid_engine.rotation_efficiency import fit as fit_factor,compare_exposures
        from hybrid_engine.rotation_periods import capture
        from tests.test_player_minutes import NOW,inputs,archive_inputs

        data=inputs()
        snapshot={k:v for k,v in data['context'].items() if k!='original_snapshot_sha256'}
        snapshot.update(prediction_generated_at_utc=NOW-60,prediction=dict(home=115,away=108,total=223))
        for field in ('context','review'):
            data[field]['original_snapshot_sha256']=digest(snapshot)
        data['review']['records']=[dict(team_id='1',player_id='100',status='Out',
            source=s,status_updated_at_utc=NOW-10) for s in ('ESPN','NBA_OFFICIAL_PDF')]
        games=self.games()
        with TemporaryDirectory() as temp, patch('time.time',return_value=NOW+400) as clock:
            folder=Path(temp)
            clock.return_value=NOW
            published=archive_inputs(folder,data)
            pin=published['projection']['sha256']
            self.assertEqual(first_projection_pin(folder,snapshot),pin)
            rotations,expiry=current_rotation(folder,snapshot,pin,asof_utc=NOW)
            self.assertEqual(rotations[0]['100'],0)
            self.assertAlmostEqual(sum(rotations[0].values()),240)
            control,candidate=(fit_factor(games,500,players_enabled=enabled) for enabled in (False,True))
            f=compare_exposures(rotations,pin,snapshot,control,candidate,NOW)
            historical=compare_exposures(list(games[0]['minutes'].values()),pin,snapshot,control,candidate,NOW)
            self.assertNotEqual(f['player_candidate']['home'],historical['player_candidate']['home'])
            f.update(rotation_source=SOURCE,rotation_valid_until_utc=expiry)
            publish_json(folder/('factor-model-'+candidate['sha256']+'.json'),candidate)
            a,b=(fit(games,500,players_enabled=enabled) for enabled in (False,True))
            scored=capture(folder,f,digest(f),snapshot,a,b,NOW)
            np.testing.assert_allclose(np.asarray(scored['player_allocation']['quarters']).sum(axis=0),
                [f['player_candidate'][s] for s in ('home','away')])
            clock.return_value=NOW+400
            with self.assertRaisesRegex(Abstain,'ROTATION_MINUTES_REVIEW_EXPIRED'):
                current_rotation(folder,snapshot,pin,asof_utc=expiry)
            replay=capture(folder,f,digest(f),snapshot,a,b,NOW)
            self.assertEqual(replay,scored)
