import asyncio
from unittest.mock import patch
from types import SimpleNamespace
import pytest

from hybrid_engine.data import Abstain
from hybrid_engine.europe_calculation_diagnostics import (trace_attempt,enter,details,rejection,
    model_scope_details,probe,safe_code)
from hybrid_engine.europe_five_minute import analyze

def test_stage_receipt_survives_async_cancellation_and_hides_secrets():
    async def task():
        enter('INFERENCE')
        await asyncio.sleep(20)
    async def run():
        with trace_attempt() as trace:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(task(),timeout=.01)
            assert details(trace)['stage']=='INFERENCE'
            assert 'LOCK' in details(trace)['completed_stages']
    asyncio.run(run())
    assert safe_code('SECRET_UPPERCASE_TOKEN')=='DETAIL_NOT_ALLOWLISTED'
    assert rejection('INFERENCE',Abstain('RUNTIME_BUDGET_EXCEEDED'))['detail_code']=='RUNTIME_BUDGET_EXCEEDED'
    assert rejection('NATIVE_HISTORY',Abstain('INSUFFICIENT_PRE_CUTOFF_TEAM_HISTORY'))['detail_code']=='INSUFFICIENT_PRE_CUTOFF_TEAM_HISTORY'

def test_missing_prepared_models_are_diagnosed_without_writes(tmp_path):
    path=tmp_path/'missing'
    assert model_scope_details(path,'EUROLEAGUE',2026)['model_findings']==['MODEL_FILE_MISSING']
    assert not path.exists()

def test_unknown_transport_cannot_execute_probe():
    s=SimpleNamespace(league='EUROLEAGUE',fetcher=lambda *args:pytest.fail('unsafe call'))
    with pytest.raises(ValueError,match='NATIVE_SOURCE_ONLY'):asyncio.run(probe(s))

def test_inference_budget_is_not_reported_as_missing_history():
    from tests.test_europe_integration import Source
    from tests.test_europe_prematch import START
    from tests.test_season_archive_audit import NOW
    from hybrid_engine.europe_models import prepare,season_url
    from hybrid_engine.europe_prematch import AutomaticEuropeanService
    from hybrid_engine.models import HierarchicalStrength
    from datetime import datetime,timezone
    from tempfile import TemporaryDirectory
    from pathlib import Path
    async def run(root):
        now=[NOW]
        with patch('time.time',side_effect=lambda:now[0]):
            source=Source('EUROLEAGUE',lambda:now[0])
            for g in source.raw['data']:
                if not g['played']:g['utcDate']=datetime.fromtimestamp(START,timezone.utc).isoformat()
            prepare(root/'models','EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
            s=AutomaticEuropeanService('EUROLEAGUE',root/'games',root/'models',source)
            now[0]=START-3600
            with patch.object(HierarchicalStrength,'predict',side_effect=Abstain('RUNTIME_BUDGET_EXCEEDED')):
                r=await s.analyze('EUROLEAGUE','2026-11-11','Paris Basketball','Fenerbahce Beko')
            assert r['status']=='ABSTAIN' and r['stage']=='INFERENCE'
            assert r['reason']=='RUNTIME_BUDGET_EXCEEDED'
            assert not s.registry.records()
    with TemporaryDirectory() as d:asyncio.run(run(Path(d)))


def test_probe_runs_native_service_and_returns_actual_simulation_witness_on_synthetic_source(tmp_path):
    from datetime import datetime,timezone
    from tests.test_europe_integration import Source
    from tests.test_europe_prematch import START
    from tests.test_season_archive_audit import NOW
    from hybrid_engine.europe_models import prepare,season_url
    from hybrid_engine.europe_prematch import AutomaticEuropeanService
    from hybrid_engine.source_policy import ControlledTransport
    async def run():
        now=[NOW]
        with patch('time.time',side_effect=lambda:now[0]):
            source=Source('EUROLEAGUE',lambda:now[0])
            for g in source.raw['data']:
                if not g['played']:g['utcDate']=datetime.fromtimestamp(START,timezone.utc).isoformat()
            prepare(tmp_path/'models','EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
            now[0]=START-3600
            with patch('season_archive_collect.fetch_document',source):
                transport=ControlledTransport(source)
                service=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',transport)
                r=await probe(service)
            assert r['status']=='EUROPE_HYBRID_OK',r
            assert r['new_record'] and r['market_api_requests']==0
            assert r['components']['BAYES_QMC']['scenarios']==10000
            assert len(service.registry.records())==1
            assert r['trace']['stage']=='PUBLICATION'
    asyncio.run(run())


def test_probe_reserves_priority_before_scan_and_replays_inflight_commit(tmp_path):
    from datetime import datetime,timezone
    from tests.test_europe_integration import Source
    from tests.test_europe_prematch import START
    from tests.test_season_archive_audit import NOW
    from hybrid_engine.europe_models import prepare,season_url
    from hybrid_engine.europe_prematch import AutomaticEuropeanService,candidates,_AUTO_INFERENCE,five_minute_analyze
    from hybrid_engine.source_policy import ControlledTransport
    async def run():
        now=[NOW]
        with patch('time.time',side_effect=lambda:now[0]):
            source=Source('EUROLEAGUE',lambda:now[0])
            for g in source.raw['data']:
                if not g['played']:g['utcDate']=datetime.fromtimestamp(START,timezone.utc).isoformat()
            prepare(tmp_path/'models','EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
            now[0]=START-3600
            with patch('season_archive_collect.fetch_document',source):
                s=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',ControlledTransport(source))
                t=candidates(s,now[0])['selected'][0]
                entered=asyncio.Event();release=asyncio.Event()
                async def delayed(*args):
                    entered.set();await release.wait()
                    return await five_minute_analyze(*args)
                async def automatic():
                    token=_AUTO_INFERENCE.set(True)
                    try:return await s.analyze('EUROLEAGUE',t['day'],t['home'],t['away'])
                    finally:_AUTO_INFERENCE.reset(token)
                with patch('hybrid_engine.europe_prematch.five_minute_analyze',side_effect=delayed) as called:
                    active=asyncio.create_task(automatic());await entered.wait()
                    diagnostic=asyncio.create_task(probe(s,t['provider_fixture_ids'][0]))
                    await asyncio.sleep(0)
                    assert s.manual_waiters==1 and not diagnostic.done()
                    blocked=await automatic()
                    assert blocked['reason']=='EUROPE_MANUAL_PRIORITY'
                    release.set()
                    first=await active;out=await diagnostic
                    assert first['new_record'] and not out['new_record']
                    assert out['reason']=='EXACT_ARCHIVE_REPLAY'
                    assert out['forecast_sha256']==first['forecast_sha256']
                    assert out['prior_local_owner']['lane']=='AUTOMATIC'
                    assert out['market_api_requests']==0 and called.call_count==1
                assert s.manual_waiters==0 and s.inference_idle.is_set()
                assert len(s.registry.records())==1
    asyncio.run(run())


def test_probe_owner_timeout_and_cancellation_release_reservation(tmp_path):
    from hybrid_engine.europe_prematch import AutomaticEuropeanService
    from hybrid_engine.source_policy import ControlledTransport
    from season_archive_collect import fetch_document
    async def run():
        s=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',ControlledTransport(fetch_document))
        s.inference_idle.clear();s.inference_owner=dict(lane='AUTOMATIC',day='2026-12-03',home='A',away='B',acquired_monotonic=0.)
        with patch('hybrid_engine.europe_calculation_diagnostics.OWNER_DRAIN_SECONDS',.01):
            out=await probe(s)
        assert out['reason']=='EUROPE_AUDIT_ACTIVE_OWNER_DEADLINE' and s.manual_waiters==0
        assert not s.inference_idle.is_set()
        task=asyncio.create_task(probe(s));await asyncio.sleep(0)
        assert s.manual_waiters==1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
        assert s.manual_waiters==0 and not s.inference_idle.is_set()
    asyncio.run(run())
