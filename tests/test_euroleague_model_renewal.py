import json
from pathlib import Path
from unittest.mock import patch

import pytest

from core.team_identity import digest
from hybrid_engine.europe_models import prepare,PreparedEurope,season_url
from hybrid_engine.euroleague_model_renewal import (EuroLeagueModelRenewal,require_current_model,
    TRAIN_AT,RETRY_AT,EXPIRE_AT)
from tests.test_europe_integration import Source
from tests.test_season_archive_audit import NOW


@pytest.fixture
def setup(tmp_path):
    now=[NOW];root=tmp_path/'models'
    source=Source('EUROLEAGUE',lambda:now[0])
    with patch('time.time',side_effect=lambda:now[0]),patch('hybrid_engine.euroleague_model_renewal.fetch_document',source):
        old=prepare(root,'EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
        protected={p:p.read_bytes() for p in root.glob('*.json')}
        forecast=tmp_path/'euroleague'/'first-original.json'
        forecast.parent.mkdir();forecast.write_bytes(b'immutable original forecast')
        protected[forecast]=forecast.read_bytes()
        source.calls.clear()
        yield now,root,source,old,protected
        for path,data in protected.items():assert path.read_bytes()==data


def test_48h_success_and_next_loader_automatically_uses_new_model(setup):
    now,root,source,old,_=setup;w=EuroLeagueModelRenewal(root)
    now[0]=NOW+TRAIN_AT-1
    assert w.tick()['status']=='NOT_DUE' and not source.calls
    now[0]+=1
    r=w.tick();assert r['status']=='RENEWED',r
    assert r['native_requests']==1 and r['market_api_requests']==0 and not r['forecast_written']
    assert source.calls==[season_url('EUROLEAGUE',2026)]
    assert r['new_model_sha256']!=old['sha256']
    assert PreparedEurope(root,'EUROLEAGUE',2026).sha256==r['new_model_sha256']
    assert len(list(root.glob('prepared-EUROLEAGUE-*.json')))==2
    assert EuroLeagueModelRenewal(root).tick()['status']=='NOT_DUE'


def test_48_failure_60_retry_after_restart_and_old_stays_loadable(setup):
    now,root,source,old,_=setup;source.offline=True;now[0]=NOW+TRAIN_AT
    first=EuroLeagueModelRenewal(root).tick()
    assert first['status']=='RENEWAL_FAILED' and first['http_status']==403
    assert PreparedEurope(root,'EUROLEAGUE',2026).sha256==old['sha256']
    now[0]=NOW+RETRY_AT-1
    assert EuroLeagueModelRenewal(root).tick()['status']=='PHASE_ALREADY_ATTEMPTED'
    assert len(source.calls)==1
    source.offline=False;now[0]+=1
    retry=EuroLeagueModelRenewal(root).tick()
    assert retry['phase']=='RETRY_60H' and retry['status']=='RENEWED',retry
    assert len(source.calls)==2 and retry['market_api_requests']==0


def test_72h_gate_keeps_old_bytes_and_refuses_new_score_until_recovery(setup):
    now,root,source,old,_=setup;source.offline=True
    for elapsed in (TRAIN_AT,RETRY_AT,EXPIRE_AT):
        now[0]=NOW+elapsed;r=EuroLeagueModelRenewal(root).tick()
        assert r['status']=='RENEWAL_FAILED'
    assert r['safety_gate']=='CLOSED_72H'
    # Existing loader accepts exact boundary; new admission closes at 72h.
    with pytest.raises(ValueError,match='SCOPE_SOURCE_OR_AGE'):
        require_current_model(PreparedEurope(root,'EUROLEAGUE',2026))
    now[0]+=1
    with pytest.raises(ValueError,match='SCOPE_SOURCE_OR_AGE'):PreparedEurope(root,'EUROLEAGUE',2026)
    assert len(list(root.glob('prepared-EUROLEAGUE-*.json')))==1
    assert EuroLeagueModelRenewal(root).tick()['status']=='PHASE_ALREADY_ATTEMPTED'
    assert len(source.calls)==3
    now[0]=NOW+EXPIRE_AT+6*3600;source.offline=False
    r=EuroLeagueModelRenewal(root).tick();assert r['status']=='RENEWED',r
    require_current_model(PreparedEurope(root,'EUROLEAGUE',2026))


def test_corrupt_candidate_refused_before_publication(setup):
    now,root,source,old,_=setup;now[0]=NOW+TRAIN_AT
    def corrupt(directory,*args):
        r=prepare(directory,*args);path=Path(r['path'])
        w=json.loads(path.read_text());w['payload']['model']['coefficients'][0]+=1
        path.write_text(json.dumps(w));return r
    with patch('hybrid_engine.euroleague_model_renewal.prepare',side_effect=corrupt):
        r=EuroLeagueModelRenewal(root).tick()
    assert r['status']=='RENEWAL_FAILED'
    assert len(list(root.glob('prepared-EUROLEAGUE-*.json')))==1
    assert PreparedEurope(root,'EUROLEAGUE',2026).sha256==old['sha256']


def test_missing_model_native_recovery_and_eurocup_untouched(tmp_path):
    with patch('time.time',return_value=NOW):
        source=Source('EUROLEAGUE');cup=Source('EUROCUP')
        root=tmp_path/'models'
        old=prepare(root,'EUROCUP',2026,cup('EUROLEAGUE_LIVE',season_url('EUROCUP',2026)))
        before={p:p.read_bytes() for p in root.glob('*.json')}
        with patch('hybrid_engine.euroleague_model_renewal.fetch_document',source):
            r=EuroLeagueModelRenewal(root).tick()
        assert r['status']=='RENEWED' and r['phase'].startswith('MISSING_RECOVERY')
        assert r['market_api_requests']==0
        assert PreparedEurope(root,'EUROCUP',2026).sha256==old['sha256']
        for p,raw in before.items():assert p.read_bytes()==raw


def test_corrupt_existing_envelope_blocks_without_network(setup):
    now,root,source,old,protected=setup
    path=Path(old['path']);raw=path.read_bytes()
    try:
        path.write_text('{}');now[0]=NOW+TRAIN_AT
        r=EuroLeagueModelRenewal(root).tick()
        assert r['status']=='RENEWAL_BLOCKED' and r['native_requests']==0 and not source.calls
    finally:path.write_bytes(raw)



def test_real_inference_adapter_replays_original_after_expiry_and_uses_renewed_model(tmp_path):
    import asyncio
    from datetime import datetime,timezone
    from hybrid_engine.europe_prematch import AutomaticEuropeanService,candidates

    async def run():
        now=[NOW];root=tmp_path/'models'
        source=Source('EUROLEAGUE',lambda:now[0])
        pending=[g for g in source.raw['data'] if not g['played']]
        assert len(pending)==2
        pending[1]['utcDate']=datetime.fromtimestamp(NOW+EXPIRE_AT+3600,timezone.utc).isoformat()
        with patch('time.time',side_effect=lambda:now[0]),patch('hybrid_engine.euroleague_model_renewal.fetch_document',source):
            old=prepare(root,'EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
            service=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',root,source)
            target=candidates(service,now[0])['selected'][0]
            async def analyze(t):return await service.analyze('EUROLEAGUE',t['day'],t['home'],t['away'])
            first=await analyze(target)
            assert first['new_record'] and first['status']=='EUROPE_HYBRID_OK',first
            original={p:p.read_bytes() for p in service.registry.root.glob('*.json')}
            now[0]=NOW+EXPIRE_AT
            later=candidates(service,now[0])['selected'][0]
            refused=await analyze(later)
            assert refused['status']=='ABSTAIN' and refused['stage']=='MODEL_LOAD',refused
            assert refused['reason']=='EUROPE_MODEL_SCOPE_SOURCE_OR_AGE'
            replay=await analyze(target)
            assert replay['status']=='EUROPE_HYBRID_OK' and not replay['new_record']
            assert replay['forecast_sha256']==first['forecast_sha256']
            renewed=EuroLeagueModelRenewal(root).tick()
            assert renewed['status']=='RENEWED',renewed
            second=await analyze(later)
            assert second['new_record'] and second['status']=='EUROPE_HYBRID_OK',second
            records=service.registry.records()
            assert len(records)==2
            assert {r['payload']['version'] for r in records}=={old['sha256'],renewed['new_model_sha256']}
            for path,raw in original.items():assert path.read_bytes()==raw
    asyncio.run(run())
