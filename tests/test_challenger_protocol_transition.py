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
