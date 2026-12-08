import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest

from hybrid_engine import runtime_v3_normal_acceptance as n
from hybrid_engine.runtime_v3_private_entry import GATES
from hybrid_engine.research_diagnostics import ResearchCycle
from scripts.v3_private_staging_cutover import normal_candidate_env

def worker():
    return dict(status="CURRENT_STAGING_V3_CANARY_PASS",release_sha=n.WORKER_SHA,
        historical_replay=False,current_staging_worker_integration_verified=True,
        production_changed=False,provider_queries=0,polling_started=False,
        gates={k:True for k in GATES},calls={"audit":1,"fit":1},
        audit=dict(status="LIVE_AUDIT_COMPLETE",total_native_rows=155,completed_native_rows=155),
        cohort=dict(reference_parity=True,generation_sha256="a"*64),
        current_clock_utc=int(time.time()),seconds=31.363)

def acceptance(tmp_path,runner):
    return n.NormalV3Acceptance(host_sha="b"*40,worker_repo=tmp_path,
        workspace=tmp_path,session=tmp_path,prior_pin="c"*64,
        polling_at=int(time.time())-1,runner=runner)

def test_scheduler_auto_dispatch_once(tmp_path):
    async def scenario():
        app=SimpleNamespace(bot_data={})
        runner=Mock(side_effect=lambda *a:(0,worker()))
        stage=acceptance(tmp_path,runner)
        cycle=ResearchCycle(None,None)
        cycle.normal_v3_acceptance=stage
        async def once(app):
            if stage.done:raise asyncio.CancelledError
            cycle.publication_requested.set()
        cycle.once=once
        with pytest.raises(asyncio.CancelledError):
            await cycle.run(app)
        await stage.tick(app)
        assert runner.call_count==1
        assert runner.call_args.args[1]==n.WORKER_SHA
        r=json.loads((tmp_path/"scheduler-receipt.json").read_text())
        assert r["normal_staging_scheduler_integration_verified"] is True
        assert r["production_live_v3_worker_integration_verified"] is False
        assert r["publication_enabled"] is False
        assert r["manual_command"] is False
    asyncio.run(scenario())

def test_pending_fixture_has_priority():
    async def scenario():
        cycle=ResearchCycle(None,None)
        cycle.normal_v3_acceptance=SimpleNamespace(tick=AsyncMock())
        cycle.requested_fixtures=["fixture"]
        async def once(app):
            if cycle.publication_requested.is_set():raise AssertionError
            cycle.publication_requested.set()
            if getattr(cycle,"seen",False):raise asyncio.CancelledError
            cycle.seen=True
        cycle.once=once
        with pytest.raises(asyncio.CancelledError):await cycle.run(SimpleNamespace(bot_data={}))
        cycle.normal_v3_acceptance.tick.assert_not_awaited()
    asyncio.run(scenario())

@pytest.mark.parametrize("code,changed",[(2,{}),(0,{"provider_queries":1}),(0,{"publication_enabled":True}),(0,{"release_sha":"d"*40})])
def test_worker_failure_or_bad_pin(tmp_path,code,changed):
    def runner(*a):
        r=worker()
        r.update(changed)
        if "publication_enabled" in changed:r["gates"]["publication_disabled"]=False
        return code,r
    stage=acceptance(tmp_path,runner)
    r=stage.execute(int(time.time()))
    assert r["normal_staging_scheduler_integration_verified"] is False
    assert r["publication_enabled"] is False

def test_normal_env_preserves_isolated_config_and_holds_quota(tmp_path):
    old={"env":{"ZEYNAL_TEST_BOT_TOKEN":"synthetic","ZEYNAL_NBA_P0_ARCHIVE_ROOT":"/example/p0",
                "ODDS_API_KEY":"synthetic","ZEYNAL_V3_PRIVATE_CUTOVER":"1"}}
    e=normal_candidate_env(old,tmp_path,"a"*40,tmp_path,tmp_path,tmp_path)
    assert e["ZEYNAL_NBA_P0_ARCHIVE_ROOT"]=="/example/p0"
    assert e["ZEYNAL_V3_NORMAL_ACCEPTANCE"]=="1"
    assert e["ZEYNAL_TEST_PROVIDER_QUOTA_HOLD"]=="1"
    assert e["ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS"]=="1"
    assert e["ODDS_API_KEY"]==""
    assert "ZEYNAL_V3_PRIVATE_CUTOVER" not in e
    assert old["env"]["ODDS_API_KEY"]=="synthetic"

def test_prior_worker_hash_mismatch(tmp_path):
    import hashlib
    w=worker()
    raw=json.dumps(w).encode()
    (tmp_path/"worker.json").write_bytes(raw)
    a=dict(release_sha=n.WORKER_SHA,at_utc=w["current_clock_utc"],update_id=7)
    (tmp_path/"attempt.json").write_text(json.dumps(a))
    r=dict(status="CONTROLLED_LIVE_STAGING_PRIVATE_E2E_PASS",release_sha=n.WORKER_SHA,
           live_v3_worker_integration_verified=True,actual_telegram_delivery_verified=True,
           production_changed=False,provider_queries=0,publication_enabled=False,
           worker_receipt_sha256=hashlib.sha256(raw).hexdigest(),command_update_id=7,
           generation_sha256=w["cohort"]["generation_sha256"],audit=w["audit"])
    (tmp_path/"receipt.json").write_text(json.dumps(r))
    assert n.verify_prior(tmp_path)==hashlib.sha256((tmp_path/"receipt.json").read_bytes()).hexdigest()
    (tmp_path/"worker.json").write_bytes(raw+b" ")
    with pytest.raises(ValueError,match="NORMAL_PRIOR_PRIVATE_E2E_REFUSED"):
        n.verify_prior(tmp_path)
