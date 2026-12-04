"""Changed-scope central archive refusal diagnostics; synthetic files only."""
import errno
import os
from pathlib import Path

import pytest

from hybrid_engine.pipeline_orchestrator import (
    PipelineOrchestrator, FILES, archive_inventory, blocked_report,
    BLOCKED_CYCLE_RESERVE,
)


@pytest.mark.parametrize("stage,number", [
    ("DIRFD_ENTRY_STAT", errno.EPERM),
    ("DIRFD_ENTRY_OPEN", errno.ELOOP),
])
def test_relative_refusal_is_visible_and_never_admitted(tmp_path,monkeypatch,stage,number):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=="COMPLETE"
    folder=next(o.root.glob("generation-*"))
    child=folder/FILES[0]
    before={p.name:p.read_bytes() for p in folder.iterdir()}
    original_lstat=Path.lstat
    original_stat=os.stat
    original_open=os.open
    def denied_lstat(path,*args,**kwargs):
        if path==child:
            raise PermissionError(errno.EPERM,"Operation not permitted")
        return original_lstat(path,*args,**kwargs)
    def stat_probe(path,*args,**kwargs):
        if stage=="DIRFD_ENTRY_STAT" and path==child.name and kwargs.get("dir_fd") is not None:
            raise PermissionError(number,"private metadata diagnostic")
        return original_stat(path,*args,**kwargs)
    def open_probe(path,*args,**kwargs):
        if stage=="DIRFD_ENTRY_OPEN" and path==child.name and kwargs.get("dir_fd") is not None:
            raise OSError(number,"private open diagnostic")
        return original_open(path,*args,**kwargs)
    with monkeypatch.context() as m:
        m.setattr(Path,"lstat",denied_lstat)
        m.setattr(os,"stat",stat_probe)
        m.setattr(os,"open",open_probe)
        blocked=[];recovered=[]
        folders,used,ready,_=archive_inventory(o.root,blocked=blocked,recovered=recovered)
        assert folders==[folder] and not ready and not recovered
        assert used>=BLOCKED_CYCLE_RESERVE
        assert blocked[0]["relative_refusal"]["operation"]==stage
        assert blocked[0]["relative_refusal"]["errno"]==number
        text=blocked_report(blocked)
        assert "DIRFD_RECOVERY_REFUSED · "+stage in text
        assert "errno="+str(number) in text
        assert "private metadata diagnostic" not in text
        assert "private open diagnostic" not in text
    assert before=={p.name:p.read_bytes() for p in folder.iterdir()}


def test_valid_relative_recovery_remains_accepted(tmp_path,monkeypatch):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=="COMPLETE"
    folder=next(o.root.glob("generation-*"));child=folder/FILES[0]
    before={p.name:p.read_bytes() for p in folder.iterdir()}
    original=Path.lstat
    def denied(path,*args,**kwargs):
        if path==child:
            raise PermissionError(errno.EPERM,"Operation not permitted")
        return original(path,*args,**kwargs)
    with monkeypatch.context() as m:
        m.setattr(Path,"lstat",denied)
        blocked=[];recovered=[]
        _,used,ready,_=archive_inventory(o.root,blocked=blocked,recovered=recovered)
        assert ready==recovered==[folder] and not blocked
        assert used==sum(map(len,before.values()))
    assert before=={p.name:p.read_bytes() for p in folder.iterdir()}
