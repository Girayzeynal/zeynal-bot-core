import fcntl
import json
import os
import time
from unittest.mock import patch
import pytest
from hybrid_engine.pipeline_orchestrator import (
    PipelineOrchestrator,CollectorGatekeeperAgent,QuantCalibrationCriticAgent,
    source_failure,conflict_rows,outcome,FILES,read_seal)

def test_serial_sealed_chain_and_presenter_read_only(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    order=[]
    with patch.object(o.collector,'collect',side_effect=lambda now:(order.append(1) or outcome('FALLBACK','COOL_DOWN',{'leagues':{},'legacy':[]},0))), \
         patch.object(o.roster,'audit',side_effect=lambda bundle,now:(order.append(2) or outcome('FALLBACK','COLLECTING_HISTORY',{'leagues':{}},0))), \
         patch.object(o.quant,'audit',side_effect=lambda now:(order.append(3) or outcome('FALLBACK','NO_FINALS',{'reports':{}},0))):
        assert o.tick()=='COMPLETE'
    assert order==[1,2,3]
    folder=next(o.root.glob('cycle-*'));pins=[]
    for i,name in enumerate(FILES):
        w=read_seal(folder/name,i,folder.name[6:],pins);pins.append(w['sha256'])
    before={p:p.read_bytes() for p in folder.iterdir()}
    with patch('socket.socket',side_effect=AssertionError('NETWORK')):
        assert 'COOL_DOWN' in o.render() and 'TelegramPresenterAgent' in o.render()
    assert all(p.read_bytes()==v for p,v in before.items())

def test_lock_excludes_second_writer(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    fd=os.open(o.root/'writer.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with patch.object(o.collector,'collect',side_effect=AssertionError('SECOND WRITER')):
            assert o.tick()=='WAITING_SINGLE_WRITER'
        assert not list(o.root.glob('cycle-*'))
    finally:os.close(fd)

def test_429_cooldown_no_fabricated_fields():
    now=int(time.time())
    f=source_failure([dict(http_status=429,next_attempt_utc=now+1800)],now)
    assert f[0]['status']=='COOL_DOWN'
    row=dict(fixture=None,status='COOL_DOWN',failures=f)
    with patch('hybrid_engine.pipeline_orchestrator.nba_cache',return_value=row),patch('hybrid_engine.pipeline_orchestrator.euro_cache',return_value=row):
        r=CollectorGatekeeperAgent({}).collect(now)
    assert r['status']=='FALLBACK' and r['reason']=='COOL_DOWN'
    assert r['data']['native_requests']==0 and r['data']['market_api_requests']==0
    assert r['data']['leagues']['NBA']['fixture'] is None

def test_conflicting_status_and_day_to_day_not_fake_out():
    rows=[dict(team_id='1',player_id='2',source='ESPN',status='Questionable'),
          dict(team_id='1',player_id='2',source='NBA_OFFICIAL_PDF',status='Out')]
    assert conflict_rows(rows)==[dict(team_id='1',player_id='2',status='CONFLICT')]
    rows[0]['status']='Day-To-Day';rows[1]['status']='Questionable'
    assert conflict_rows(rows)==[]

def test_quant_offline_does_not_write_legacy(tmp_path):
    marker=tmp_path/'original.json';marker.write_text('immutable')
    class Reader:pass
    with patch('socket.socket',side_effect=AssertionError('NETWORK')),patch(
        'hybrid_engine.paired_archive_audit.audit',return_value={'archives':{},'protocols':[]}) as called:
        r=QuantCalibrationCriticAgent({'ledger_reports':Reader()},tmp_path).audit(int(time.time()))
    assert called.call_count==1 and r['data']['network_requests']==0
    assert r['status']=='FALLBACK' and marker.read_text()=='immutable'
    assert list(tmp_path.iterdir())==[marker]

def test_slow_stage_result_refused_before_next_stage(tmp_path):
    o=PipelineOrchestrator(tmp_path,{},limits=(-1,15,90,5))
    with patch.object(o.collector,'collect',return_value=outcome('PASS',None,{'untrusted':'late'},1)), \
        patch.object(o.roster,'audit',side_effect=lambda bundle,now:outcome('FALLBACK','NO_INPUT',{'received':bundle},0)):
        assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('cycle-*'))
    first=json.loads((folder/FILES[0]).read_text())['payload']
    second=json.loads((folder/FILES[1]).read_text())['payload']
    assert first['reason']=='STAGE_DEADLINE_EXCEEDED' and second['data']['received']=={}

def test_tampering_refused(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    path=next(o.root.glob('cycle-*'))/FILES[0]
    value=json.loads(path.read_text());value['payload']['records']=999
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError,match='SEAL_REFUSED'):o.render()


def test_real_native_cache_source_envelope_and_freshness(tmp_path):
    """Actual archive parser + catalog binding, synthetic native data only."""
    from types import SimpleNamespace
    from datetime import datetime,timezone
    from tests.test_europe_integration import Source
    from tests.test_europe_prematch import START
    from hybrid_engine.data_agent_live import LiveDataAgent
    from hybrid_engine.europe_models import catalog,season_url
    from hybrid_engine.euroleague_forward_players import target_for
    from hybrid_engine.pipeline_orchestrator import euro_cache,native_receipt
    now=START-3600
    with patch('time.time',return_value=now):
        source=Source('EUROLEAGUE',lambda:now)
        for g in source.raw['data']:
            if not g['played']:g['utcDate']=datetime.fromtimestamp(START,timezone.utc).isoformat()
        receipt=source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026))
        bundle=catalog(receipt,'EUROLEAGUE',2026)
        fixture=next(g for g in bundle['payload']['fixtures'] if not g['completed'])
        a=LiveDataAgent(tmp_path/'native')
        assert a._save(a.raw,'source',receipt)
        raw=next(a.raw.glob('source-*.json'))
        assert native_receipt(a.raw,raw,now)==receipt
        owner=SimpleNamespace(agent=a,last=dict(fixture_id=fixture['canonical_id']),records=tmp_path/'no-candidates')
        before={p:p.read_bytes() for p in a.raw.iterdir()}
        with patch('socket.socket',side_effect=AssertionError('NETWORK')):
            result=euro_cache({'euroleague_forward_players':owner},now)
            assert result['fixture']['fixture_id']==fixture['canonical_id']
            assert result['status']=='COLLECTING_HISTORY'
            assert result['registration'] is None and result['market'] is None
            assert euro_cache({'euroleague_forward_players':owner},now+241)['status']=='FIXTURE_CACHE_STALE'
        assert all(p.read_bytes()==v for p,v in before.items())

def test_roster_offline_passes_six_pinned_minute_rows_without_guessing_out():
    from hybrid_engine.pipeline_orchestrator import RosterMinutesAuditorAgent
    now=int(time.time());fixture=dict(fixture_id='a'*64,tipoff_utc=now+3600,teams=['A','B'])
    registration=dict(teams={side:dict(team_id=team,observed_at_utc=now-1,
        players=[team+str(i) for i in range(8)]) for side,team in [('home','A'),('away','B')]})
    history=[dict(fixture_id=str(i),start_utc=now-(i+1)*86400,
        team_ids={'home':'A','away':'B'},minutes={s:{t+str(j):25. for j in range(8)}
        for s,t in [('home','A'),('away','B')]}) for i in range(6)]
    source=dict(fixture=fixture,registration=registration,history=history,context={},participation_receipts=[])
    with patch('socket.socket',side_effect=AssertionError('NETWORK')),patch(
            'hybrid_engine.europe_injury_public_sources.bind_participation',return_value={'status':'NO_ADMITTED_REPORTS','players':[]}):
        out=RosterMinutesAuditorAgent().audit({'leagues':{'EUROLEAGUE':source}},now)
    r=out['data']['leagues']['EUROLEAGUE']
    assert r['history_coverage']=={'home':6,'away':6}
    assert r['S1']['status']=='HISTORICAL_MINUTES_PRIOR_NOT_SCORE'
    assert all(abs(sum(v.values())-200)<1e-6 for v in r['S1']['minutes'].values())
    assert r['S2'] is None and out['status']=='FALLBACK'

def test_archive_byte_budget_no_old_record_deleted(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('cycle-*'));before={p:p.read_bytes() for p in folder.iterdir()}
    with patch('hybrid_engine.pipeline_orchestrator.MAX_ARCHIVE_BYTES',1):
        assert o.tick()=='AGENT_ARCHIVE_BYTE_LIMIT'
    assert len(list(o.root.glob('cycle-*')))==1
    assert all(p.read_bytes()==v for p,v in before.items())


def test_seal_failure_reports_exact_agent_and_keeps_original_bytes(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('cycle-*'))
    path=folder/FILES[2];w=json.loads(path.read_text());w['payload']['records']+=1
    path.write_text(json.dumps(w));before={p:p.read_bytes() for p in folder.iterdir()}
    report=o.render_safe()
    assert 'QuantCalibrationCriticAgent' in report and 'quant_audit_report.json' in report
    assert 'SHA_MISMATCH' in report and 'TelegramPresenterAgent' not in report
    assert all(p.read_bytes()==raw for p,raw in before.items())


def test_missing_stage_is_not_reported_as_bad_digest(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('cycle-*'));(folder/FILES[3]).unlink()
    report=o.render_safe()
    assert 'TelegramPresenterAgent' in report and 'FILE_MISSING_OR_NOT_REGULAR' in report
    assert 'SHA_MISMATCH' not in report


def test_valid_hash_with_wrong_upstream_ref_is_refused(tmp_path):
    from core.team_identity import digest
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    path=next(o.root.glob('cycle-*'))/FILES[1];w=json.loads(path.read_text())
    w['payload']['upstream_sha256']=['a'*64];w['sha256']=digest(w['payload'])
    path.write_text(json.dumps(w))
    assert 'FIELD_UPSTREAM_SHA256' in o.render_safe()


def test_presenter_fallback_keeps_verified_prefix_visible(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    with patch.object(o.presenter,'present',side_effect=ValueError('PRESENTATION_FAILED')):
        assert o.tick()=='COMPLETE'
    report=o.render_safe()
    assert 'Sunum FALLBACK' in report and 'PRESENTATION_FAILED' in report
    assert 'CollectorGatekeeperAgent' in report and 'QuantCalibrationCriticAgent' in report


def test_unpublished_stage_progress_not_success(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    o.running=True;o.active_stage='QuantCalibrationCriticAgent'
    o.last_verified_stages=(('CollectorGatekeeperAgent','FALLBACK','a'*12),)
    report=o.render_safe()
    assert 'HENÜZ YAYIMLANMADI' in report and 'WAITING' in report
    assert 'QuantCalibrationCriticAgent' in report and not list(o.root.glob('cycle-*'))
