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
    folder=next(o.root.glob('generation-*'));pins=[]
    for i,name in enumerate(FILES):
        w=read_seal(folder/name,i,folder.name.split('-',1)[1],pins);pins.append(w['sha256'])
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
        assert not list(o.root.glob('generation-*'))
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
    folder=next(o.root.glob('generation-*'))
    first=json.loads((folder/FILES[0]).read_text())['payload']
    second=json.loads((folder/FILES[1]).read_text())['payload']
    assert first['reason']=='STAGE_DEADLINE_EXCEEDED' and second['data']['received']=={}

def test_tampering_refused(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    path=next(o.root.glob('generation-*'))/FILES[0]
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
            assert result['fixture']['source_observed_at_utc']==receipt['observed_at_utc']
            assert result['fixture']['source_valid_until_utc']==receipt['observed_at_utc']+240
            with patch('hybrid_engine.pipeline_orchestrator.NativeCacheReader.archived_euro_registration',
                       side_effect=ValueError('NATIVE_ROSTER_CLUB_PAYLOAD_SHAPE')):
                refused=euro_cache({'euroleague_forward_players':owner},now)
            assert refused['status']=='UNVERIFIED'
            assert refused['reason']=='NATIVE_ROSTER_CLUB_PAYLOAD_SHAPE'
            assert refused['fixture']==result['fixture']
            assert refused['registration'] is None and refused['history']==[]
            assert refused['registration_diagnostics']['away']['reason']=='REGISTRATION_RECEIPT_MISSING'
            assert euro_cache({'euroleague_forward_players':owner},now+241)['status']=='FIXTURE_CACHE_STALE'
        assert all(p.read_bytes()==v for p,v in before.items())

def test_cooldown_keeps_historical_identity_but_not_active_evidence():
    now=int(time.time())
    fixture=dict(fixture_id='a'*64,tipoff_utc=now+3600,
        source_sha256='b'*64,source_observed_at_utc=now,
        source_valid_until_utc=now+240)
    good=dict(fixture=fixture,status='UNVERIFIED',registration=None,history=[],failures=[])
    stale=dict(fixture=None,status='COOL_DOWN',failures=[])
    collector=CollectorGatekeeperAgent({})
    with patch('hybrid_engine.pipeline_orchestrator.nba_cache',return_value=stale),patch(
            'hybrid_engine.pipeline_orchestrator.euro_cache',side_effect=[good,dict(stale)]):
        collector.collect(now)
        row=collector.collect(now+300)['data']['leagues']['EUROLEAGUE']
    assert row['fixture'] is None
    assert row['last_verified_fixture']==fixture
    assert row['last_verified_fixture_scope']=='HISTORICAL_IDENTITY_ONLY'
    assert row['last_verified_fixture']['source_valid_until_utc']<now+300

def test_roster_shape_diagnostic_never_admits_oversized_or_wrapped_document():
    from types import SimpleNamespace
    from hybrid_engine.europe_native_roster_source import endpoint
    from hybrid_engine.pipeline_orchestrator import euro_registration_diagnostics
    now=int(time.time())
    target=dict(league='EuroLeague',season='2026/2027',home_team_id='BAS',away_team_id='TEL')
    urls=[endpoint('EUROLEAGUE',target['season'],target[s+'_team_id']) for s in ('home','away')]
    docs=[dict(data=[]),[{}]*51]
    def read(path,url,cutoff,registration=False):
        assert registration and cutoff==now
        return dict(document=docs[path],document_sha256=str(path+1)*64,observed_at_utc=now-10)
    cache=SimpleNamespace(euro_history_index={u:(now,i) for i,u in enumerate(urls)},_historical_receipt=read)
    result=euro_registration_diagnostics(cache,target,now)
    assert result['home']['payload_type']=='dict'
    assert result['away']['payload_type']=='list' and result['away']['payload_count']==51
    for row in result.values():
        assert row['status']=='UNVERIFIED' and row['reason']=='NATIVE_ROSTER_CLUB_PAYLOAD_SHAPE'
        assert row['source_observed_at_utc']==now-10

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
    folder=next(o.root.glob('generation-*'));before={p:p.read_bytes() for p in folder.iterdir()}
    with patch('hybrid_engine.pipeline_orchestrator.MAX_ARCHIVE_BYTES',1):
        assert o.tick()=='AGENT_ARCHIVE_BYTE_LIMIT'
    assert len(list(o.root.glob('generation-*')))==1
    assert all(p.read_bytes()==v for p,v in before.items())


def test_seal_failure_reports_exact_agent_and_keeps_original_bytes(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('generation-*'))
    path=folder/FILES[2];w=json.loads(path.read_text());w['payload']['records']+=1
    path.write_text(json.dumps(w));before={p:p.read_bytes() for p in folder.iterdir()}
    report=o.render_safe()
    assert 'QuantCalibrationCriticAgent' in report and 'quant_audit_report.json' in report
    assert 'SHA_MISMATCH' in report and 'TelegramPresenterAgent' not in report
    assert all(p.read_bytes()==raw for p,raw in before.items())


def test_missing_stage_is_not_reported_as_bad_digest(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('generation-*'));(folder/FILES[3]).unlink()
    report=o.render_safe()
    assert 'TelegramPresenterAgent' in report and 'FILE_MISSING_OR_NOT_REGULAR' in report
    assert 'SHA_MISMATCH' not in report


def test_valid_hash_with_wrong_upstream_ref_is_refused(tmp_path):
    from core.team_identity import digest
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    path=next(o.root.glob('generation-*'))/FILES[1];w=json.loads(path.read_text())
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
    assert 'QuantCalibrationCriticAgent' in report and not list(o.root.glob('generation-*'))


def test_legacy_missing_collector_does_not_block_recovery(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/'cycle-1700000000000000000';old.mkdir()
    evidence=old/FILES[2];evidence.write_bytes(b'old incomplete evidence')
    before=evidence.read_bytes()
    report=o.render_safe()
    assert 'FILE_MISSING_OR_NOT_REGULAR' in report and '1700000000000000000' in report
    assert o.tick()=='COMPLETE'
    assert evidence.read_bytes()==before and not (old/FILES[0]).exists()
    assert 'Yayımlanmamış/eksik çevrim: 1' in o.render_safe()
    assert 'TelegramPresenterAgent' in o.render_safe()


def test_uncommitted_generation_not_selected_after_restart(tmp_path):
    from hybrid_engine.pipeline_orchestrator import COMMIT_FILE
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    saved=next(o.root.glob('generation-*'));before={p:p.read_bytes() for p in saved.iterdir()}
    partial=o.root/'generation-9999999999999999999';partial.mkdir()
    (partial/FILES[0]).write_text('not sealed')
    restarted=PipelineOrchestrator(tmp_path,{})
    report=restarted.render_safe()
    assert 'Yayımlanmamış/eksik çevrim: 1' in report and saved.name.split('-',1)[1] in report
    assert '9999999999999999999' not in report
    assert restarted.tick()=='COMPLETE'
    assert not (partial/COMMIT_FILE).exists()
    assert all(p.read_bytes()==v for p,v in before.items())


def test_commit_marker_written_last_and_no_directory_rename(tmp_path):
    from hybrid_engine.pipeline_orchestrator import COMMIT_FILE
    from hybrid_engine.boxes import publish_json
    o=PipelineOrchestrator(tmp_path,{})
    order=[]
    def write(path,value):
        order.append(path.name)
        if path.name==COMMIT_FILE:
            assert all((path.parent/name).is_file() for name in FILES)
        publish_json(path,value)
    with patch('hybrid_engine.pipeline_orchestrator.publish_json',side_effect=write), \
            patch('hybrid_engine.pipeline_orchestrator.os.rename',side_effect=AssertionError('NO DIRECTORY RENAME')):
        assert o.tick()=='COMPLETE'
    assert order==[*FILES,COMMIT_FILE]
    path=next(o.root.glob('generation-*'))/COMMIT_FILE
    w=json.loads(path.read_text());w['payload']['stage_sha256'][0]='a'*64;path.write_text(json.dumps(w))
    assert 'COMMIT_MARKER_REFUSED' in o.render_safe()


def test_failed_generation_kept_and_next_cycle_recovers(tmp_path):
    from hybrid_engine.pipeline_orchestrator import COMMIT_FILE
    from hybrid_engine.boxes import publish_json
    o=PipelineOrchestrator(tmp_path,{})
    def write(path,value):
        if path.name==FILES[1]:raise OSError('synthetic I/O failure')
        publish_json(path,value)
    with patch('hybrid_engine.pipeline_orchestrator.publish_json',side_effect=write):
        assert o.tick()=='REPORT_FILE_ACCESS_OR_IO'
    old=next(o.root.glob('generation-*'))
    assert (old/FILES[0]).is_file() and not (old/COMMIT_FILE).exists()
    before=(old/FILES[0]).read_bytes()
    assert o.tick()=='COMPLETE'
    assert (old/FILES[0]).read_bytes()==before
    assert 'Yayımlanmamış/eksik çevrim: 1' in o.render_safe()


def test_central_writer_works_without_hardlink_or_rename(tmp_path):
    import stat
    from hybrid_engine.pipeline_orchestrator import COMMIT_FILE
    o=PipelineOrchestrator(tmp_path,{})
    old_umask=os.umask(0o777)
    try:
        with patch('hybrid_engine.pipeline_orchestrator.os.link',side_effect=PermissionError('hardlink refused')), \
             patch('hybrid_engine.pipeline_orchestrator.os.rename',side_effect=PermissionError('rename refused')):
            assert o.tick()=='COMPLETE',o.last_failure
    finally:os.umask(old_umask)
    folder=next(o.root.glob('generation-*'))
    assert stat.S_IMODE(folder.stat().st_mode)==0o700
    assert stat.S_IMODE((o.root/'writer.lock').stat().st_mode)==0o600
    assert all(stat.S_IMODE((folder/name).stat().st_mode)==0o600 for name in (*FILES,COMMIT_FILE))
    assert 'TelegramPresenterAgent' in o.render_safe()


def test_owner_permission_repair_preserves_bytes(tmp_path):
    import stat
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('generation-*'))
    file=folder/FILES[0];raw=file.read_bytes()
    file.chmod(0o200);folder.chmod(0o300)
    try:
        assert o.tick()=='COMPLETE',o.last_failure
        assert file.read_bytes()==raw
        assert stat.S_IMODE(file.stat().st_mode)==0o600
        assert stat.S_IMODE(folder.stat().st_mode)==0o700
        assert len(o.permission_repairs)==2
    finally:folder.chmod(0o700);file.chmod(0o600)


def test_permission_error_reports_exact_directory_and_operation(tmp_path):
    import errno
    from pathlib import Path
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('generation-*'))
    original=Path.iterdir
    def denied(path):
        if path==folder:raise PermissionError(errno.EACCES,'Permission denied',str(path))
        return original(path)
    before={p:p.read_bytes() for p in folder.iterdir()}
    with patch.object(Path,'iterdir',denied):
        text=o.render_safe()
        assert 'GENERATION_LIST' in text and str(folder) in text
        assert 'errno=13' in text and 'PermissionError' in text
        assert o.tick()=='COMPLETE',o.last_failure
        assert o.blocked_cycles[0]['error'].operation=='GENERATION_LIST'
        assert o.blocked_cycles[0]['folder']==folder
        assert 'Son erişilebilir mühürlü çevrim' in o.render_safe()
    assert all(p.read_bytes()==raw for p,raw in before.items())


def test_reader_never_repairs_or_scans_while_writer_active(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    fd=os.open(o.root/'writer.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with patch('hybrid_engine.pipeline_orchestrator.archive_inventory',side_effect=AssertionError('RACING_SCAN')):
            assert 'SINGLE_WRITER_ACTIVE' in o.render_safe()
    finally:os.close(fd)


def test_foreign_owner_permissions_refused_without_chmod(tmp_path):
    from hybrid_engine.pipeline_orchestrator import owned_access,CentralIOError
    from pathlib import Path
    path=tmp_path/'owned-test';path.mkdir(mode=0o300)
    try:
        with patch('hybrid_engine.pipeline_orchestrator.os.geteuid',return_value=path.stat().st_uid+1), \
             patch.object(Path,'chmod',side_effect=AssertionError('FOREIGN_CHMOD')):
            with pytest.raises(CentralIOError) as exc:owned_access(path,0o500,'DIRECTORY',[])
            assert 'OWNER_MISMATCH_NO_CHMOD' in exc.value.report()
    finally:path.chmod(0o700)


def test_exclusive_file_never_overwrites(tmp_path):
    from hybrid_engine.pipeline_orchestrator import publish_json,CentralIOError
    p=tmp_path/'evidence.json';publish_json(p,{'first':True});before=p.read_bytes()
    with pytest.raises(CentralIOError) as exc:publish_json(p,{'first':False})
    assert 'EXCLUSIVE_JSON_CREATE' in exc.value.report()
    assert p.read_bytes()==before


@pytest.mark.parametrize('errnum',[1,13])
def test_legacy_entry_lstat_denied_preserved_new_generation_recovers(tmp_path,errnum):
    from pathlib import Path
    from hybrid_engine.pipeline_orchestrator import archive_inventory,BLOCKED_CYCLE_RESERVE
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/'cycle-1796294466971926737';old.mkdir(mode=0o700)
    child=old/FILES[0];child.write_bytes(b'legacy inaccessible evidence')
    raw=child.read_bytes();mode=child.stat().st_mode;original=Path.lstat
    def denied(path,*args,**kwargs):
        if path==child:raise PermissionError(errnum,'Operation not permitted',str(path))
        return original(path,*args,**kwargs)
    with patch.object(Path,'lstat',denied):
        text=o.render_safe()
        assert 'AGENT_ARCHIVE_ACCESS_PARTIAL' in text and 'ENTRY_LSTAT' in text
        assert str(child) in text and 'errno='+str(errnum) in text
        assert 'Geçerli erişilebilir çevrim yok' in text
        assert o.tick()=='COMPLETE',o.last_failure
        blocked=[];folders,used,ready,incomplete=archive_inventory(o.root,blocked=blocked)
        assert len(folders)==2 and len(ready)==1 and len(blocked)==1
        assert used>=BLOCKED_CYCLE_RESERVE
        assert blocked[0]['folder']==old and blocked[0]['error'].path==child
        restarted=PipelineOrchestrator(tmp_path,{})
        text=restarted.render_safe()
        assert 'AGENT_ARCHIVE_ACCESS_PARTIAL' in text and 'TelegramPresenterAgent' in text
        assert ready[0].name.split('-',1)[1] in text
    assert child.read_bytes()==raw and child.stat().st_mode==mode


def test_foreign_generation_even_readable_is_not_admitted(tmp_path):
    from pathlib import Path
    from types import SimpleNamespace
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/'cycle-1796294466971926737';old.mkdir()
    child=old/FILES[0];child.write_bytes(b'other user')
    original=Path.lstat
    def foreign(path,*args,**kwargs):
        result=original(path,*args,**kwargs)
        if path==old:return SimpleNamespace(st_mode=result.st_mode,st_uid=os.geteuid()+1,st_gid=result.st_gid)
        if path==child:raise AssertionError('foreign child was traversed')
        return result
    with patch.object(Path,'lstat',foreign):
        assert o.tick()=='COMPLETE',o.last_failure
        assert 'GENERATION_OWNER' in o.render_safe()
        assert 'OWNER_MISMATCH_NO_CHMOD' in o.render_safe()
    assert child.read_bytes()==b'other user'


def test_blocked_size_reservation_cannot_bypass_capacity(tmp_path):
    from pathlib import Path
    from hybrid_engine.pipeline_orchestrator import BLOCKED_CYCLE_RESERVE
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/'cycle-1796294466971926737';old.mkdir()
    child=old/FILES[0];child.write_bytes(b'legacy')
    original=Path.lstat
    def denied(path,*args,**kwargs):
        if path==child:raise PermissionError(1,'Operation not permitted',str(path))
        return original(path,*args,**kwargs)
    with patch.object(Path,'lstat',denied),patch('hybrid_engine.pipeline_orchestrator.MAX_ARCHIVE_BYTES',BLOCKED_CYCLE_RESERVE):
        assert o.tick()=='AGENT_ARCHIVE_BYTE_LIMIT'
        assert not list(o.root.glob('generation-*'))
        assert 'ENTRY_LSTAT' in o.render_safe()
    assert child.read_bytes()==b'legacy'


def test_latest_read_denied_uses_previous_verified_only(tmp_path):
    from pathlib import Path
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    earlier=next(o.root.glob('generation-*'))
    assert o.tick()=='COMPLETE'
    later=sorted(o.root.glob('generation-*'))[-1]
    denied_file=later/FILES[0];original=Path.read_text
    def denied(path,*args,**kwargs):
        if path==denied_file:raise PermissionError(1,'Operation not permitted',str(path))
        return original(path,*args,**kwargs)
    with patch.object(Path,'read_text',denied):
        text=o.render_safe()
        assert 'SEAL_READ' in text and str(denied_file) in text
        assert 'Son erişilebilir mühürlü çevrim' in text
        assert 'Çevrim '+earlier.name.split('-',1)[1] in text


def test_nonpermission_io_error_stays_fail_closed(tmp_path):
    from pathlib import Path
    import errno
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/'cycle-1796294466971926737';old.mkdir()
    child=old/FILES[0];child.write_bytes(b'legacy')
    original=Path.lstat
    def denied(path,*args,**kwargs):
        if path==child:raise OSError(errno.EIO,'I/O error',str(path))
        return original(path,*args,**kwargs)
    with patch.object(Path,'lstat',denied):
        assert o.tick()=='REPORT_FILE_ACCESS_OR_IO'
        assert not list(o.root.glob('generation-*'))
        assert 'AGENT_READ_FAILED' in o.render_safe()
    assert child.read_bytes()==b'legacy'


def test_paired_budget_preflight_skips_expensive_labels(tmp_path):
    from hybrid_engine.paired_archive_audit import MAX_PROTOCOLS
    root=tmp_path/'research-protocols'/'nba-v3'
    for i in range(MAX_PROTOCOLS+1):
        p=root/('protocol-'+str(i));p.mkdir(parents=True);(p/'plan.json').write_text('{}')
    class Reader:
        def read(self,*args):raise AssertionError('LABEL_SCAN_NOT_ALLOWED')
    with patch('hybrid_engine.paired_archive_audit.audit',side_effect=AssertionError('OVER_BUDGET_SCAN')):
        r=QuantCalibrationCriticAgent({'ledger_reports':Reader()},tmp_path).audit(int(time.time()))
    assert r['status']=='FALLBACK'
    assert r['data']['errors']['paired_archive']=='PAIRED_AUDIT_PROTOCOL_SCAN_BUDGET'
    assert r['data']['performance']['paired_preflight']['observed_at_least']==MAX_PROTOCOLS+1


def test_quant_cache_reuses_unchanged_report_invalidates_on_db_wal_and_asset(tmp_path):
    from hybrid_engine.pipeline_orchestrator import QuantReportCache,ledger_inputs
    from unittest.mock import Mock
    db=tmp_path/'ledger.sqlite';db.write_bytes(b'original')
    records=tmp_path/'records';records.mkdir();asset=records/'asset.json';asset.write_bytes(b'one')
    c=QuantReportCache();fn=Mock(return_value={'status':'VERIFIED_LIVE_REPORT','n':11})
    paths=ledger_inputs(db)+[records];accept=lambda r:r['status']=='VERIFIED_LIVE_REPORT'
    a,m=c.run('fixed',fn,paths,100,accept)
    b,n=c.run('fixed',fn,paths,101,accept)
    assert a==b and fn.call_count==1 and n['mode']=='UNCHANGED_CACHE'
    assert n['verified_at_utc']==100 and n['report_sha256']==m['report_sha256']
    b['n']=999
    assert c.run('fixed',fn,paths,102,accept)[0]['n']==11
    (tmp_path/'ledger.sqlite-wal').write_bytes(b'new transaction')
    assert c.run('fixed',fn,paths,103,accept)[1]['mode']=='FRESH_READ'
    asset.write_bytes(b'two')
    assert c.run('fixed',fn,paths,104,accept)[1]['mode']=='FRESH_READ'
    assert fn.call_count==3 and db.read_bytes()==b'original'


def test_cache_changed_during_read_or_refused_not_reused(tmp_path):
    from hybrid_engine.pipeline_orchestrator import QuantReportCache,QUANT_CACHE_TTL
    from unittest.mock import Mock
    p=tmp_path/'data.json';p.write_bytes(b'one');c=QuantReportCache()
    def changed():
        p.write_bytes(b'longer');return {'status':'OK'}
    assert c.run('a',changed,[p],100,lambda v:True)[1]['mode']=='FRESH_READ_NOT_CACHED'
    assert 'a' not in c.entries
    fn=Mock(return_value={'status':'FAILED'})
    c.run('a',fn,[p],101,lambda v:False);c.run('a',fn,[p],102,lambda v:False)
    assert fn.call_count==2 and 'a' not in c.entries
    fn=Mock(return_value={'status':'OK'})
    c.run('a',fn,[p],103,lambda v:True)
    c.run('a',fn,[p],103+QUANT_CACHE_TTL,lambda v:True)
    assert fn.call_count==2


def test_quant_signature_budget_disables_reuse_not_validation(tmp_path):
    from hybrid_engine.pipeline_orchestrator import QuantReportCache
    from unittest.mock import Mock
    p=tmp_path/'file.json';p.write_bytes(b'one')
    c=QuantReportCache();fn=Mock(return_value={'status':'OK'})
    with patch('hybrid_engine.pipeline_orchestrator.QUANT_SIGNATURE_MAX_ENTRIES',0):
        for now in (100,101):
            assert c.run('a',fn,[p],now,lambda v:True)[1]['mode']=='FRESH_READ_NOT_CACHED'
    assert fn.call_count==2


def test_compact_collector_and_roster_reasons_preserve_unknowns():
    from hybrid_engine.pipeline_orchestrator import RosterMinutesAuditorAgent
    now=int(time.time())
    nba=dict(status='COLLECTING_HISTORY',fixture=dict(tipoff_utc=now+7200,teams=['A','B']),
        review=None,candidate=None,market=None,failures=[])
    el=dict(status='UNVERIFIED',reason='AGENT_SOURCE_PIN_REFUSED',fixture=None,failures=[])
    with patch('hybrid_engine.pipeline_orchestrator.nba_cache',return_value=nba),patch('hybrid_engine.pipeline_orchestrator.euro_cache',return_value=el):
        c=CollectorGatekeeperAgent({}).collect(now)
    assert 'PDF_REVIEW_UNAVAILABLE' in c['data']['leagues']['NBA']['diagnostic']
    assert 'AGENT_SOURCE_PIN_REFUSED' in c['data']['leagues']['EUROLEAGUE']['diagnostic']
    r=RosterMinutesAuditorAgent().audit(c['data'],now)
    assert 'WINDOW_LOCKED · Açılış' in r['data']['leagues']['NBA']['diagnostic']
    assert 'AGENT_SOURCE_PIN_REFUSED' in r['data']['leagues']['EUROLEAGUE']['diagnostic']
    assert r['data']['leagues']['NBA']['S1'] is None


def test_duplicate_update_not_duplicate_manual_request(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.claim_delivery(123)
    assert not o.claim_delivery(123)
    assert o.claim_delivery(124)
    assert o.claim_delivery(None)


def test_presenter_collapses_missing_dataset_and_unseen_workers():
    from hybrid_engine.pipeline_orchestrator import TelegramPresenterAgent
    def seal(agent,data):return dict(sha256='a'*64,payload=dict(agent=agent,status='FALLBACK',records=0,
        completed_at_utc=1796300000,seconds=0.1,module='test',reason='MISSING',data=data))
    a=dict(leagues={'EUROLEAGUE':{'status':'NO_OBSERVED_TARGET','diagnostic':'NO_OBSERVED_TARGET'}},
        legacy=[dict(name='worker',execution='NOT_OBSERVED',last_at_utc=None,module='test',record_count=None)])
    b=dict(leagues={'EUROLEAGUE':dict(fixture=None,status='UNVERIFIED',diagnostic='UNVERIFIED · NO_OBSERVED_TARGET',conflicts=[])})
    r=TelegramPresenterAgent().present([seal('a',a),seal('b',b),seal('c',{})])
    assert r['data']['text'].count('NO_OBSERVED_TARGET')==1
    assert 'İşçiler henüz gözlenmedi: worker' in r['data']['text']


def test_paired_overflow_witness_reuse_and_invalidation(tmp_path):
    from hybrid_engine.pipeline_orchestrator import PairedBudgetWitness
    from hybrid_engine.paired_archive_audit import protocols,MAX_PROTOCOLS
    from unittest.mock import Mock
    root=tmp_path/'research-protocols'/'nba-v3'
    for i in range(MAX_PROTOCOLS+1):
        p=root/('protocol-'+str(i));p.mkdir(parents=True);(p/'plan.json').write_text('{}')
    witness=PairedBudgetWitness();discover=Mock(wraps=protocols)
    assert witness.count(tmp_path,discover,MAX_PROTOCOLS)==(MAX_PROTOCOLS+1,False)
    assert witness.count(tmp_path,discover,MAX_PROTOCOLS)==(MAX_PROTOCOLS+1,True)
    assert discover.call_count==1
    # Simulate a changed protocol inventory; no production archive is touched.
    (root/'protocol-0'/'plan.json').unlink()
    assert witness.count(tmp_path,discover,MAX_PROTOCOLS)==(MAX_PROTOCOLS,False)
    assert discover.call_count==2


def test_paired_overflow_continuation_stays_partial_until_all_protocols(tmp_path):
    from hybrid_engine.paired_archive_audit import MAX_PROTOCOLS
    from hybrid_engine.paired_archive_continuation import PAGE_SIZE
    root=tmp_path/'research-protocols'/'nba-v3'
    for i in range(MAX_PROTOCOLS+1):
        p=root/('protocol-'+str(i));p.mkdir(parents=True);(p/'plan.json').write_text('{}')
    before={p:p.read_bytes() for p in root.rglob('*.json')}
    now=int(time.time())
    agent=QuantCalibrationCriticAgent({'ledger_reports':object()},tmp_path)
    def report(family,folder,labels,cutoff):
        assert cutoff==now+900
        return dict(family=family,status='NO_MATCHED_PUBLICATIONS',groups=[]),{}
    with patch('socket.socket',side_effect=AssertionError('NETWORK')), patch(
        'hybrid_engine.paired_archive_continuation.lookup_labels',
        return_value=({},{})) as read, patch(
        'hybrid_engine.paired_archive_continuation.report_protocol',side_effect=report
    ) as audited:
        first=agent.audit(now)
        assert first['data']['errors']['paired_archive']=='PAIRED_AUDIT_PROTOCOL_SCAN_BUDGET'
        assert read.call_count==0
        for i in range(1,10):
            previous=audited.call_count
            result=agent.audit(now+900*i)
            data=result['data']
            coverage=data['reports']['paired_archive']['coverage']
            assert audited.call_count-previous<=PAGE_SIZE
            assert data['network_requests']==0 and not data['automatic_promotion']
            if i<9:
                assert coverage['state']=='PENDING'
                assert data['errors']['paired_archive']=='PAIRED_CONTINUATION_PENDING'
                assert result['status']=='FALLBACK'
                assert not data['reports']['paired_archive']['common_fixtures']
            else:
                assert coverage['state']=='COMPLETE'
                assert coverage['scanned']==MAX_PROTOCOLS+1
                assert 'paired_archive' not in data['errors']
                assert result['status']=='FALLBACK'  # zero verified sample size
        assert read.call_count==1
        assert audited.call_count==MAX_PROTOCOLS+1
    assert all(p.read_bytes()==raw for p,raw in before.items())
