"""Restart recovery is derived metadata reuse, not a new archive acceptance."""
import errno
import json
from pathlib import Path

import pytest

from hybrid_engine import paired_archive_continuation as pac
from hybrid_engine.paired_checkpoint import DurablePrefix
from hybrid_engine.pipeline_orchestrator import QuantCalibrationCriticAgent
from hybrid_engine.paired_incremental_index import digest


@pytest.fixture
def setup_scan(tmp_path,monkeypatch):
    root=tmp_path/'archive'
    derived=tmp_path/'derived'
    folders=[root/'p1',root/'p2']
    for folder in folders:
        folder.mkdir(parents=True)
        (folder/'plan.json').write_text('{"version":1}')
        (folder/'forecasts').mkdir()
        (folder/'forecasts'/'first-1.json').write_text('{"v":1}')
    base=dict(league='NBA',season='2026/27',fixture_id='a',snapshot_sha256='a'*64,
              fixture_start_utc=1,label_available_utc=2)
    labels={('NBA','2026/27','a','a'*64):base}
    archives={'NBA':dict(status='READ',eligible_fixtures=1)}
    calls=[]
    def report(family,folder,current,now,**kwargs):
        yield
        calls.append(folder)
        index=pac.PERSISTENT_INDEX.get()
        def validate(raw):
            data=json.loads(raw)
            return digest(data),data
        for path in (folder/'plan.json',folder/'forecasts'/'first-1.json'):
            index.read(path,purpose='proof',maximum=4096,expected=None,validate=validate)
        label=current[('NBA','2026/27','a','a'*64)]
        candidate=dict(label,prediction=[100,101])
        return dict(family=family,status='PAIRED',groups=[],_fixture_details={
            ('NBA','2026/27','a'):dict(pairs=1,fields_present=0,fields_missing=4)}),{
                ('NBA','2026/27','v','model','candidate'):[(candidate,label)]}
    monkeypatch.setenv('ZEYNAL_A3_DURABLE_CURSOR','1')
    monkeypatch.setattr(pac,'membership',lambda root:tuple(('nba-v3',p) for p in folders))
    monkeypatch.setattr(pac,'lookup_labels',lambda reader:(labels,archives))
    monkeypatch.setattr(pac,'report_protocol_steps',report)
    def fresh(now=100):
        return pac.PairedArchiveContinuation(root,None,now,index_dir=derived)
    def seal(scan,report):
        agent=QuantCalibrationCriticAgent({},root)
        agent.paired_continuation=scan
        agent.acknowledge_committed({'data':{'reports':{'paired_archive':report}}})
        return agent
    return fresh,seal,folders,calls,labels,archives


def test_unsealed_pages_not_admitted_and_sealed_prefix_restores(setup_scan):
    fresh,seal,folders,calls,labels,archives=setup_scan
    first=fresh()
    pending=first.advance(100,page_size=1)
    assert pending['coverage']['scanned']==1
    assert not first.checkpoint.manifest.exists()
    assert fresh(101).checkpoint.saved_position==0
    # Wrong clock cannot authorize a checkpoint.
    forged=dict(pending,coverage=dict(pending['coverage'],cutoff_utc=99))
    seal(first,forged)
    assert not first.checkpoint.manifest.exists()
    seal(first,pending)
    second=fresh(101)
    assert second.cutoff==100 and second.checkpoint.saved_position==1
    assert second.position==0
    recovered=second.advance(101,page_size=1)
    assert recovered['coverage']['scanned']==1
    assert recovered['coverage']['state']=='PENDING'
    assert recovered['restart_checkpoint']['revalidated_protocols']==1
    assert calls==[folders[0]]
    assert second.comparisons==first.comparisons or second.comparisons[0][1]==first.comparisons[0][1]
    assert second.fixture_details==first.fixture_details
    complete=second.advance(101,page_size=1)
    assert complete['coverage']['state']=='COMPLETE'
    assert complete['coverage']['scanned']==2
    assert calls==folders
    assert seal(second,complete).paired_continuation is None
    assert fresh(102).checkpoint.saved_position==0


@pytest.mark.parametrize('change',['file','publication','denied','corrupt'])
def test_changed_or_inaccessible_proofs_never_skip_revalidation(setup_scan,monkeypatch,change):
    fresh,seal,folders,calls,labels,archives=setup_scan
    first=fresh()
    seal(first,first.advance(100,page_size=1))
    source=folders[0]/'forecasts'/'first-1.json'
    if change=='file':source.write_text('{"v":2}')
    elif change=='publication':(source.parent/'first-2.json').write_text('{}')
    elif change=='corrupt':first.checkpoint.page_path(folders[0]).write_text('{}')
    else:
        original=Path.open
        def denied(path,*args,**kwargs):
            if path==source:raise PermissionError(errno.EPERM,'denied')
            return original(path,*args,**kwargs)
        monkeypatch.setattr(Path,'open',denied)
    second=fresh(101)
    report=second.advance(101,page_size=1)
    assert report['restart_checkpoint']['revalidated_protocols']==0
    assert calls==[folders[0],folders[0]]
    if change=='denied':
        assert second.reviews[0]['status']=='FAILED'
    assert report['coverage']['state']=='PENDING'


@pytest.mark.parametrize('change',['new_later','new_earlier','correction','expired','membership'])
def test_frozen_context_requires_current_original_label_integrity(setup_scan,change):
    fresh,seal,folders,calls,labels,archives=setup_scan
    first=fresh()
    seal(first,first.advance(100,page_size=1))
    now=101
    if change.startswith('new'):
        b=dict(next(iter(labels.values())),fixture_id='b',snapshot_sha256='b'*64,
               label_available_utc=101 if change=='new_later' else 99)
        labels[('NBA','2026/27','b','b'*64)]=b
        archives['NBA']['eligible_fixtures']=2
    elif change=='correction':next(iter(labels.values()))['actual']=[99,100]
    elif change=='expired':now+=pac.MAX_AGE_SECONDS
    else:folders.reverse()
    second=fresh(now)
    if change=='new_later':
        assert second.cutoff==100 and len(second.labels)==1
        assert second.archives['NBA']['eligible_fixtures']==1
        assert second.checkpoint.saved_position==1
    else:
        assert second.cutoff==now and second.checkpoint.saved_position==0


def test_checkpoint_write_failure_is_not_archive_failure(setup_scan,monkeypatch):
    fresh,seal,folders,calls,labels,archives=setup_scan
    first=fresh()
    report=first.advance(100,page_size=1)
    monkeypatch.setattr(first.checkpoint,'write',lambda *args:False)
    seal(first,report)
    assert first.position==1
    assert first.checkpoint.note=='CHECKPOINT_WRITE_UNAVAILABLE'
    assert not first.checkpoint.manifest.exists()


def test_private_checkpoint_disk_budget_preserves_existing_bytes(setup_scan,monkeypatch):
    from hybrid_engine import paired_checkpoint as pc
    fresh,seal,folders,calls,labels,archives=setup_scan
    first=fresh()
    seal(first,first.advance(100,page_size=1))
    cp=first.checkpoint
    before={p.name:p.read_bytes() for p in cp.directory.iterdir()}
    monkeypatch.setattr(pc,'MAX_DIRECTORY_BYTES',sum(map(len,before.values())))
    assert not cp.write(cp.manifest,dict(identity=cp.identity,retired=True))
    assert {p.name:p.read_bytes() for p in cp.directory.iterdir()}==before
    assert fresh(101).checkpoint.saved_position==1
