from unittest import TestCase
import numpy as np
from core.team_identity import digest
from hybrid_engine.rotation_efficiency import fit,predict
from hybrid_engine.rotation_player_trace import contribution_rows
from tests.test_rotation_efficiency import RotationEfficiencyTests

class PlayerTraceTests(TestCase):
    def test_existing_model_decomposes_exactly_with_unknown_and_zero_minutes(self):
        games=RotationEfficiencyTests().games()
        model=fit(games,500,players_enabled=True)
        rotations=[dict(games[-1]['minutes'][s]) for s in ('home','away')]
        rotations[0]['999']=rotations[0].pop('100')
        rotations[1]['888']=0.
        reference,rows=contribution_rows(model['payload'],model['sha256'],['1','2'],rotations)
        score=predict(model,'1','2',rotations)
        self.assertTrue(np.allclose(np.array(reference)+np.array([[r['home_points'],r['away_points']] for r in rows]).sum(axis=0),[score['home'],score['away']],rtol=0,atol=1e-8))
        self.assertEqual(sum(r['minutes'] for r in rows if r['side']==0),240.)
        for pid in ('999','888'):
            r=next(r for r in rows if r['player_id']==pid)
            self.assertFalse(r['fitted']);self.assertEqual(r['home_points'],0);self.assertEqual(r['away_points'],0)
        self.assertEqual(digest(model['payload']),model['sha256'])
    def test_model_pin_mismatch_rejected(self):
        games=RotationEfficiencyTests().games();model=fit(games,500,players_enabled=True)
        with self.assertRaises(ValueError):
            contribution_rows(model['payload'],'a'*64,['1','2'],[games[0]['minutes'][s] for s in ('home','away')])
