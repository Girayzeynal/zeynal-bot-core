"""Changed-scope A3 deadline/continuation regression; synthetic evidence only."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

from hybrid_engine import paired_archive_continuation as paired
from hybrid_engine import pipeline_orchestrator as pipeline


def test_protocol_boundary_preserves_cursor_and_defers_comparison(tmp_path,monkeypatch):
    folders=[]
    for i in range(2):
        folder=tmp_path/str(i);folder.mkdir();(folder/"plan.json").write_text("{}")
        folders.append(("nba-v3",folder))
    before={p:p.read_bytes() for p in tmp_path.rglob("*.json")}
    monkeypatch.setattr(paired,"protocols",lambda root:iter(folders))
    monkeypatch.setattr(paired,"lookup_labels",lambda reader:({},{}))
    elapsed=[0];seen=[]
    def report(family,folder,labels,cutoff):
        seen.append(folder);elapsed[0]+=6
        return dict(family=family,status="READ"),{}
    monkeypatch.setattr(paired,"report_protocol",report)
    compare=Mock(return_value=[{"synthetic":True}])
    monkeypatch.setattr(paired,"common_fixture_comparisons",compare)
    monkeypatch.setattr(paired.time,"monotonic",lambda:elapsed[0])
    scan=paired.PairedArchiveContinuation(tmp_path,object(),100)
    result=scan.advance(100,deadline=5)
    assert result["coverage"]["state"]=="PENDING"
    assert result["coverage"]["scanned"]==result["coverage"]["page_scanned"]==1
    assert result["protocols"]==result["common_fixtures"]==[]
    result=scan.advance(101,deadline=10)
    assert result["coverage"]["state"]=="PENDING"
    assert result["coverage"]["scanned"]==2
    assert result["coverage"]["page_scanned"]==1
    assert result["protocols"]==result["common_fixtures"]==[]
    compare.assert_not_called()
    result=scan.advance(102,deadline=20)
    assert result["coverage"]["state"]=="COMPLETE"
    assert result["coverage"]["page_scanned"]==0
    assert result["coverage"]["cutoff_utc"]==100
    assert result["common_fixtures"]==[{"synthetic":True}]
    assert seen==[f for _,f in folders]
    compare.assert_called_once()
    assert before=={p:p.read_bytes() for p in tmp_path.rglob("*.json")}


def test_a3_does_not_admit_next_job_after_deadline(tmp_path,monkeypatch):
    worker=SimpleNamespace(ledger=SimpleNamespace(path=tmp_path/"db.sqlite"))
    europe=SimpleNamespace(service=SimpleNamespace(registry=SimpleNamespace(root=tmp_path)),
                           records=tmp_path,assets=tmp_path)
    agent=pipeline.QuantCalibrationCriticAgent(dict(nba_p0_background=worker,euroleague_forward_players=europe),tmp_path)
    elapsed=[0];seen=[]
    def run(name,fn,paths,now,accepted):
        seen.append(name);elapsed[0]=6
        return dict(status="VERIFIED_LIVE_REPORT",unique_fixtures=1),dict(mode="FRESH",seconds=6)
    monkeypatch.setattr(agent.cache,"run",run)
    monkeypatch.setattr(pipeline.time,"monotonic",lambda:elapsed[0])
    agent.deadline=5
    result=agent.audit(100)
    assert seen==["nba_original"]
    assert result["status"]=="FALLBACK"
    assert result["data"]["errors"]["euroleague"]=="A3_JOB_DEFERRED_DEADLINE"
    assert result["data"]["performance"]["euroleague"]["mode"]=="DEFERRED_DEADLINE"
    assert "euroleague" not in result["data"]["reports"]
    assert agent.active_job is None


def test_late_a3_keeps_only_timing_and_retires_cursor_after_commit(tmp_path,monkeypatch):
    o=pipeline.PipelineOrchestrator(tmp_path,{},limits=(35,15,-1,5))
    scan=SimpleNamespace(members=("one",),cutoff=100,membership_sha256="a"*64,labels_sha256="b"*64)
    o.quant.paired_continuation=scan
    coverage=dict(state="COMPLETE",scanned=1,total=1,cutoff_utc=100,
                  inventory_sha256=scan.membership_sha256,labels_sha256=scan.labels_sha256)
    result=pipeline.outcome("FALLBACK","NO_FINALS",dict(
        reports=dict(paired_archive=dict(coverage=coverage,common_fixtures=[{"secret_metric":999}])),
        performance=dict(paired_archive=dict(mode="FRESH",seconds=134.05))),0)
    monkeypatch.setattr(o.quant,"audit",lambda now:result)
    assert o.tick()=="COMPLETE"
    first=next(o.root.glob("generation-*"))
    a3=json.loads((first/pipeline.FILES[2]).read_text())["payload"]
    assert a3["reason"]=="STAGE_DEADLINE_EXCEEDED" and a3["records"]==0
    assert a3["data"]=={"performance":{"paired_archive":{"mode":"DISCARDED_DEADLINE","seconds":134.05}}}
    assert "secret_metric" not in (first/pipeline.FILES[2]).read_text()
    assert o.quant.paired_continuation is scan
    assert o.quant.deadline is None
    before={p:p.read_bytes() for p in first.iterdir()}
    o.limits=(35,15,90,5)
    assert o.tick()=="COMPLETE"
    assert o.quant.paired_continuation is None
    assert all(p.read_bytes()==v for p,v in before.items())
    o._roster_pool.shutdown(wait=True)
