"""Changed-scope league timeout regression; no real sources or model inference."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hybrid_engine import europe_prematch as mod


@pytest.mark.parametrize("timeout_type", [TimeoutError, asyncio.TimeoutError])
def test_league_preflight_timeout_is_isolated_and_retries_after_300(tmp_path, monkeypatch, timeout_type):
    now=[1796280000]
    el=SimpleNamespace(analyze=AsyncMock(side_effect=AssertionError("blocked league must not infer")))
    ec=SimpleNamespace(analyze=AsyncMock(return_value={"status":"EUROPE_HYBRID_OK","new_record":False}))
    calls=[]
    def scan(service,clock):
        calls.append((service,clock))
        if service is el:
            raise timeout_type("synthetic timeout")
        return dict(selected=[dict(fixture_id="synthetic",fixture_start_utc=clock+3600,
                         day="2026-12-03",home="Home",away="Away")],skipped={},
                    source_sha256="a"*64,next_scan_utc=clock+1800)
    monkeypatch.setattr(mod,"candidates",scan)
    scheduler=mod.EuropeanPrematchScheduler({"EUROLEAGUE":el,"EUROCUP":ec},tmp_path,
                                             clock=lambda:now[0])
    published=[]
    monkeypatch.setattr(scheduler,"publish",published.append)
    async def run():
        report=await scheduler.tick()
        assert report["status"]=="PARTIAL_ABSTAIN"
        assert report["leagues"]["EUROLEAGUE"]==dict(
            status="ABSTAIN",reason="OFFICIAL_FIXTURE_MODEL_OR_ARCHIVE_UNAVAILABLE")
        assert report["leagues"]["EUROCUP"]["results"][0]["new_record"] is False
        assert scheduler.next_scan["EUROLEAGUE"]==now[0]+300
        assert not scheduler.running
        el.analyze.assert_not_awaited()
        ec.analyze.assert_awaited_once()
        assert published==[report]
        now[0]+=299
        await scheduler.tick()
        assert len(calls)==2
        now[0]+=1
        await scheduler.tick()
        assert len(calls)==3 and calls[-1][0] is el
        el.analyze.assert_not_awaited()
        assert not list(tmp_path.iterdir())
    asyncio.run(run())


def test_preflight_cancellation_is_not_timeout_or_retry(tmp_path,monkeypatch):
    service=SimpleNamespace(analyze=AsyncMock())
    scheduler=mod.EuropeanPrematchScheduler({"EUROLEAGUE":service},tmp_path,clock=lambda:1796280000)
    def cancelled(*args):
        raise asyncio.CancelledError
    monkeypatch.setattr(mod,"candidates",cancelled)
    async def run():
        with pytest.raises(asyncio.CancelledError):
            await scheduler.tick()
        assert not scheduler.running and not scheduler.next_scan
        service.analyze.assert_not_awaited()
        assert not list(tmp_path.iterdir())
    asyncio.run(run())
