"""Device acceptance of real native archives, with a private scratch index only.

Capture and recover are separate process invocations. The scratch manifest is
explicitly authorized by this diagnostic, NOT a live central-agent seal.
No Telegram delivery, live activation or production calibration is claimed.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

ROOT = Path('/home/userland/zeynal-test-isolated/data')
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def guard(scratch):
    """Fail closed on network, SQL writes and Python file mutations outside scratch."""
    def deny(*args, **kwargs):
        raise PermissionError('DEVICE_PROBE_NETWORK_OR_WRITE_DENIED')
    socket.socket.connect=deny
    socket.socket.connect_ex=deny
    socket.create_connection=deny
    socket.getaddrinfo=deny
    connect=sqlite3.connect
    def readonly(database,*args,**kwargs):
        raw=os.fsdecode(database)
        if raw==':memory:':return connect(database,*args,**kwargs)
        if raw.startswith('file:'):
            if parse_qs(urlsplit(raw).query).get('mode')!=['ro']:return deny()
        else:raw='file:'+quote(str(Path(raw).resolve()))+'?mode=ro'
        kwargs['uri']=True
        return connect(raw,*args,**kwargs)
    sqlite3.connect=readonly
    def in_scratch(path):
        if not isinstance(path,(str,bytes,os.PathLike)):return False
        p=Path(os.fsdecode(path)).absolute()
        return p.resolve()==p and (p==scratch or scratch in p.parents)
    # os.fdopen(fd, 'wb') also emits an 'open' audit event, with an
    # integer descriptor instead of a pathname. Only descriptors opened
    # by our guarded os.open for a private scratch file may be wrapped.
    approved={}
    original_open=os.open
    def guarded_open(path,flags,mode=0o777,*,dir_fd=None):
        writing=bool(flags & WRITE_FLAGS)
        if writing and (dir_fd is not None or not in_scratch(path)):deny()
        fd=original_open(path,flags,mode,dir_fd=dir_fd)
        approved.pop(fd,None)
        if writing:
            try:
                p=Path(os.fsdecode(path)).absolute()
                a=os.fstat(fd);b=p.lstat()
                if (not stat.S_ISREG(a.st_mode) or not stat.S_ISREG(b.st_mode)
                    or (a.st_dev,a.st_ino)!=(b.st_dev,b.st_ino)
                    or a.st_uid!=os.geteuid() or a.st_mode&0o077
                    or not in_scratch(p)):
                    deny()
                approved[fd]=(p,a.st_dev,a.st_ino)
            except BaseException:
                os.close(fd)
                raise
        return fd
    def approved_descriptor(fd):
        item=approved.get(fd)
        if item is None:return False
        p,dev,ino=item
        try:
            a=os.fstat(fd);b=p.lstat()
            return (in_scratch(p) and stat.S_ISREG(a.st_mode) and stat.S_ISREG(b.st_mode)
                    and (a.st_dev,a.st_ino)==(b.st_dev,b.st_ino)==(dev,ino)
                    and a.st_uid==os.geteuid() and not a.st_mode&0o077)
        except OSError:return False
    def audit(event,args):
        if event=='open':
            path,mode,flags=args
            if isinstance(flags,int) and flags & WRITE_FLAGS:
                if type(path) is int:
                    if not approved_descriptor(path):deny()
                elif not in_scratch(path):deny()
        elif event in ('os.mkdir','os.remove','os.rmdir','os.chmod','os.chown','os.utime','os.truncate'):
            if not in_scratch(args[0]):deny()
        elif event=='os.rename':
            if not all(in_scratch(p) for p in args[:2]):deny()
        elif event in ('os.link','os.symlink','subprocess.Popen','os.system'):
            deny()
    os.open=guarded_open
    sys.addaudithook(audit)
    sys.dont_write_bytecode=True


def reader_for(root):
    from ledger_reports import LedgerReports
    from hybrid_engine.europe_live import EuropeanRegistry, EuropeanService
    from hybrid_engine.europe_reports import EuropeanReports, EuropeanReportRouter
    from hybrid_engine.data import local_path
    class NativeRegistry(EuropeanRegistry):
        def __init__(self,league,path):
            self.root=local_path(path);self.league=league
    class NativeService(EuropeanService):
        def __init__(self,league,path):
            self.league=league;self.registry=NativeRegistry(league,path)
    class RequiredReport:
        def __init__(self,league):
            self.league=league;self.path=root/'europe'/league.lower()
        def read(self,league,fixture):
            if league!=self.league or not self.path.is_dir():
                raise ValueError('EUROPE_INDEPENDENT_ARCHIVE_MISSING')
            return EuropeanReports(NativeService(league,self.path)).read(league,fixture)
    db=root/'live-nba/nba-hybrid.sqlite'
    if not db.is_file():raise ValueError('NBA_LEDGER_MISSING')
    return EuropeanReportRouter(LedgerReports(db),{k:RequiredReport(k) for k in ('EUROLEAGUE','EUROCUP')})


def scientific_pin(scan):
    from core.team_identity import digest
    reviews=[{k:v for k,v in row.items() if k not in ('incremental_index','restart_checkpoint_revalidated')}
             for row in scan.reviews]
    pairs=[[[list(k),v] for k,v in sorted(group.items())] for _,group in scan.comparisons]
    details=[[list(k),dict(v)] for k,v in sorted(scan.fixture_details.items())]
    return digest(dict(reviews=reviews,pairs=pairs,details=details,
                       position=scan.position,cutoff=scan.cutoff,labels=scan.labels_sha256))


def paired(root,scratch,phase,began):
    from hybrid_engine.paired_archive_continuation import PairedArchiveContinuation
    os.environ['ZEYNAL_A3_DURABLE_CURSOR']='1'
    index=scratch/'index'
    marker=scratch/'reference.json'
    if phase=='recover' and not marker.is_file():
        return dict(status='CAPTURE_REFERENCE_MISSING_NOT_ACCEPTED')
    scan=PairedArchiveContinuation(root,reader_for(root),int(time.time()),index_dir=index)
    if scan.checkpoint is None:raise ValueError('DEVICE_CHECKPOINT_UNAVAILABLE')
    previous=None
    if phase=='recover':
        with marker.open('rb') as stream:previous=json.load(stream)
        if (scan.checkpoint.saved_position!=previous['position'] or
                scan.cutoff!=previous['cutoff'] or scan.labels_sha256!=previous['labels']):
            return dict(status='CONTEXT_CHANGED_NOT_ACCEPTED',checkpoint=scan.checkpoint.status())
    elif scan.checkpoint.saved_position or marker.exists():
        raise ValueError('CAPTURE_REQUIRES_FRESH_SCRATCH')
    target=previous['position'] if previous else min(4,len(scan.members))
    deadline=began+75.
    while scan.position<target and time.monotonic()<deadline:
        old=(scan.position,scan._detail_summary('PENDING')['checkpoints'])
        scan.advance(int(time.time()),deadline=deadline,page_size=min(4,target-scan.position),finalize=False)
        if old==(scan.position,scan._detail_summary('PENDING')['checkpoints']):break
    # Only a fully validated nonempty prefix is admitted. Never assert full coverage.
    valid=(scan.position>0 and not any(v.get('status')!='READ' for v in scan.archives.values())
           and not any(v.get('status')=='FAILED' for v in scan.reviews)
           and time.monotonic()-began<80.)
    summary=dict(position=scan.position,total=len(scan.members),cutoff=scan.cutoff,
                 labels=scan.labels_sha256,inventory=scan.membership_sha256,
                 scientific_pin=scientific_pin(scan),records=scan.retained_pairs,
                 archives=scan.archives,checkpoint=scan.checkpoint.status())
    if phase=='capture':
        if valid and scan.position<len(scan.members):
            # Diagnostic authorization only; never calls the live seal hook.
            scan.checkpoint.commit(scan,False)
            saved=scan.checkpoint.read(scan.checkpoint.manifest)
            summary['checkpoint']=scan.checkpoint.status()
            saved_pages=sum(bool(scan.checkpoint.read(scan.checkpoint.page_path(folder)))
                            for _,folder in scan.members[:scan.position])
            summary['checkpoint_pages_readable']=saved_pages
            if saved and saved.get('position')==scan.position and scan.retained_pairs>0 and saved_pages==scan.position:
                with marker.open('x',encoding='utf8') as stream:json.dump(summary,stream)
                return dict(status='SCRATCH_PREFIX_CAPTURE_PASS',**summary)
    elif valid and scan.position==target and scan.checkpoint.restored==target and (
        summary['scientific_pin']==previous['scientific_pin'] and
        summary['inventory']==previous['inventory'] and summary['records']==previous['records']):
        return dict(status='REAL_PREFIX_RESTART_PASS_ONLY',**summary)
    return dict(status='NOT_ACCEPTED',**summary)


async def overtime(root,began):
    from hybrid_engine.adaptive_data import FeatureStore
    from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
    from hybrid_engine.rotation_cycle import prepared_rotation_overtime
    from hybrid_engine.overtime_market_input import replay
    import numpy as np
    def forbidden(*a,**k):raise PermissionError('NETWORK_FORBIDDEN')
    from hybrid_engine.data import local_path
    class NativeReadOnlyStore(FeatureStore):
        def __init__(self):
            # The normal constructor calls mkdir even for existing directories.
            # Reproduce its exact read scope without any archive mutation.
            self.root=local_path(root/'adaptive-v2/inputs')
            self.native=self.root/'native'
            self.roots=(local_path(root/'live-nba/assets'),self.native)
            self.boxes=self.root/'boxes'
            self.fetcher=forbidden
            self.retry={}
            if not all(p.is_dir() for p in (self.root,self.native,self.roots[0])):
                raise ValueError('NATIVE_ARCHIVE_MISSING')
    store=NativeReadOnlyStore()
    assessment=SimpleNamespace(worker=SimpleNamespace(store=store),overtime_fits={})
    cache={}
    worker=NBAOvertimeWarmup(assessment,rotation_store=store,rotation_cache=cache)
    slices=[]
    while time.monotonic()-began<75. and len(slices)<64:
        await worker.tick()
        slices.append(dict(status=worker.status,**(worker.last_slice or {})))
        if worker.status!='ARCHIVE_CONTINUATION_PENDING':break
    result=dict(status=worker.status,slices=slices,reason=worker.last_reason)
    if worker.status!='READY' or time.monotonic()-began>=80.:return result
    season,slot,model=cache['NBA']
    # Synthetic tied paths only: real archive fit, not a real fixture forecast.
    now=int(time.time())
    target=dict(league='NBA',season=season,fixture_id='DEVICE_PROBE_NOT_REAL_FIXTURE',fixture_start_utc=now+3600)
    paths=np.full((64,4,2),25,dtype=np.int32)
    evidence=prepared_rotation_overtime(store,target,paths,asof_utc=now,cache=cache)
    ot=replay(evidence,target,paths,regulation_issued_utc=now)
    if not np.all(paths==25) or np.any((paths.sum(axis=1)+ot)[:,0]==(paths.sum(axis=1)+ot)[:,1]):
        return dict(result,status='OVERTIME_REPLAY_FAILED')
    return dict(result,status='REAL_NATIVE_FIT_SYNTHETIC_REPLAY_PASS_ONLY',
                model_sha256=model['sha256'],native_ot_games=model['payload']['conditional_training_games'],
                native_training_games=len(model['payload']['training_ids']),cutoff=model['payload']['cutoff_utc'],
                synthetic_paths=64,regulation_unchanged=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('phase',choices=('capture','recover','overtime'))
    p.add_argument('--scratch',required=True,type=Path)
    a=p.parse_args()
    scratch=a.scratch.absolute()
    root=ROOT.absolute()
    # Require an explicit fresh private location, never the active A3 index.
    if (scratch.resolve()!=scratch or not scratch.is_dir() or
        not scratch.name.startswith('zeynal-device-accept-') or
        root in scratch.parents or scratch in root.parents or scratch==root or
        scratch.stat().st_uid!=os.geteuid() or scratch.stat().st_mode&0o077):
        raise SystemExit('PRIVATE_DEVICE_PROBE_SCRATCH_REQUIRED')
    guard(scratch)
    began=time.monotonic()
    try:
        result=asyncio.run(overtime(root,began)) if a.phase=='overtime' else paired(root,scratch,a.phase,began)
    except (OSError,ValueError,TypeError,KeyError,RuntimeError,sqlite3.Error) as exc:
        from hybrid_engine.sqlite_read_guard import error_reason
        result=dict(status='NOT_ACCEPTED',reason=error_reason(exc))
    result.update(phase=a.phase,elapsed_seconds=round(time.monotonic()-began,3),
                  source_requests=0,source_archive_writes=False,staging_acceptance=False,
                  live_seal_verified=False,calibration_performed=False,
                  scope='PRIVATE_DEVICE_PROBE_ONLY')
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result['status'] in ('SCRATCH_PREFIX_CAPTURE_PASS','REAL_PREFIX_RESTART_PASS_ONLY',
                                    'REAL_NATIVE_FIT_SYNTHETIC_REPLAY_PASS_ONLY') else 1


if __name__=='__main__':
    sys.exit(main())
