"""Offline changed-scope tests: no live sources, no staging activation."""
import errno
import json
import os
import threading
import time
from pathlib import Path
from hybrid_engine import pipeline_orchestrator as p


def test_atomic_seal_readback_and_immutable_existing(tmp_path,monkeypatch):
    path=tmp_path/'verified_input_bundle.json'
    original=os.replace
    calls=[]
    def observe(src,dst):
        calls.append((Path(src),Path(dst)))
        return original(src,dst)
    monkeypatch.setattr(p.os,'replace',observe)
    p.publish_json(path,{'safe':True})
    assert json.loads(path.read_text())=={'safe':True}
    assert len(calls)==1 and calls[0][0].parent==calls[0][1].parent==tmp_path
    assert calls[0][0].name.startswith('.tmp.')
    assert not list(tmp_path.glob('.tmp.*'))
    try:p.publish_json(path,{'safe':False})
    except p.CentralIOError as exc:
        assert exc.errno==errno.EEXIST
    else:raise AssertionError('immutable overwrite allowed')
    assert json.loads(path.read_text())=={'safe':True}


def test_inaccessible_eperm_and_enoent_are_excluded(tmp_path,monkeypatch):
    root=tmp_path/'central-agents';root.mkdir(mode=0o700)
    bad=root/'cycle-1796294466971926737';bad.mkdir(mode=0o700)
    (bad/'verified_input_bundle.json').write_text('{}')
    original=Path.lstat
    for number in (errno.EPERM,errno.ENOENT):
        def deny(self,*args,**kwargs):
            if self.name=='verified_input_bundle.json':
                raise OSError(number,os.strerror(number),str(self))
            return original(self,*args,**kwargs)
        monkeypatch.setattr(Path,'lstat',deny)
        blocked=[]
        folders,used,ready,incomplete=p.archive_inventory(root,blocked=blocked)
        assert len(blocked)==1 and not ready
        assert blocked[0]['error'].errno==number
        assert used>=p.BLOCKED_CYCLE_RESERVE
        assert 'inaccessible_cycles=1' in p.blocked_report(blocked)
    monkeypatch.setattr(Path,'lstat',original)
    assert bad.exists()


def test_a3_budget_returns_fallback_without_overlapping_worker(tmp_path,monkeypatch):
    o=p.PipelineOrchestrator(tmp_path,{})
    gate=threading.Event()
    def blocked(now):
        gate.wait(1)
        return p.outcome('PASS',None,{},1)
    monkeypatch.setattr(o.quant,'audit',blocked)
    start=time.monotonic()
    first=o._bounded_quant(100,0.03)
    assert time.monotonic()-start<0.5
    assert first['status']=='FALLBACK'
    assert first['data']['time_budget_exceeded'] is True
    second=o._bounded_quant(100,0.03)
    assert second['reason']=='A3_PREVIOUS_DEADLINE_DRAIN'
    gate.set()
    o._quant_pool.shutdown(wait=True)
    o._roster_pool.shutdown(wait=True)
