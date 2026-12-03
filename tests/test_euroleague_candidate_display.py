import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from hybrid_engine.euroleague_candidate_display import read_candidates,render_candidates

FID='a'*64
PIN='b'*64
NOW=10000
CTX=dict(league='EUROLEAGUE',season='2026/2027',fixture_id=FID,
    fixture_start_utc=12000,home={'provider_id':'H'},away={'provider_id':'A'},
    original_forecast_sha256=PIN,model_digest='c'*64)
Q=dict(home=80.,away=76.,total=156.,quarters=[[20.,19.]]*4,halves=[[40.,38.]]*2)

class CandidateDisplayTests(unittest.TestCase):
    def owner(self,root,kind='S1',**changes):
        p=dict(kind=kind,fixture=dict(league='EuroLeague',season=CTX['season'],
            fixture_id=FID,fixture_start_utc=12000,home_team_id='H',away_team_id='A'),
            original_sha256=PIN,original_model_sha256=CTX['model_digest'],policy_sha256='policy',
            original_changed=False,production_changed=False,automatic_promotion=False,
            cutoff_utc=9000,generated_at_utc=9100,published_at_utc=9100,
            scenarios={'S0':copy.deepcopy(Q),('S0_CAL' if kind=='CAL' else kind):copy.deepcopy(Q)},
            player={})
        p.update(changes)
        def read(path):
            if path.name!=kind+'-'+FID+'.json':raise FileNotFoundError(path)
            return p
        return SimpleNamespace(records=Path(root),policy='policy',_read=read)
    def test_exact_candidate_and_missing_separate(self):
        with tempfile.TemporaryDirectory() as root:
            owner=self.owner(root)
            a,s=read_candidates(owner,CTX,NOW)
            self.assertEqual(set(a),{'S1'})
            self.assertEqual(s['S2'],'NO_RECORD')
            short,detail=render_candidates(owner,CTX,NOW)
            self.assertIn('Σ 156.00',short)
            self.assertIn('1Ç: 20.00 – 19.00',detail)
            self.assertIn('aktif skor değişikliği değildir',short)
            self.assertEqual(list(Path(root).iterdir()),[])
    def test_wrong_original_and_future_publication_refused(self):
        with tempfile.TemporaryDirectory() as root:
            for change in ({'original_sha256':'x'*64},{'published_at_utc':NOW+1},
                           {'automatic_promotion':True}):
                a,s=read_candidates(self.owner(root,**change),CTX,NOW)
                self.assertFalse(a)
                self.assertEqual(s['S1'],'UNVERIFIED')
    def test_wrong_fixture_and_inconsistent_score_refused(self):
        with tempfile.TemporaryDirectory() as root:
            owner=self.owner(root)
            p=owner._read(Path('S1-'+FID+'.json'))
            p['fixture']['home_team_id']='OTHER'
            self.assertFalse(read_candidates(owner,CTX,NOW)[0])
            p['fixture']['home_team_id']='H';p['scenarios']['S1']['total']=200.
            self.assertFalse(read_candidates(owner,CTX,NOW)[0])
    def test_s2_without_required_evidence_refused(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(read_candidates(self.owner(root,'S2'),CTX,NOW)[1]['S2'],'UNVERIFIED')
            owner=self.owner(root,'S2',player=dict(official_out_status='OFFICIAL_OUT_JOINT_SHADOW_READY',
                verified_report_gate_required=True,official_out_joint={'evidence':['proof']}))
            short,_=render_candidates(owner,CTX,NOW)
            self.assertIn('S2 koşullu OUT (arşiv)',short)
            self.assertIn('güncel katılım',short)
