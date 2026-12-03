import numpy as np
import pytest

from core.team_identity import digest
from hybrid_engine import nba_dynamic as dyn
from hybrid_engine.v3_shrink_experiment import shrink,decompose,measures,POLICY,render

def test_fixed_shrink_respects_second_half_and_total_cap():
    v1=np.full((4,2),30.);v3=np.array([[31.,29.],[29.,29.],[20.,31.],[24.,31.]])
    before=v3.copy()
    normal=shrink(v1,v3,high_pace=False)
    high=shrink(v1,v3,high_pace=True)
    assert np.array_equal(normal[:2],v3[:2])
    assert np.array_equal(high[:,1],v3[:,1]) # no negative full-game revision
    assert np.array_equal(v3,before)
    assert np.all(high>=v3)
    assert high[:,0].sum()<=v3[:,0].sum()+.5*(v1[:,0]-v3[:,0]).sum()+1e-9
    assert high[1,0]>v3[1,0]
    assert normal[2,0]>v3[2,0]

def test_bad_inputs_refused():
    with pytest.raises(ValueError):shrink(np.ones((3,2)),np.ones((4,2)),high_pace=True)
    with pytest.raises(ValueError):shrink(np.full((4,2),np.nan),np.ones((4,2)),high_pace=True)
    with pytest.raises(ValueError):shrink(np.ones((4,2)),np.ones((4,2)),high_pace=1)

def model_fixture():
    origin=1796280000
    hist=[dict(fixture_id=str(i),start=origin-86400*(i+1),available=origin-86400*(i+1)+100,
        home='1',away='2',pace=100.+i/10,quarters=[[25,27],[25,27],[25,27],[25,27]]) for i in range(30)]
    p=dict(format=dyn.VERSION,policy=dyn.POLICY,production_enabled=False,league='NBA',season='2026/2027',
        cutoff_utc=origin-100,prepared_at_utc=origin-50,training_available_max=max(r['available'] for r in hist),
        training_ids=sorted(r['fixture_id'] for r in hist),training=hist,teams=['1','2'],
        coefficients=[110.,2.,-3.,4.,-2.,-5.])
    recent=hist[:10];w=[2**(-(origin-r['start'])/(14*86400)) for r in recent]
    pace=float(np.average([r['pace'] for r in recent],weights=w))
    scores=np.array([104.,112.])*pace/100
    q=dict(home=scores[0],away=scores[1],quarters=np.tile(scores/4,(4,1)).tolist(),metadata=dict(box_pace=pace))
    t=dict(league='NBA',season=p['season'],fixture_id='target',fixture_start_utc=origin+3600,home_team_id='1',away_team_id='2')
    return dict(payload=p,sha256=digest(p)),t,origin,q

def test_exact_rate_reconstruction_and_tamper_refusal():
    model,t,origin,q=model_fixture()
    result=decompose(model,t,origin,q)
    assert result['rate_contributions'][0]['own_rate']==-3
    assert result['rate_contributions'][0]['opponent_rate']==-5
    assert result['rate_contributions'][1]['full_rate']==112
    assert not result['high_pace']
    q['quarters'][0][0]+=1
    with pytest.raises(ValueError):decompose(model,t,origin,q)

def test_outcome_not_used_to_choose_candidate_and_paired_metrics():
    v1=np.full((4,2),30.);v3=np.full((4,2),28.)
    c=shrink(v1,v3,high_pace=True)
    def row(actual):return dict(v1=v1,v3=v3,candidate=c,actual_quarters=np.full((4,2),actual))
    m=measures([row(31.),row(25.)])
    assert m['v1']['total_bias']==16
    assert m['v3']['total_bias']==0
    assert m['candidate']['total_bias']==8
    assert np.array_equal(c,shrink(v1,v3,high_pace=True))
    assert POLICY['automatic_promotion'] is False


def test_total_metrics_use_exact_archived_team_scores_not_rounded_quarters():
    q=np.full((4,2),25.)
    r=dict(v1=q,v3=q,candidate=q,actual_quarters=q,
        v1_scores=np.array([100.01,100.02]),v3_scores=np.array([100.,100.]),candidate_scores=np.array([100.,100.]))
    m=measures([r])
    assert m['v1']['total_mae']==pytest.approx(.03)
    assert m['v1']['quarter_mae']==[0.,0.,0.,0.]
    assert m['v3']['total_mae']==0.


def test_weighted_pace_and_profile_contrasts_reported_without_refit():
    model,t,origin,q=model_fixture()
    out=decompose(model,t,origin,q)
    h=out['rate_contributions'][0]
    assert h['recency_pace_score_contrast']==pytest.approx((out['pace']-h['recent_unweighted_pace'])*h['full_rate']/100)
    assert h['recency_profile_second_half_contrast']==pytest.approx(0.)
