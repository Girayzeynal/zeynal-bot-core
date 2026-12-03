"""One-pass regressions for the staging architecture package.
All sources and SQLite archives in this module are synthetic.
"""
import errno
import threading
import time
from pathlib import Path
from unittest.mock import patch

from hybrid_engine.pipeline_orchestrator import (
    CentralIOError,PipelineOrchestrator,QuantReportCache,TelegramPresenterAgent,outcome)


def test_a2_deadline_does_not_wait_or_queue_second_worker(tmp_path):
    owner=PipelineOrchestrator(tmp_path,{})
    entered=threading.Event();release=threading.Event()
    def blocked(bundle,now):
        entered.set()
        release.wait(3)
        return outcome('PASS',None,{'late':True},1)
    try:
        with patch.object(owner.roster,'audit',side_effect=blocked) as audit:
            start=time.monotonic()
            refused=owner._bounded_roster({},int(time.time()),.1)
            assert time.monotonic()-start<1
            assert entered.is_set() and refused['reason']=='STAGE_DEADLINE_EXCEEDED'
            assert refused['data']=={}
            assert owner._bounded_roster({},int(time.time()),.1)['reason']=='ROSTER_PREVIOUS_DEADLINE_DRAIN'
            assert audit.call_count==1
            release.set()
            owner._roster_future.result(timeout=2)
    finally:
        release.set()
        owner._roster_pool.shutdown(wait=True,cancel_futures=True)


def test_a2_timeout_does_not_hide_a1_eurocup_archive():
    def seal(data,reason=None):
        return dict(sha256='a'*64,payload=dict(agent='agent',status='FALLBACK',
            records=0,completed_at_utc=1796300000,seconds=.1,module='test',reason=reason,data=data))
    a=dict(leagues={'EUROCUP':dict(status='ARCHIVED_ORIGINAL_ONLY',archive_only=True,
        fixture=dict(teams=['A','B']),original_score=dict(home=81.,away=82.,total=163.))})
    text=TelegramPresenterAgent().present([seal(a),seal({},'STAGE_DEADLINE_EXCEEDED'),seal({})])['data']['text']
    assert 'EUROCUP' in text and 'A2_RESULT_UNAVAILABLE' in text
    assert '163.00 · ARŞİV' in text and 'S1, S2 · SAYISAL ADAY YOK' in text


def test_cache_refusal_explains_budget_without_admitting_stale_report(tmp_path):
    data=tmp_path/'file';data.write_bytes(b'unchanged')
    cache=QuantReportCache()
    with patch('hybrid_engine.pipeline_orchestrator.QUANT_SIGNATURE_MAX_ENTRIES',0):
        _,meta=cache.run('v3',lambda:dict(status='OK'),[data],100,lambda r:True)
    assert meta['mode']=='FRESH_READ_NOT_CACHED'
    assert meta['cache_refusal_reason']=='QUANT_SIGNATURE_BUDGET'
    assert 'v3' not in cache.entries


def test_relative_metadata_probe_does_not_admit_or_modify_denied_entry(tmp_path):
    path=tmp_path/'verified_input_bundle.json';path.write_bytes(b'immutable')
    before=path.read_bytes();mode=path.stat().st_mode
    error=CentralIOError('ENTRY_LSTAT',path,PermissionError(errno.EPERM,'Operation not permitted'))
    report=error.report()
    assert 'errno=1' in report and 'DIRFD_METADATA_' in report
    assert path.read_bytes()==before and path.stat().st_mode==mode


def test_operational_sqlite_reader_matches_existing_originals_without_writes(tmp_path):
    from tests.test_phase91 import ten_game_ledger
    from hybrid_engine.forward_nba_results import read_confirmed
    from hybrid_engine.runtime_confirmed_nba import read_confirmed_runtime
    ledger,_=ten_game_ledger(tmp_path/'nba.sqlite',2)
    before=ledger.path.read_bytes()
    expected={r['snapshot_sha256']:r for r in read_confirmed(ledger.path)}
    actual={r['snapshot_sha256']:r for r in read_confirmed_runtime(ledger.path)}
    assert len(actual)==2 and actual==expected
    assert ledger.path.read_bytes()==before
