"""Synthetic protocol rollover; no live model or device evidence."""
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from core.team_identity import digest
from hybrid_engine.challenger_forward import FORMAT,POLICY,admission,load_plan
from hybrid_engine.challenger_review import source_pins
from hybrid_engine.challenger_protocol_transition import resolve_protocol,ProtocolTransitionError

NOW=1796289000


def legacy_plan(root,changed=('../ledger_reports.py',),**updates):
    old=source_pins()
    for key in changed:old[key]='a'*64 if old[key]!='a'*64 else 'b'*64
    p=dict(format=FORMAT,policy=deepcopy(POLICY),source_pins=old,
        registered_at_utc=NOW-86400,production_enabled=False,**{})
    p.update(updates)
    w=dict(payload=p,sha256=digest(p))
    folder=root/'challenger-research'/'protocol';folder.mkdir(parents=True)
    path=folder/('plan-'+w['sha256']+'.json');path.write_text(json.dumps(w))
    (folder/'forecasts').mkdir()
    (folder/'forecasts'/'old-sentinel').write_bytes(b'OLD_RESEARCH_NOT_RECLASSIFIED')
    return folder,path,w


def test_only_reader_revision_registers_separate_cohort_once(tmp_path):
    legacy,path,old=legacy_plan(tmp_path);before=path.read_bytes()
    with patch('time.time',return_value=NOW):
        with pytest.raises(ValueError):load_plan(legacy)
        target,meta=resolve_protocol(legacy,tmp_path)
        new=load_plan(target)
        assert meta['created'] and meta['previous_protocol_sha256']==old['sha256']
        assert new['payload']['registered_at_utc']==NOW
        assert meta['protocol_sha256']==new['sha256']!=old['sha256']
        assert target!=legacy and not (target/'forecasts').exists()
        old_game=dict(feature_cutoff_utc=NOW-1,prediction_generated_at_utc=NOW-1,fixture_start_utc=NOW+3600)
        assert admission(old_game,new,NOW)=='ORIGINAL_CAPTURE_PRECEDES_PROTOCOL'
    with patch('time.time',return_value=NOW+300):
        same,again=resolve_protocol(legacy,tmp_path)
        assert same==target and not again['created']
        assert load_plan(same)==new
    assert path.read_bytes()==before
    assert (legacy/'forecasts'/'old-sentinel').read_bytes()==b'OLD_RESEARCH_NOT_RECLASSIFIED'


@pytest.mark.parametrize('changed',[('models.py',),('../ledger_reports.py','models.py')])
def test_other_changes_are_not_implicitly_approved(tmp_path,changed):
    legacy,path,_=legacy_plan(tmp_path,changed);before=path.read_bytes()
    with patch('time.time',return_value=NOW),pytest.raises(ProtocolTransitionError,match='UNAPPROVED'):
        resolve_protocol(legacy,tmp_path)
    assert path.read_bytes()==before
    assert not (tmp_path/'research-protocols').exists()


def test_integrity_and_policy_mismatch_never_register(tmp_path):
    legacy,path,_=legacy_plan(tmp_path,policy=dict(POLICY,minimum_future_games=1))
    with patch('time.time',return_value=NOW),pytest.raises(ProtocolTransitionError,match='LEGACY_PLAN_INVALID'):
        resolve_protocol(legacy,tmp_path)
    assert not (tmp_path/'research-protocols').exists()


def test_no_existing_registration_stays_blocked(tmp_path):
    with pytest.raises(ProtocolTransitionError,match='EXISTING_REGISTRATION_REQUIRED'):
        resolve_protocol(tmp_path/'absent',tmp_path)
    assert not (tmp_path/'research-protocols').exists()


def test_matching_legacy_reused_without_new_cohort(tmp_path):
    legacy,path,w=legacy_plan(tmp_path,changed=())
    with patch('time.time',return_value=NOW):
        target,meta=resolve_protocol(legacy,tmp_path)
    assert target==legacy and meta['protocol_sha256']==w['sha256']
    assert not (tmp_path/'research-protocols').exists()


def test_reader_only_scheduler_opt_in_uses_same_successor_for_capture_and_progress(tmp_path):
    from unittest.mock import Mock
    from hybrid_engine.nba_overnight import NBAOvernightScheduler
    from hybrid_engine.live_nba import LiveNBAHybridService
    legacy,path,old=legacy_plan(tmp_path,('../ledger_reports.py','forward_nba_results.py'))
    before=path.read_bytes()
    service=Mock(spec=LiveNBAHybridService)
    service.ledger=Mock(path=tmp_path/'native.sqlite')
    service.assets=tmp_path/'assets'
    with patch('time.time',return_value=NOW), patch('socket.socket',side_effect=AssertionError('NETWORK')):
        default=NBAOvernightScheduler(service,None,tmp_path/'overnight',legacy)
        assert default.active_protocol()==legacy
        assert not (tmp_path/'research-protocols').exists()
        scheduler=NBAOvernightScheduler(service,None,tmp_path/'overnight',legacy,
                                        reader_rollover_root=tmp_path)
        assert scheduler.protocol_rollover_root is None
        target=scheduler.active_protocol()
        plan=load_plan(target)
        assert plan['sha256']!=old['sha256']
        assert scheduler.protocol_transition['changed_sources']==['../ledger_reports.py','forward_nba_results.py']
        with patch('hybrid_engine.challenger_forward.capture',return_value={
            'inference_location':'OFFLINE','protocol_sha256':plan['sha256']}) as capture, \
             patch('hybrid_engine.challenger_forward.performance',return_value={
            'protocol_sha256':plan['sha256'],'settled':0,'pending':0,'groups':[]}) as progress:
            assert scheduler.capture()['protocol_sha256']==plan['sha256']
            assert scheduler.progress()['protocol_sha256']==plan['sha256']
            assert capture.call_args.args[2]==target
            assert progress.call_args.args[1]==target
        assert not (target/'forecasts').exists()
        assert admission(dict(feature_cutoff_utc=NOW-1,prediction_generated_at_utc=NOW-1,
                              fixture_start_utc=NOW+3600),plan,NOW)=='ORIGINAL_CAPTURE_PRECEDES_PROTOCOL'
    assert path.read_bytes()==before
    assert (legacy/'forecasts'/'old-sentinel').read_bytes()==b'OLD_RESEARCH_NOT_RECLASSIFIED'


def test_reader_only_scheduler_opt_in_still_refuses_unapproved_changes(tmp_path):
    from unittest.mock import Mock
    from hybrid_engine.nba_overnight import NBAOvernightScheduler
    from hybrid_engine.live_nba import LiveNBAHybridService
    legacy,path,_=legacy_plan(tmp_path,('models.py','../ledger_reports.py'))
    before=path.read_bytes()
    service=Mock(spec=LiveNBAHybridService)
    service.ledger=Mock()
    with patch('time.time',return_value=NOW):
        scheduler=NBAOvernightScheduler(service,None,tmp_path/'overnight',legacy,reader_rollover_root=tmp_path)
        with pytest.raises(ProtocolTransitionError,match='UNAPPROVED'):
            scheduler.active_protocol()
    assert path.read_bytes()==before
    assert not (tmp_path/'research-protocols').exists()
