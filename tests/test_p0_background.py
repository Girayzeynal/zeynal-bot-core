import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock,patch

from core.team_identity import digest
from hybrid_engine.p0_background import P0Background

NOW=1796290000
SHA='a'*40

def original(fid,lead):
    return dict(league='NBA',fixture_id=fid,fixture_start_utc=NOW+lead,model_digest='b'*64)

def setup(originals,prepare=None,calc=None):
    rows=[dict(snapshot=p,snapshot_sha256=digest(p)) for p in originals]
    ledger=SimpleNamespace(path='unused',get=lambda league,fid,model:next(p for p in originals if p['fixture_id']==fid))
    source=SimpleNamespace(prepare=prepare or Mock(return_value=dict(status='P0_AUTO_HISTORY_READY_WAITING_WINDOW',actual_cycle_requests=3,review_sha256=None)))
    calculate=calc or Mock(side_effect=AssertionError('not admitted'))
    worker=P0Background(ledger,source,calculate,lambda:SHA,clock=lambda:NOW,loader=lambda path:rows)
    return worker,source,calculate

def test_near_window_priority_and_same_budget_no_guess():
    worker,source,calc=setup([original('early',7000),original('near',3000),original('late',899)])
    r=worker.tick()
    assert r['fixture_id']=='near' and r['actual_cycle_requests']==3 and r['eligible']==2
    assert source.prepare.call_count==1 and calc.call_count==0
    assert worker.tick()['fixture_id']=='early'
    assert worker.tick()['status']=='NO_DUE_FIXTURE'

def test_blocked_pdf_never_calculates_and_exposes_native_error():
    failure=dict(url='https://official.nba.com/',http_status=403)
    source=Mock(return_value=dict(status='P0_AUTO_SOURCE_FALLBACK',actual_cycle_requests=5,review_sha256=None,source_failure=failure))
    w,_,calc=setup([original('near',3000)],prepare=source)
    r=w.tick()
    assert r['status']=='P0_AUTO_SOURCE_FALLBACK'
    assert 'HTTP 403' in ' '.join(w.render())
    assert not calc.called

def test_admitted_candidate_requires_exact_pins_and_is_not_recomputed_same_review():
    p=original('near',3000);review='c'*64
    source=Mock(return_value=dict(status='P0_AUTO_REVIEW_READY',actual_cycle_requests=5,review_sha256=review))
    body=dict(source_review_sha256=review,fixture_id='near',original_snapshot_sha256=digest(p),
        status='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST',release_sha=SHA,forecast_created=False,
        production_changed=False,computed_at_utc=NOW,paired=dict(scenarios={'S0':{},'S1':{},'S2':{}},primary='S1',s2_conditional=True),
        gate_evidence=dict(full_minute_packet_present=False))
    calc=Mock(return_value=dict(payload=body,sha256=digest(body)))
    w,_,_=setup([p],prepare=source,calc=calc)
    r=w.tick()
    assert r['status']=='CANDIDATE_ARCHIVED' and r['s2_conditional'] and not r['minute_packet_present']
    w.clock=lambda:NOW+301
    assert w.tick()['status']=='SAME_REVIEW_ALREADY_COMPUTED' and calc.call_count==1
    assert digest(p)==body['original_snapshot_sha256']

def test_ambiguous_and_expired_fixture_never_contact_sources():
    w,s,c=setup([original('duplicate',3000),original('duplicate',3000),original('expired',899)])
    r=w.tick()
    assert r['eligible']==0 and r['ambiguous_excluded']==2 and not s.prepare.called and not c.called

def test_read_only_challenger_empty_cohort_does_not_claim_statistical_gate(tmp_path):
    from hybrid_engine.challenger_forward import register
    from hybrid_engine.challenger_progress_runtime import progress_view
    root=tmp_path/'protocol'
    plan,_=register(root)
    with patch('hybrid_engine.challenger_progress_runtime.RuntimeLedgerReports',side_effect=AssertionError('no label needed')):
        r=progress_view(tmp_path/'ledger.sqlite',root)
    assert r['protocol_sha256']==plan['sha256']
    assert r['status']=='ABSTAIN' and r['official_statistical_gate']=='NOT_EVALUATED'
    assert r['settled']==0 and r['pending']==0

def test_paired_render_uses_existing_axes_not_fit():
    from hybrid_engine.research_progress_view import paired_details
    axes=dict(n=11,original_total_residual_sd=9.,candidate_total_residual_sd=10.,quarters=[dict(quarter=1,original_mae=4.,candidate_mae=5.,n=11)],
              largest_regressions=[dict(fixture_id='id',original_error=-1.,candidate_error=-5.)])
    report=dict(performance=dict(groups=[dict(league='NBA',paired_error_axes=axes)]))
    before=deepcopy(report)
    output=' '.join(paired_details(report))
    assert '1Ç 4.00→5.00' in output and 'id · ilk -1.00 · aday -5.00' in output and report==before
