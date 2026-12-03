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
