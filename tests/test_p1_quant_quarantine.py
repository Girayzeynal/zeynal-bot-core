"""Regression: central quarantine never erases accessible A3 evidence."""
import errno
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hybrid_engine.pipeline_orchestrator import (
    BLOCKED_CYCLE_RESERVE, CentralIOError, FILES, PipelineOrchestrator,
    outcome, read_generation,
)


def report(scan, state, scanned, records, status, reason):
    paired = dict(
        coverage=dict(state=state, scanned=scanned, total=len(scan.members),
                      cutoff_utc=scan.cutoff, inventory_sha256=scan.membership_sha256,
                      labels_sha256=scan.labels_sha256),
        archives={code:dict(status="READ",eligible_fixtures=n)
                  for code,n in (("NBA",138),("EUROLEAGUE",31),("EUROCUP",13))},
        common_fixtures=[] if state=="PENDING" else ["verified_fixture"],
        incremental_index=dict(hits=48),
        rolling_window=dict(matched_unique_fixtures=100),
    )
    return outcome(status,reason,dict(reports=dict(paired_archive=paired),
                   errors={"paired_archive":"PAIRED_CONTINUATION_PENDING"} if state=="PENDING" else {},
                   network_requests=0,automatic_promotion=False,read_only=True,
                   calibration_status="NOT_CALIBRATED"),records)


@pytest.mark.parametrize("errnum",[errno.EPERM,errno.EACCES])
def test_quarantine_preserves_two_committed_a3_slices_and_cursor(tmp_path,errnum):
    o=PipelineOrchestrator(tmp_path,{})
    old=o.root/"cycle-1796294466971926737"
    old.mkdir(mode=0o700)
    child=old/FILES[0]
    child.write_bytes(b"preserved inaccessible evidence")
    raw=child.read_bytes()
    mode=child.stat().st_mode
    original=Path.lstat
    def denied(path,*a,**kw):
        if path==child:
            raise PermissionError(errnum,"denied",str(path))
        return original(path,*a,**kw)
    scan=SimpleNamespace(members=tuple(range(72)),cutoff=1796412226,
                         membership_sha256="a"*64,labels_sha256="b"*64,window_only=False)
    pending=report(scan,"PENDING",48,31,"FALLBACK","ARCHIVE_PARTIAL_OR_UNAVAILABLE")
    complete=report(scan,"COMPLETE",72,182,"PASS",None)
    o.quant.paired_continuation=scan
    try:
        with patch.object(Path,"lstat",denied), \
             patch("socket.socket",side_effect=AssertionError("NETWORK")), \
             patch.object(o.collector,"collect",return_value=outcome("FALLBACK","NO_INPUT",{},0)), \
             patch.object(o.roster,"audit",return_value=outcome("FALLBACK","NO_INPUT",{},0)), \
             patch.object(o.quant,"audit",side_effect=[pending,complete]) as audit:
            for index,expected in enumerate((pending,complete)):
                assert o.tick()=="COMPLETE",o.last_failure
                folder=sorted(o.root.glob("generation-*"))[-1]
                _,seals=read_generation(folder)
                assert len(seals)==4
                a3=seals[2]["payload"]
                for key in ("status","reason","records"):
                    assert a3[key]==expected[key]
                data=a3["data"]
                assert all(data[k]==v for k,v in expected["data"].items())
                assert "central_archive_quarantine" not in expected["data"]
                quarantine=data["central_archive_quarantine"]
                assert quarantine["blocked_cycles"]==[old.name]
                assert quarantine["reserved_bytes"]>=BLOCKED_CYCLE_RESERVE
                assert quarantine["state"]=="INACCESSIBLE_PRESERVED_EXCLUDED"
                assert not quarantine["overall_archive_complete"]
                assert not quarantine["physical_repair_performed"]
                assert data["inaccessible_cycles"]==1
                text=o.render_safe()
                assert "AGENT_ARCHIVE_ACCESS_PARTIAL" in text
                assert ("48/72" if index==0 else "72/72") in text
                assert ("Kalan protokol: 24" if index==0 else "Kalan protokol: 0") in text
                assert "EUROCUP · READ · uygun maç: 13" in text
                if index==0:
                    assert o.quant.paired_continuation is scan
                else:
                    assert o.quant.paired_continuation is None
            assert audit.call_count==2
        assert child.read_bytes()==raw and child.stat().st_mode==mode
    finally:
        o._quant_pool.shutdown(wait=True)
        o._roster_pool.shutdown(wait=True)


def test_no_quarantine_does_not_change_result(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    result=outcome("FALLBACK","NO_FINALS",{"reports":{}},0)
    try:
        with patch.object(o.quant,"audit",return_value=result):
            assert o._bounded_quant(1796412226,10) is result
    finally:
        o._quant_pool.shutdown(wait=True)
        o._roster_pool.shutdown(wait=True)


def test_deadline_and_previous_worker_drain_remain_fail_closed(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    folder=o.root/"cycle-1796294466971926737"
    o.blocked_cycles=[dict(folder=folder,charged_bytes=BLOCKED_CYCLE_RESERVE,
        error=CentralIOError("ENTRY_LSTAT",folder,PermissionError(errno.EPERM,"denied")))]
    try:
        with patch.object(o.quant,"audit",side_effect=AssertionError("MUST_NOT_RUN")):
            exhausted=o._bounded_quant(1796412226,0)
            assert exhausted["reason"]=="A3_TIME_BUDGET_EXCEEDED"
            o._quant_future=Future()
            draining=o._bounded_quant(1796412226,1)
            assert draining["reason"]=="A3_PREVIOUS_DEADLINE_DRAIN"
            for result in (exhausted,draining):
                assert result["status"]=="FALLBACK" and result["records"]==0
                assert result["data"]["time_budget_exceeded"] is True
                assert result["data"]["inaccessible_cycles"]==1
                assert result["data"]["central_archive_quarantine"]["state"]=="INACCESSIBLE_PRESERVED_EXCLUDED"
                assert "reports" not in result["data"]
    finally:
        o._quant_pool.shutdown(wait=True)
        o._roster_pool.shutdown(wait=True)


@pytest.mark.parametrize("state,reason",[
    ("PENDING","PAIRED_CONTINUATION_PENDING"),
    ("PARTIAL","PARTIAL_ARCHIVE_READ"),
    ("NEEDS_SLICE","A3_TIME_BUDGET"),
])
def test_nonterminal_coverage_and_diagnostics_survive_quarantine(tmp_path,state,reason):
    """Transport contract for nonterminal coverage; not new production states."""
    from copy import deepcopy
    o=PipelineOrchestrator(tmp_path,{})
    folder=o.root/"cycle-1796294466971926737"
    o.blocked_cycles=[dict(folder=folder,charged_bytes=BLOCKED_CYCLE_RESERVE,
        error=CentralIOError("ENTRY_LSTAT",folder,PermissionError(errno.EPERM,"denied")))]
    scan=SimpleNamespace(members=tuple(range(72)),cutoff=1796412226,
                         membership_sha256="a"*64,labels_sha256="b"*64,window_only=False)
    o.quant.paired_continuation=scan
    expected=report(scan,state,48,31,"FALLBACK",reason)
    paired=expected["data"]["reports"]["paired_archive"]
    paired["common_fixtures"]=[]
    paired["coverage"]["page_scanned"]=4
    paired["detail_density"]={"pending_protocols":2,"checkpoints":48}
    expected["data"]["errors"]={"paired_archive":reason}
    expected["data"]["limit_reasons"]=[reason]
    snapshot=deepcopy(expected)
    try:
        with patch("socket.socket",side_effect=AssertionError("NETWORK")), \
             patch.object(o.quant,"audit",return_value=expected):
            actual=o._bounded_quant(1796412226,10)
        assert expected==snapshot
        assert actual["status"]=="FALLBACK"
        assert actual["reason"]==reason
        assert actual["records"]==31
        assert all(actual["data"][key]==value for key,value in snapshot["data"].items())
        assert actual["data"]["central_archive_quarantine"]["overall_archive_complete"] is False
        o.quant.acknowledge_committed(actual)
        assert o.quant.paired_continuation is scan
        from hybrid_engine.pipeline_orchestrator import TelegramPresenterAgent
        payloads=[{"payload":dict(agent=name,status="FALLBACK",records=0,seconds=1,
                   completed_at_utc=1796412226,module="test",reason=None,data={}),"sha256":"c"*64}
                  for name in ("Collector","Roster","Quant")]
        payloads[2]["payload"].update(actual)
        text=TelegramPresenterAgent().present(payloads)["data"]["text"]
        assert "48/72 protokol · "+state in text
        assert "Kalan protokol: 24" in text
        assert "AGENT_ARCHIVE_ACCESS_PARTIAL" in text
        assert reason in text
    finally:
        o._quant_pool.shutdown(wait=True)
        o._roster_pool.shutdown(wait=True)
