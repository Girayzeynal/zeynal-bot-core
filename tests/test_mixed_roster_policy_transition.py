"""Regressions for the official mixed-role roster and immutable policy transition."""
from copy import copy
import json
import time
from unittest.mock import patch
import pytest
from hybrid_engine.europe_native_roster_source import parse_native
from hybrid_engine.euroleague_policy_history import (
    PREVIOUS_POLICY,PolicyHistoryEuroLeagueForwardPlayers)
from hybrid_engine.europe_prematch import AutomaticEuropeanService
from hybrid_engine.euroleague_forward_players import EuroLeagueForwardPlayers


def test_mixed_role_limits_and_identity_guards():
    now=int(time.time())
    players=[dict(type='J',person=dict(name='Synthetic '+str(i),code=str(i)),
        club=dict(code='TEL'),season=dict(code='E2026')) for i in range(17)]
    staff=[dict(type='Z') for _ in range(56)]
    def parse(rows):
        return parse_native(dict(status='RECEIVED',body=json.dumps(rows).encode(),
            observed_at_utc=now),'EUROLEAGUE','2026/2027','TEL',now=now)
    result=parse(players+staff)
    assert result['named_players']==result['mapped_player_ids']==17
    assert result['player_status_verified'] is False and result['model_input'] is False
    with pytest.raises(ValueError,match='CLUB_PAYLOAD_SHAPE'):parse(players+staff*3)
    with pytest.raises(ValueError,match='CLUB_PAYLOAD_SHAPE'):parse(players+[{}]*56)
    with pytest.raises(ValueError,match='PLAYER_COUNT_LIMIT'):parse(players*3)
    with pytest.raises(ValueError,match='DUPLICATE_PLAYER_CODE'):parse(players+staff+[players[0]])
    with pytest.raises(ValueError,match='IDENTITY_CONFLICT'):
        parse([dict(players[0],club=dict(code='BAS'))]+players[1:]+staff)


def test_previous_policy_is_read_only_and_not_combined(tmp_path):
    service=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',lambda *x:None)
    owner=PolicyHistoryEuroLeagueForwardPlayers(service,tmp_path/'forward')
    assert owner.policy!=PREVIOUS_POLICY
    prior=copy(owner);prior.policy=PREVIOUS_POLICY
    prior.protocol=owner.root/'protocols'/PREVIOUS_POLICY
    prior.records=prior.protocol/'records';prior.assets=prior.protocol/'assets'
    prior.records.mkdir(parents=True);prior.assets.mkdir()
    now=int(time.time());fid='a'*64
    original=dict(version='model',fixture=dict(canonical_id=fid))
    target=dict(fixture_id=fid,fixture_start_utc=now+3600)
    assert prior._store('S1',target,original,now,{}, {},{},dict(raw='synthetic'))
    before={p:p.read_bytes() for p in prior.protocol.rglob('*.json')}
    with patch('hybrid_engine.euroleague_forward_players.original_rows',
            return_value=(None,[dict(payload=original)])),patch(
            'hybrid_engine.euroleague_forward_players.calibration_inputs',return_value=[]):
        report=owner.report()
    assert report['registered_candidates']==0
    old=report['previous_policy_archive']
    assert old['status']=='VERIFIED_SEPARATE_RESEARCH_ARCHIVE'
    assert old['registered_candidates']==1 and old['combined_with_active'] is False
    assert old['last_candidates'][0]['fixture_id']==fid
    assert old['paired']['historical']['S1']['n']==0
    assert before=={p:p.read_bytes() for p in prior.protocol.rglob('*.json')}
    assert not list(owner.records.glob('*.json'))
