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
    monkeypatch.setattr(exp.prior,'experiment',lambda *args:dict(expected_11_matched=False,status='DEVELOPMENT_COHORT_MISMATCH'))
    with pytest.raises(ValueError,match='EXACT_11_REQUIRED'):exp.evaluate(tmp_path,tmp_path/'ledger')
