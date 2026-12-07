"""Bounded, resumable input-copy transaction journal for offline acceptance.

The 2 GiB limit is a per-invocation logical copy budget, not a total retained
snapshot size limit. A frozen suffix is deferred until the next invocation.
Each copy slice has
a much smaller independent I/O budget; a filesystem reserve and explicit
per-file/metadata guards still fail closed. No partial input set is admitted
to research. Only destination-private files are ever written.
"""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from hybrid_engine.data import local_path
from hybrid_engine.p0_segment_storage import _stream_pin, _rename_noreplace, _sync_dir
from hybrid_engine.runtime_stage_state import LEASE_TTL, HEARTBEAT_SECONDS, encoded

ROOTS=("live-nba/assets","adaptive-v2/inputs")
OLD_FILES=16000
OLD_BYTES=2*1024**3
WINDOW_BYTES=2*1024**3
WINDOW_FILES=16000
BATCH_FILES=256
BATCH_BYTES=128*1024**2
MAX_SINGLE=32*1024**2
MAX_PLAN_FILES=100000
RESERVE=128*1024**2


class SnapshotDeferred(Exception):
    def __init__(self,report):
        self.report=report
        super().__init__(report["status"])


def file_identity(path,*,allow_oversize=False):
    if path.resolve()!=path:raise ValueError("SNAPSHOT_INPUT_SYMLINK")
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode):raise ValueError("SNAPSHOT_INPUT_NONREGULAR")
    if s.st_size>MAX_SINGLE and not allow_oversize:
        raise ValueError(f"SNAPSHOT_SINGLE_FILE_LIMIT file={path.name} actual_bytes={s.st_size} limit_bytes={MAX_SINGLE}")
    return (s.st_size,s.st_mtime_ns,s.st_ino,s.st_dev)


def inventory(root,*,allow_oversize=False):
    root=local_path(root)
    if not root.is_dir():raise ValueError("SNAPSHOT_INPUT_ROOT_MISSING")
    result={}
    def fail(exc):raise exc
    for folder,dirs,files in os.walk(root,followlinks=False,onerror=fail):
        dirs.sort()
        for name in dirs:
            if not stat.S_ISDIR((Path(folder)/name).lstat().st_mode):
                raise ValueError("SNAPSHOT_INPUT_SYMLINK")
        for name in sorted(files):
            if not name.endswith(".json"):continue
            p=Path(folder)/name
            result[p.relative_to(root).as_posix()]=file_identity(p,allow_oversize=allow_oversize)
            if len(result)>MAX_PLAN_FILES:
                raise ValueError(f"SNAPSHOT_METADATA_LIMIT observed_files_at_least={len(result)} limit_files={MAX_PLAN_FILES}")
    return result


def budget_report(plan):
    count=len(plan);size=sum(v[0] for v in plan.values())
    roots={name:dict(files=sum(k.startswith(name+"/") for k in plan),
                     bytes=sum(v[0] for k,v in plan.items() if k.startswith(name+"/"))) for name in ROOTS}
    feed_wrappers=sum(Path(k).parent==Path("adaptive-v2/inputs") and Path(k).name.startswith("feed-") for k in plan)
    first_files=first_bytes=0
    for v in plan.values():
        if v[0]>MAX_SINGLE or first_files>=WINDOW_FILES or first_bytes+v[0]>WINDOW_BYTES:break
        first_files+=1;first_bytes+=v[0]
    return dict(files=count,bytes=size,root_counts=roots,feed_wrapper_files=feed_wrappers,original_limit_files=OLD_FILES,
                window_byte_limit=WINDOW_BYTES,window_file_limit=WINDOW_FILES,
                first_window_files=first_files,first_window_bytes=first_bytes,
                deferred_after_first_window_files=count-first_files,deferred_after_first_window_bytes=size-first_bytes,
                original_limit_bytes=OLD_BYTES,original_file_limit_exceeded=count>OLD_FILES,
                original_byte_limit_exceeded=size>OLD_BYTES,
                batch_file_limit=BATCH_FILES,batch_byte_limit=BATCH_BYTES,
                metadata_file_limit=MAX_PLAN_FILES,per_file_limit_bytes=MAX_SINGLE)


def make_plan(source,*,allow_oversize=False):
    plan={}
    for name in ROOTS:
        plan.update({name+"/"+key:v for key,v in inventory(source/name,allow_oversize=allow_oversize).items()})
        if len(plan)>MAX_PLAN_FILES:
            raise ValueError(f"SNAPSHOT_METADATA_LIMIT observed_files_at_least={len(plan)} limit_files={MAX_PLAN_FILES}")
    return dict(sorted(plan.items()))


def diagnose(source,*,check_content=False):
    source=local_path(source);plan=make_plan(source,allow_oversize=True)
    report=budget_report(plan);fs=os.statvfs(source)
    largest=sorted(plan.items(),key=lambda item:(-item[1][0],item[0]))
    oversized=[(k,v) for k,v in largest if v[0]>MAX_SINGLE]
    invalid=[];checked=0;invalid_count=0;changed_count=0
    if check_content:
        for key,meta in plan.items():
            if meta[0]>MAX_SINGLE:continue
            try:
                path=source/key
                if file_identity(path)!=meta:raise OSError("INPUT_CHANGED")
                with path.open("rb") as f:
                    body=f.read(MAX_SINGLE+1)
                if len(body)!=meta[0] or file_identity(path)!=meta:raise OSError("INPUT_CHANGED")
                checked+=1
                json.loads(body)
            except (UnicodeError,json.JSONDecodeError,RecursionError):
                invalid_count+=1
                if len(invalid)<20:invalid.append(dict(file=key,bytes=meta[0],reason="INVALID_JSON_SYNTAX_OR_DEPTH"))
            except (OSError,ValueError):
                changed_count+=1
                if len(invalid)<20:invalid.append(dict(file=key,bytes=meta[0],reason="UNREADABLE_OR_CHANGED"))
    return dict(report,source_filesystem_available_bytes=fs.f_bavail*fs.f_frsize,
                source_filesystem_available_inodes=fs.f_favail,physical_reserve_bytes=RESERVE,
                count_scope="JSON_FILES_NOT_FIXTURE_COUNT",
                largest_files=[dict(file=k,bytes=v[0]) for k,v in largest[:10]],
                oversized_files_count=len(oversized),oversized_bytes=sum(v[0] for k,v in oversized),
                oversized_files=[dict(file=k,bytes=v[0]) for k,v in oversized[:20]],
                content_check="JSON_SYNTAX_ONLY" if check_content else "NOT_RUN",
                content_checked_files=checked,invalid_json_count=invalid_count if check_content else None,
                unreadable_or_changed_count=changed_count if check_content else None,
                content_issue_examples=invalid)


@contextmanager
def exclusive(path):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError("SNAPSHOT_LOCK_INVALID")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:raise ValueError("SNAPSHOT_COPY_LEASE_HELD") from exc
        yield
    finally:os.close(fd)


def sha(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def target_for(key,data,evidence):
    p=Path(key)
    if p.is_absolute() or ".." in p.parts or not any(key.startswith(root+"/") for root in ROOTS):
        raise ValueError("SNAPSHOT_PLAN_PATH")
    if p.parent==Path("adaptive-v2/inputs") and p.name.startswith("feed-"):
        return evidence/"feeds"/p.name
    return data/p


def copy_atomic(origin,target,expected,temp,heartbeat):
    if file_identity(origin)!=expected:raise ValueError("SNAPSHOT_FROZEN_INPUT_CHANGED")
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if target.exists() or target.is_symlink():
        # A crash after atomic rename but before SQLite commit: adopt only
        # an exact verified copy of the same frozen source.
        row=_stream_pin(origin)
        if _stream_pin(target)!=row or file_identity(origin)!=expected:
            raise ValueError("SNAPSHOT_UNCOMMITTED_TARGET_PIN")
        return row
    # The name is deterministic and belongs to this destination journal.
    # Only its own abandoned temporary regular file may be removed on resume.
    if temp.exists() or temp.is_symlink():
        st=temp.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
            raise ValueError("SNAPSHOT_TEMP_NOT_OWNED")
        temp.unlink()
    with temp.open("xb") as raw:
        class Output:
            def write(self,chunk):
                raw.write(chunk);heartbeat()
        row=_stream_pin(origin,Output())
        raw.flush();os.fsync(raw.fileno())
    if row["size"]!=expected[0] or file_identity(origin)!=expected or _stream_pin(temp)!=row:
        raise ValueError("SNAPSHOT_FROZEN_INPUT_CHANGED")
    _rename_noreplace(temp,target)
    _sync_dir(target.parent);_sync_dir(temp.parent)
    if temp.exists() or _stream_pin(target)!=row:raise ValueError("SNAPSHOT_COPY_PUBLICATION_PIN")
    return row


def copy_batches(source,data,evidence,*,max_batches=None,progress=None):
    source,data,evidence=map(local_path,(source,data,evidence))
    if source==data or source in data.parents or data in source.parents or source==evidence or source in evidence.parents or evidence in source.parents:
        raise ValueError("SNAPSHOT_ROOT_OVERLAP")
    if max_batches is not None and (type(max_batches) is not int or max_batches<1):
        raise ValueError("SNAPSHOT_BATCH_COUNT_INVALID")
    if BATCH_FILES<1 or BATCH_BYTES<MAX_SINGLE or WINDOW_BYTES<MAX_SINGLE or WINDOW_FILES<1:raise ValueError("SNAPSHOT_BATCH_POLICY")
    for name in ROOTS:(data/name).mkdir(mode=0o700,parents=True,exist_ok=True)
    dbpath=evidence/"input-copy.sqlite";temp=evidence/".input-copy.pending"
    if dbpath.is_symlink():raise ValueError("SNAPSHOT_JOURNAL_PATH")
    with exclusive(evidence/"input-copy.lock"),closing(sqlite3.connect(dbpath,timeout=3)) as db:
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS plan(seq INTEGER PRIMARY KEY,key TEXT UNIQUE NOT NULL,meta TEXT NOT NULL,pin TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL)")
        def get():
            raw=db.execute("SELECT body FROM state WHERE id=1").fetchone()
            return json.loads(raw[0]) if raw else None
        def put(state):
            db.execute("INSERT OR REPLACE INTO state VALUES(1,?)",(encoded(state),))
        state=get()
        if state is None:
            plan=make_plan(source);budget=budget_report(plan)
            state=dict(source=str(source),data=str(data),evidence=str(evidence),
                plan_sha256=sha(plan),cursor=0,copied_bytes=0,checkpoint_sha256=sha([]),
                batches=0,state="PENDING",budget=budget,
                captured_at_utc=int(time.time()),lease_ttl_seconds=LEASE_TTL,
                heartbeat_seconds=HEARTBEAT_SECONDS)
            with db:
                db.executemany("INSERT INTO plan(seq,key,meta) VALUES(?,?,?)",
                               [(i,key,encoded(v)) for i,(key,v) in enumerate(plan.items(),1)])
                put(state)
        else:
            if (state["source"],state["data"],state["evidence"])!=(str(source),str(data),str(evidence)):
                raise ValueError("SNAPSHOT_RESUME_SCOPE_MISMATCH")
            plan={k:tuple(json.loads(m)) for k,m in db.execute("SELECT key,meta FROM plan ORDER BY seq")}
            if sha(plan)!=state["plan_sha256"] or budget_report(plan)!=state["budget"]:
                raise ValueError("SNAPSHOT_PLAN_PIN")
        budget=state["budget"]
        # Re-derive the committed prefix, its hash and actual byte count.
        # No source write and no trust in the stored cursor alone.
        chain=sha([]);count=0;committed_bytes=0
        for seq,key,meta,pin in db.execute("SELECT seq,key,meta,pin FROM plan ORDER BY seq"):
            if seq<=state["cursor"]:
                if pin is None:raise ValueError("SNAPSHOT_CHECKPOINT_GAP")
                row=json.loads(pin)
                if row["size"]!=json.loads(meta)[0] or _stream_pin(target_for(key,data,evidence))!=row:
                    raise ValueError("SNAPSHOT_COMMITTED_FILE_PIN")
                chain=sha([chain,seq,key,row]);count+=1;committed_bytes+=row["size"]
            elif pin is not None:raise ValueError("SNAPSHOT_CHECKPOINT_GAP")
        if count!=state["cursor"] or chain!=state["checkpoint_sha256"] or committed_bytes!=state["copied_bytes"]:
            raise ValueError("SNAPSHOT_CHECKPOINT_PIN")
        if progress:progress(dict(status="SNAPSHOT_INPUT_PLAN",**budget,cursor=count,checkpoint_sha256=chain))
        def defer(reason):
            state.update(state="DEFERRED_BACKOFF",reason=reason,retry_at_utc=int(time.time())+(LEASE_TTL if reason=="PHYSICAL_RESERVE" else 0))
            with db:put(state)
            return SnapshotDeferred(dict(status="SNAPSHOT_COPY_DEFERRED",reason=reason,
                cursor=state["cursor"],total_files=budget["files"],copied_bytes=state["copied_bytes"],
                total_bytes=budget["bytes"],checkpoint_sha256=state["checkpoint_sha256"],
                deferred_files=budget["files"]-state["cursor"],deferred_bytes=budget["bytes"]-state["copied_bytes"],
                window_copied_bytes=state["copied_bytes"]-initial_bytes,window_copied_files=state["cursor"]-initial_cursor,
                window_byte_limit=WINDOW_BYTES,window_file_limit=WINDOW_FILES,
                retry_at_utc=state["retry_at_utc"],resume_required=True))
        if state["state"]=="DEFERRED_BACKOFF" and state.get("reason")=="PHYSICAL_RESERVE" and int(time.time())<state.get("retry_at_utc",0):
            raise SnapshotDeferred(dict(status="SNAPSHOT_COPY_DEFERRED",reason="PHYSICAL_RESERVE_BACKOFF",
                cursor=count,total_files=budget["files"],retry_at_utc=state["retry_at_utc"],resume_required=True))
        batches=0;initial_bytes=state["copied_bytes"];initial_cursor=state["cursor"]
        while state["cursor"]<budget["files"]:
            if max_batches is not None and batches>=max_batches:raise defer("OPERATOR_BATCH_WINDOW")
            remaining=budget["bytes"]-state["copied_bytes"]
            window_bytes=WINDOW_BYTES-(state["copied_bytes"]-initial_bytes)
            window_files=WINDOW_FILES-(state["cursor"]-initial_cursor)
            next_meta=json.loads(db.execute("SELECT meta FROM plan WHERE seq=?",(state["cursor"]+1,)).fetchone()[0])
            if window_files<=0 or next_meta[0]>window_bytes:raise defer("WINDOW_COPY_BUDGET")
            fs=os.statvfs(data)
            if fs.f_bavail*fs.f_frsize<min(remaining,BATCH_BYTES,window_bytes)+RESERVE or fs.f_favail<min(BATCH_FILES,window_files,budget["files"]-state["cursor"])+16:
                raise defer("PHYSICAL_RESERVE")
            start=time.monotonic();last_beat=start
            now=int(time.time())
            state.update(state="LEASED",heartbeat_at_utc=now,lease_until_utc=now+LEASE_TTL,reason="COPY_BATCH")
            with db:put(state)
            state["state"]="RUNNING"
            with db:put(state)
            def heartbeat():
                nonlocal last_beat
                if time.monotonic()-last_beat>=HEARTBEAT_SECONDS:
                    now=int(time.time())
                    state.update(heartbeat_at_utc=now,lease_until_utc=now+LEASE_TTL)
                    with db:put(state)
                    last_beat=time.monotonic()
            pending=[];nbytes=0;next_chain=state["checkpoint_sha256"]
            rows=db.execute("SELECT seq,key,meta FROM plan WHERE seq>? ORDER BY seq LIMIT ?",
                            (state["cursor"],min(BATCH_FILES,window_files))).fetchall()
            for seq,key,meta in rows:
                expected=tuple(json.loads(meta))
                if nbytes+expected[0]>min(BATCH_BYTES,window_bytes) or (pending and time.monotonic()-start>=LEASE_TTL):break
                fs=os.statvfs(data)
                if fs.f_bavail*fs.f_frsize<expected[0]+RESERVE or fs.f_favail<16:
                    if pending:break
                    raise defer("PHYSICAL_RESERVE")
                origin=source/key;target=target_for(key,data,evidence)
                row=copy_atomic(origin,target,expected,temp,heartbeat)
                pending.append((encoded(row),seq));nbytes+=row["size"]
                next_chain=sha([next_chain,seq,key,row]);heartbeat()
            if not pending:raise ValueError("SNAPSHOT_BATCH_NO_PROGRESS")
            state.update(cursor=pending[-1][1],copied_bytes=state["copied_bytes"]+nbytes,
                checkpoint_sha256=next_chain,batches=state["batches"]+1,
                state="COMMITTED",completed_at_utc=int(time.time()))
            with db:
                db.executemany("UPDATE plan SET pin=? WHERE seq=? AND pin IS NULL",pending)
                put(state)
            batches+=1
            if progress:progress(dict(status="SNAPSHOT_COPY_PROGRESS",cursor=state["cursor"],
                total_files=budget["files"],copied_bytes=state["copied_bytes"],total_bytes=budget["bytes"],
                batch_files=len(pending),batch_bytes=nbytes,batches=state["batches"],
                window_copied_bytes=state["copied_bytes"]-initial_bytes,window_copied_files=state["cursor"]-initial_cursor,
                deferred_files=budget["files"]-state["cursor"],deferred_bytes=budget["bytes"]-state["copied_bytes"],
                checkpoint_sha256=next_chain,lease_ttl_seconds=LEASE_TTL))
        # Frozen membership excludes later additions, not any member of the
        # captured plan. Refuse missing/changed old inputs before research.
        for key,meta in plan.items():
            if file_identity(source/key)!=meta:raise ValueError("SNAPSHOT_FROZEN_INPUT_CHANGED")
        pins={k:json.loads(p) for k,p in db.execute("SELECT key,pin FROM plan ORDER BY seq")}
        if len(pins)!=budget["files"]:raise ValueError("SNAPSHOT_CHECKPOINT_GAP")
        state.update(state="COMMITTED",reason="ALL_FROZEN_INPUTS_COPIED")
        with db:put(state)
        return dict(**budget,original_file_pins=pins,batches=state["batches"],
                    plan_sha256=state["plan_sha256"],checkpoint_sha256=state["checkpoint_sha256"],
                    copied_bytes=state["copied_bytes"],captured_at_utc=state["captured_at_utc"],
                    lease_ttl_seconds=LEASE_TTL,heartbeat_seconds=HEARTBEAT_SECONDS,
                    membership="FROZEN_INPUT_SET_LATER_ADDITIONS_EXCLUDED")
