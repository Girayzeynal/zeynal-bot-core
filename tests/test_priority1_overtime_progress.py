"""Changed-scope overtime telemetry regression, no sources or real archive."""
import asyncio
from types import SimpleNamespace

import pytest

from hybrid_engine import overtime_warmup as mod


def test_pending_progress_then_ready_uses_same_frozen_scan(monkeypatch):
    now=1796039900
    state=SimpleNamespace(worker=SimpleNamespace(store=object()),overtime_fits={})
    calls=[]
    class Scan:
        def __init__(self,store,league,year,cutoff):
            self.cutoff=cutoff
            self.refs=tuple(range(9))
            self.position=0
            calls.append("scan")
        def advance(self):
            self.position=min(self.position+8,len(self.refs))
            return None if self.position<len(self.refs) else [["rows"]]
    monkeypatch.setattr(mod,"OvertimeArchiveContinuation",Scan)
    def fit(rows,*,cutoff_utc):
        calls.append(("fit",cutoff_utc))
        return {"model":"synthetic"}
    monkeypatch.setattr(mod,"fit",fit)
    warm=mod.NBAOvertimeWarmup(state,clock=lambda:now)
    async def run():
        await warm.tick()
        assert warm.status=="ARCHIVE_CONTINUATION_PENDING"
        assert "8/9 referans" in warm.render()
        assert warm.last_slice["cutoff"]==now
        assert not state.overtime_fits and calls==["scan"]
        await warm.tick()
        assert warm.status=="READY"
        assert "9/9 referans" in warm.render()
        assert calls==["scan",("fit",now)]
        assert state.overtime_fits["NBA"][-1]=={"model":"synthetic"}
    asyncio.run(run())


@pytest.mark.parametrize("message,expected", [
    ("OVERTIME_ARCHIVE_INVENTORY_CHANGED","OVERTIME_ARCHIVE_INVENTORY_CHANGED"),
    ("private/path/should-not-leak","ValueError"),
])
def test_failed_slice_reports_safe_reason_without_partial_fit(monkeypatch,message,expected):
    now=1796039900
    state=SimpleNamespace(worker=SimpleNamespace(store=object()),overtime_fits={})
    class Scan:
        def __init__(self,store,league,year,cutoff):
            self.cutoff=cutoff
            self.refs=(1,2)
            self.position=1
        def advance(self):
            raise ValueError(message)
    monkeypatch.setattr(mod,"OvertimeArchiveContinuation",Scan)
    monkeypatch.setattr(mod,"fit",lambda *a,**k:pytest.fail("partial fit"))
    warm=mod.NBAOvertimeWarmup(state,clock=lambda:now)
    asyncio.run(warm.tick())
    assert warm.status=="ARCHIVE_UNAVAILABLE"
    assert warm.scan is None and not state.overtime_fits
    assert "1/2 referans" in warm.render()
    assert "Tanı: "+expected in warm.render()
    assert "private/path" not in warm.render()
