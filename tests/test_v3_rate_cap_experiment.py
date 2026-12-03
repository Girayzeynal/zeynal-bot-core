import numpy as np
import pytest
from hybrid_engine import v3_rate_cap_experiment as exp

def terms(own=-3.18,opp=-5.09,pace=100.15):
    return dict(pace=pace,high_pace=False,rate_contributions=[
        dict(side='home',own_rate=own,opponent_rate=opp),
        dict(side='away',own_rate=2.,opponent_rate=1.)])

def test_rate_cap_and_low_pace_second_half_no_double_count():
    a=np.full((4,2),30.);b=np.full((4,2),25.)
    c,trace=exp.adjust(a,b,terms())
    t=trace[0]
    assert t['restored_rate_per_100']==pytest.approx(3.27)
    assert t['rate_points']==pytest.approx(3.27*1.0015)
    assert t['total_added_points']<=6.+1e-9
    assert t['additional_second_half_points']>0
    assert t['rate_points']+t['additional_second_half_points']==pytest.approx(t['total_added_points'])
    assert np.allclose(c[:2,1],b[:2,1])
    assert np.all(c[2:,1]>b[2:,1])
    assert np.allclose(b,25.) and np.allclose(a,30.)

def test_positive_rate_unchanged_and_no_gap_no_correction():
    a=np.full((4,2),25.)
    c,t=exp.adjust(a,a,terms(own=2.,opp=1.))
    assert np.array_equal(c,a)
    assert all(v['total_added_points']==0 for v in t)

def test_extreme_negative_terms_bounded_even_when_pace_high():
    a=np.full((4,2),40.);b=np.full((4,2),15.)
    c,t=exp.adjust(a,b,terms(-100.,-50.,150.))
    assert t[0]['rate_points']==4.
    assert t[0]['total_added_points']==pytest.approx(6.)
    assert np.all((c-b).sum(axis=0)<=6.+1e-9)

def test_no_rate_or_revision_gate_for_invalid_data():
    a=np.full((4,2),25.)
    with pytest.raises(ValueError):exp.adjust(a,a,terms(pace=0.))
    with pytest.raises(ValueError):exp.adjust(a,a,terms(own=float('nan')))
    with pytest.raises(ValueError):exp.adjust(a,np.zeros((4,2)),terms())
    bad=terms();bad['rate_contributions'].reverse()
    with pytest.raises(ValueError):exp.adjust(a,a,bad)

def test_mismatch_old_cohort_fails_closed(tmp_path,monkeypatch):
    monkeypatch.setattr(exp.prior,'_experiment_with_inputs',lambda *args:(dict(expected_11_matched=False,status='DEVELOPMENT_COHORT_MISMATCH'),[],[]))
    with pytest.raises(ValueError,match='EXACT_11_REQUIRED'):exp.evaluate(tmp_path,tmp_path/'ledger')


def test_rate_cap_reuses_same_authenticated_inputs_without_second_scan(tmp_path,monkeypatch):
    from core.team_identity import digest
    from unittest.mock import Mock
    a=np.full((4,2),25.);b=np.full((4,2),24.);actual=np.full((4,2),26.)
    t=terms();s=exp.prior.shrink(a,b,high_pace=t['high_pace'])
    pubs=[];originals=[];old=[];pairs=[]
    for i in range(11):
        fid=str(i);pin=digest(dict(original=fid))
        p=dict(fixture=dict(fixture_id=fid),original_snapshot_sha256=pin,protocol_sha256='protocol',
            candidate=dict(quarters=b.tolist(),home=96.,away=96.))
        pubs.append(dict(payload=p))
        originals.append(dict(fixture_id=fid,snapshot_sha256=pin,label_available_utc=1,
            predicted_quarters=a.tolist(),prediction=[100.,100.],actual=[104.,104.],
            actual_periods={'home':[26.]*4,'away':[26.]*4}))
        old.append(dict(fixture_id=fid,home='A',away='B',original_sha256=pin,v3_sha256=digest(p),
            terms=t,candidate_team_scores=s.sum(axis=0).tolist(),
            candidate_quarter_totals=s.sum(axis=1).tolist(),actual_team_scores=[104.,104.],
            actual_quarter_totals=[52.]*4,v1_team_scores=[100.,100.],v3_team_scores=[96.,96.],
            actual_total=208.,v1_total=200.,v3_total=192.,candidate_total=float(s.sum())))
        pairs.append(dict(v1=a,v3=b,candidate=s,v1_scores=a.sum(axis=0),v3_scores=b.sum(axis=0),
            candidate_scores=s.sum(axis=0),actual_quarters=actual))
    base=dict(expected_11_matched=True,status='DEVELOPMENT_COHORT_MATCHED',rows=old,
        development_asof_utc=2,protocol_sha256='protocol',cohort_sha256='cohort',
        policy_sha256='prior',metrics=exp.prior.measures(pairs))
    read=Mock(return_value=(base,pubs,originals))
    monkeypatch.setattr(exp.prior,'_experiment_with_inputs',read)
    result=exp.evaluate(tmp_path,tmp_path/'unused.sqlite')
    read.assert_called_once()
    assert result['metrics']['v1']==base['metrics']['v1']
    assert result['metrics']['v3']==base['metrics']['v3']
    assert result['metrics']['shrink_2h']==base['metrics']['candidate']
    assert result['metrics']['rate_cap_v2']['n']==11
    assert result['prospective_validation'] is False and result['forecast_written'] is False
    assert not (tmp_path/'unused.sqlite').exists()
