"""Offline operator provisioning. No polling, tokens, provider or model code.

Only a fresh sibling workspace is written. Existing launcher and source
locks must be available; read-only opens do not truncate or create them.
The caller must stop all other legacy writers, not just the Telegram bot.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
from contextlib import ExitStack, contextmanager

from hybrid_engine.data import local_path
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused


@contextmanager
def held_existing_lock(path):
    path=local_path(path)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd)
        if not stat.S_ISREG(s.st_mode):
            raise StorageRefused("P0_CUTOVER_LOCK_INVALID")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StorageRefused("P0_CUTOVER_WRITER_ACTIVE") from exc
        current=path.lstat()
        if (s.st_dev,s.st_ino)!=(current.st_dev,current.st_ino):
            raise StorageRefused("P0_CUTOVER_LOCK_CHANGED")
        yield
    finally:
        os.close(fd)


def prepare(legacy, workspace, poller_lock, *, all_writers_stopped=False):
    if all_writers_stopped is not True:
        raise StorageRefused("P0_CUTOVER_EXPLICIT_QUIESCENCE_REQUIRED")
    if not all(Path(p).is_absolute() for p in (legacy,workspace,poller_lock)):
        raise StorageRefused("P0_CUTOVER_ABSOLUTE_ROOTS_REQUIRED")
    legacy,workspace,poller_lock=map(local_path,(legacy,workspace,poller_lock))
    if not legacy.is_dir() or not poller_lock.is_file() or poller_lock.name!="test-bot.lock":
        raise StorageRefused("P0_CUTOVER_EXISTING_POLLER_LOCK_REQUIRED")
    data_root=poller_lock.parent
    for a,b in ((legacy,workspace),(data_root,workspace),(data_root,legacy)):
        if a==b or a in b.parents or b in a.parents:
            raise StorageRefused("P0_CUTOVER_ROOT_OVERLAP")
    if workspace.exists():
        raise StorageRefused("P0_CUTOVER_WORKSPACE_EXISTS")
    with ExitStack() as stack:
        stack.enter_context(held_existing_lock(poller_lock))
        for lock in (legacy/'.nba-p0-cycle.lock',legacy/'roster'/'.nba-source-access.lock'):
            if lock.exists() or lock.is_symlink():
                stack.enter_context(held_existing_lock(lock))
        view=NativeP0Archive.create(legacy,workspace)
        view.verify_legacy(legacy)
        with view.cycle():
            used,files,active,_,_=view.usage()
            if used or active:
                raise StorageRefused("P0_CUTOVER_EMPTY_INCREMENT_REQUIRED")
        return dict(status="P0_WORKSPACE_PREPARED_NOT_LIVE",
                    workspace=str(view.workspace),baseline_sha256=view.baseline_sha256,
                    legacy_files=len(view.baseline),
                    legacy_bytes=sum(v['size'] for v in view.baseline.values()),
                    native_files=files,incremental_bytes=used,request_limit=16,
                    provider_requests=0,legacy_modified=False,bot_started=False)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--legacy",required=True)
    p.add_argument("--workspace",required=True)
    p.add_argument("--poller-lock",required=True)
    p.add_argument("--all-writers-stopped",action="store_true")
    args=p.parse_args()
    try:
        print(json.dumps(prepare(args.legacy,args.workspace,args.poller_lock,
                                 all_writers_stopped=args.all_writers_stopped),sort_keys=True))
    except (OSError,ValueError,KeyError,TypeError) as exc:
        p.exit(2,"P0_CUTOVER_REFUSED: "+str(exc)+"\n")


if __name__=="__main__":
    main()
