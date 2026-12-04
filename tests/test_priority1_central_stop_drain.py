"""Changed-scope tests for central cancellation; no live source or archive."""
import asyncio
import threading

import pytest

from hybrid_engine import pipeline_orchestrator as mod


def test_cancel_during_collector_retains_uncommitted_generation(tmp_path,monkeypatch):
    o=mod.PipelineOrchestrator(tmp_path,{})
    entered=threading.Event()
    release=threading.Event()
    def collector(now):
        entered.set()
        assert release.wait(5)
        return mod.outcome("FALLBACK","SYNTHETIC",{},0)
    monkeypatch.setattr(o.collector,"collect",collector)
    monkeypatch.setattr(o.roster,"audit",lambda *a:pytest.fail("new roster job after stop"))
    async def run():
        task=asyncio.create_task(o.run())
        try:
            assert await asyncio.to_thread(entered.wait,5)
            task.cancel()
            for _ in range(100):
                if o._stop_requested.is_set():break
                await asyncio.sleep(.01)
            assert o._stop_requested.is_set() and not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task,5)
        assert not o.running
        assert o.last_status=="STOP_REQUESTED_UNCOMMITTED"
        folders=list(o.root.glob("generation-*"))
        assert len(folders)==1
        assert (folders[0]/mod.FILES[0]).is_file()
        assert not (folders[0]/mod.FILES[1]).exists()
        assert not (folders[0]/mod.COMMIT_FILE).exists()
        assert o.tick()=="STOP_REQUESTED_UNCOMMITTED"
        assert list(o.root.glob("generation-*"))==folders
    asyncio.run(run())


def test_cancel_during_sleep_waits_for_late_roster_reader(tmp_path,monkeypatch):
    o=mod.PipelineOrchestrator(tmp_path,{},limits=(35,.05,90,5))
    entered=threading.Event()
    release=threading.Event()
    def roster(*args):
        entered.set()
        assert release.wait(5)
        return mod.outcome("FALLBACK","SYNTHETIC",{},0)
    monkeypatch.setattr(o.roster,"audit",roster)
    async def run():
        task=asyncio.create_task(o.run())
        try:
            assert await asyncio.to_thread(entered.wait,5)
            for _ in range(300):
                if o.last_status=="COMPLETE" and not o.running:break
                await asyncio.sleep(.01)
            assert o.last_status=="COMPLETE" and not o.running
            folder=next(o.root.glob("generation-*"))
            before={p.name:p.read_bytes() for p in folder.iterdir()}
            assert mod.COMMIT_FILE in before
            task.cancel()
            for _ in range(100):
                if o._stop_requested.is_set():break
                await asyncio.sleep(.01)
            assert o._stop_requested.is_set() and not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task,5)
        assert o._roster_future.done()
        assert before=={p.name:p.read_bytes() for p in folder.iterdir()}
    asyncio.run(run())
