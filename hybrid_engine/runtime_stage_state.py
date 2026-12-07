"""Staging-only operational state. Never opens a forecast or source ledger for writing."""
import asyncio
from collections import Counter
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

LEASE_TTL=120
HEARTBEAT_SECONDS=15
# A single lazy metadata executor, separate from scientific/IO worker slots.
# Journal transactions are short and serialized; no source or model work here.
_METADATA_EXECUTOR=ThreadPoolExecutor(max_workers=1,thread_name_prefix="zeynal-runtime-metadata")

async def metadata_call(fn,*args,**kwargs):
    return await asyncio.get_running_loop().run_in_executor(_METADATA_EXECUTOR,partial(fn,*args,**kwargs))

STAGES=("current_assessment","player_shadow","adaptive_v2","issue90","player_history","p0_prepare","overtime_history_verifier")


def encoded(value):
    return json.dumps(value,sort_keys=True,allow_nan=False,separators=(",",":"))


def pin(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def code(value):
    return value if isinstance(value,str) and re.fullmatch("[A-Z][A-Z0-9_]{0,127}",value) else "UNCLASSIFIED"


def metrics(report):
    r=report if isinstance(report,dict) else {}
    rows=r.get("captures")
    rows=rows if isinstance(rows,list) else None
    def integer(key):
        x=r.get(key)
        return x if type(x) is int and x>=0 else None
    evaluated=integer("capture_attempt_count")
    if evaluated is None and rows is not None:evaluated=len(rows)
    eligible=integer("eligible_not_yet_saved_count")
    if eligible is None:eligible=integer("eligible")
    published=integer("candidate_published_count")
    if published is None and rows is not None:published=sum(x.get("status")=="ARCHIVED" for x in rows if isinstance(x,dict))
    if published is None and "candidate_sha256" in r:published=int(r.get("status")=="CANDIDATE_ARCHIVED")
    if evaluated is None and r.get("fixture_id"):evaluated=1
    if eligible is None:eligible=integer("eligible_future_fixtures")
    if evaluated is None and r.get("status")=="NO_DUE_FIXTURE":evaluated=0;published=0
    reasons=Counter(code(x.get("reason")) for x in (rows or []) if isinstance(x,dict) and x.get("status")=="ABSTAIN")
    if r.get("reason"):reasons[code(r["reason"])]+=1
    status=code(r.get("status"))
    failures=[r.get(k) for k in ("source_failure","index_failure","alternate_index_failure")]
    if any(isinstance(f,dict) and f.get("http_status")==429 for f in failures) or status=="P0_AUTO_SOURCE_HTTP_429":
        reason="RATE_LIMITED_429"
    elif status in ("P0_AUTO_CYCLE_BUSY","P0_AUTO_SHARED_CACHE_BUSY"):
        reason="WAITING_UPSTREAM"
    elif status=="P0_AUTO_CYCLE_COOLDOWN" or (status=="NO_DUE_FIXTURE" and eligible is not None and eligible>0):
        reason="WAITING_RETRY_WINDOW"
    elif status=="P0_AUTO_HISTORY_READY_WAITING_WINDOW":
        reason="WAITING_PREMATCH_WINDOW"
    elif status in ("P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED","P0_AUTO_SOURCE_FALLBACK","P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE","P0_AUTO_HISTORY_INCOMPLETE","P0_AUTO_SOURCE_HTTP_401","P0_AUTO_SOURCE_HTTP_403","ARCHIVE_TIMEOUT","ARCHIVE_UNAVAILABLE","INSUFFICIENT_NATIVE_HISTORY","SLOT_CHANGED"):
        reason=status
    elif status=="P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY":
        reason="WAITING_PREMATCH_WINDOW"
    elif eligible==0:
        reason="NO_ELIGIBLE_DATA"
    elif status in ("ARCHIVE_CONTINUATION_PENDING","READING_ARCHIVE"):
        reason="CHECKPOINT_CONTINUATION"
    elif published==0 and status in ("CHECKED","CHECKED_NO_NEW_CANDIDATE","PARTIAL_ABSTAIN"):
        reason="COMPLETED_NO_CANDIDATE"
    else:reason=status
    result=dict(report_status=status,reason=reason,evaluated_count=evaluated,
        eligible_count=eligible,published_count=published,skip_reasons=dict(reasons),
        counts_scope="REPORTED_BY_STAGE_NOT_INFERRED",actual_cycle_requests=integer("actual_cycle_requests"))
    for key in ("cursor","total_references","cutoff_utc"):
        if integer(key) is not None:result[key]=integer(key)
    if isinstance(r.get("checkpoint_sha256"),str) and re.fullmatch("[0-9a-f]{64}",r["checkpoint_sha256"]):
        result["checkpoint_sha256"]=r["checkpoint_sha256"]
    return result


class StageJournal:
    def __init__(self,root,*,clock=time.time):
        self.root=Path(root).absolute()
        if self.root.resolve()!=self.root or self.root==Path("/data") or Path("/data") in self.root.parents:
            raise ValueError("RUNTIME_STATE_PATH_REFUSED")
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.db=self.root/"state.sqlite"
        if self.db.is_symlink():raise ValueError("RUNTIME_STATE_PATH_REFUSED")
        self.clock=clock;self.boot=uuid.uuid4().hex
        self.scheduler_errors={}
        with closing(self.connect()) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS stages(name TEXT PRIMARY KEY,body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS observations(kind TEXT PRIMARY KEY,body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS checkpoints(name TEXT PRIMARY KEY,body TEXT NOT NULL,sha TEXT NOT NULL)")
            for name in STAGES:
                db.execute("INSERT OR IGNORE INTO stages VALUES(?,?)",(name,encoded(dict(state="PENDING",reason="WAITING_UPSTREAM",boot_id=self.boot))))
    def connect(self):
        db=sqlite3.connect(self.db,timeout=3)
        db.execute("PRAGMA synchronous=FULL")
        return db
    def _update(self,name,owner,**values):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT body FROM stages WHERE name=?",(name,)).fetchone()
            body=json.loads(row[0])
            if body.get("owner")!=owner:raise ValueError("RUNTIME_LEASE_OWNER_MISMATCH")
            body.update(values)
            db.execute("UPDATE stages SET body=? WHERE name=?",(encoded(body),name))
    def finish(self,name,owner,record):
        # Preserve the measured terminal duration, not the current lease state.
        record=dict(record)
        duration=record.get("work_seconds")
        record["work_over_budget"]=duration>=LEASE_TTL if type(duration) in (int,float) else None
        # A terminal state and its last-research witness commit together.
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            body=json.loads(db.execute("SELECT body FROM stages WHERE name=?",(name,)).fetchone()[0])
            if body.get("owner")!=owner:raise ValueError("RUNTIME_LEASE_OWNER_MISMATCH")
            body.update(record)
            body["last_completed"]=dict(record)
            db.execute("UPDATE stages SET body=? WHERE name=?",(encoded(body),name))
            witness=dict(stage=name,observed_at_utc=record["completed_at_utc"],**record)
            db.execute("INSERT OR REPLACE INTO observations VALUES(?,?)",("last_research",encoded(witness)))

    def claim(self,name):
        if name not in STAGES:raise ValueError("RUNTIME_STAGE_UNKNOWN")
        fd=os.open(self.root/(name+".lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:os.close(fd);return None
            owner=uuid.uuid4().hex;now=int(self.clock())
            with closing(self.connect()) as db,db:
                db.execute("BEGIN IMMEDIATE")
                previous=json.loads(db.execute("SELECT body FROM stages WHERE name=?",(name,)).fetchone()[0])
                if previous.get("state")=="DEFERRED_BACKOFF" and now<previous.get("retry_at_utc",0):
                    db.commit();os.close(fd);return None
                if previous.get("state") in ("LEASED","RUNNING"):
                    # OS lock is free: previous process no longer owns it.
                    previous.update(state="DEFERRED_BACKOFF",reason="INTERRUPTED_LEASE_RECOVERY",
                                    retry_at_utc=now+120,completed_at_utc=now)
                    db.execute("UPDATE stages SET body=? WHERE name=?",(encoded(previous),name))
                    db.commit();os.close(fd);return None
                row=dict(state="LEASED",owner=owner,boot_id=self.boot,queued_at_utc=now,
                         heartbeat_at_utc=now,lease_until_utc=now+LEASE_TTL,reason="WAITING_EXECUTOR",
                         previous_completed_at_utc=previous.get("completed_at_utc"),
                         last_completed=previous.get("last_completed"))
                db.execute("UPDATE stages SET body=? WHERE name=?",(encoded(row),name))
            return fd,owner
        except BaseException:
            try:os.close(fd)
            except OSError:pass
            raise
    def heartbeat(self,name,owner):
        now=int(self.clock())
        self._update(name,owner,heartbeat_at_utc=now,lease_until_utc=now+LEASE_TTL)
    def _render_stages(self,rows):
        now=int(self.clock());out={}
        for name,raw in rows:
            r=json.loads(raw);r.pop("owner",None)
            r["current_boot"]=r.get("boot_id")==self.boot
            live=r.get("state") in ("LEASED","RUNNING")
            r["lease_overdue"]=live and now>r.get("lease_until_utc",0)
            started=r.get("started_at_utc")
            if live:
                r["work_over_budget"]=bool(started is not None and now-started>=LEASE_TTL)
            else:
                duration=r.get("work_seconds")
                r["work_over_budget"]=duration>=LEASE_TTL if type(duration) in (int,float) else None
            if live and started is not None:r["work_seconds"]=max(0,now-started)
            if live and started is None:r["queue_seconds"]=max(0,now-r.get("queued_at_utc",now))
            out[name]=r
        return out

    def snapshot(self):
        with closing(self.connect()) as db:
            rows=db.execute("SELECT name,body FROM stages ORDER BY name").fetchall()
        return self._render_stages(rows)

    def status_snapshot(self):
        # All stage rows and their terminal witnesses share one read snapshot.
        with closing(self.connect()) as db,db:
            db.execute("BEGIN")
            stages=db.execute("SELECT name,body FROM stages ORDER BY name").fetchall()
            observations=db.execute("SELECT kind,body FROM observations").fetchall()
        return self._render_stages(stages),{k:json.loads(v) for k,v in observations}

    def observe(self,kind,value):
        if kind not in ("last_analysis","last_research"):raise ValueError("RUNTIME_OBSERVATION_KIND")
        body=encoded(value)
        if len(body)>128*1024:raise ValueError("RUNTIME_OBSERVATION_LIMIT")
        with closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO observations VALUES(?,?)",(kind,body))
    def observation(self,kind):
        with closing(self.connect()) as db:
            row=db.execute("SELECT body FROM observations WHERE kind=?",(kind,)).fetchone()
        return json.loads(row[0]) if row else None
    def checkpoint(self,name,value):
        body=encoded(value)
        if len(body)>32*1024*1024:raise ValueError("RUNTIME_CHECKPOINT_LIMIT")
        checksum=hashlib.sha256(body.encode()).hexdigest()
        with closing(self.connect()) as db,db:
            db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)",(name,body,checksum))
        return checksum
    def load_checkpoint(self,name):
        with closing(self.connect()) as db:
            row=db.execute("SELECT body,sha FROM checkpoints WHERE name=?",(name,)).fetchone()
        if not row:return None
        if len(row[0])>32*1024*1024 or hashlib.sha256(row[0].encode()).hexdigest()!=row[1]:
            raise ValueError("RUNTIME_CHECKPOINT_PIN")
        return json.loads(row[0])
    async def run(self,name,call,*,asynchronous=False,offload=asyncio.to_thread,reporter=None):
        async def execute():
            # Claim belongs to the shielded task too. A cancelled waiter must
            # not strand an asynchronously acquired OS lock.
            lease=await metadata_call(self.claim,name)
            if lease is None:return dict(status="DEFERRED_BACKOFF",reason="LEASE_HELD_OR_BACKOFF")
            fd,owner=lease
            queued=time.monotonic();started=None
            stop=asyncio.Event()
            heartbeat_errors=[]
            async def beats():
                while not stop.is_set():
                    try:await asyncio.wait_for(stop.wait(),timeout=HEARTBEAT_SECONDS)
                    except asyncio.TimeoutError:
                        try:await metadata_call(self.heartbeat,name,owner)
                        except Exception as exc:
                            # Ownership remains with the running job. A heartbeat
                            # error is observable, never a license to start again.
                            heartbeat_errors.append(type(exc).__name__)
                            if len(heartbeat_errors)>1:del heartbeat_errors[:-1]
            def start():
                nonlocal started
                started=time.monotonic()
                now=int(self.clock())
                self._update(name,owner,state="RUNNING",started_at_utc=now,reason="EXECUTING",
                             queue_seconds=round(started-queued,3))
            def sync():
                start()
                return call()
            async def drain_heartbeat():
                stop.set()
                await beat
            beat=asyncio.create_task(beats())
            try:
                if asynchronous:
                    await metadata_call(start);result=await call()
                else:result=await offload(sync)
                actual=reporter() if reporter else result
                m=metrics(actual)
                now=int(self.clock())
                deferred=m["reason"] in (
                    "RATE_LIMITED_429","CHECKPOINT_CONTINUATION","WAITING_UPSTREAM","WAITING_RETRY_WINDOW",
                    "WAITING_PREMATCH_WINDOW","P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED","P0_AUTO_SOURCE_FALLBACK",
                    "P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE","P0_AUTO_HISTORY_INCOMPLETE","P0_AUTO_SOURCE_HTTP_401",
                    "P0_AUTO_SOURCE_HTTP_403","ARCHIVE_TIMEOUT","ARCHIVE_UNAVAILABLE","INSUFFICIENT_NATIVE_HISTORY",
                    "SLOT_CHANGED") or m["report_status"] in ("ABSTAIN","DEFERRED_BACKOFF")
                delay=300 if m["reason"]=="RATE_LIMITED_429" else 0 if m["reason"]=="CHECKPOINT_CONTINUATION" else 120
                retry=now+delay
                if isinstance(actual,dict):
                    upstream=[actual.get("next_attempt_utc")]
                    upstream.extend(f.get("next_attempt_utc") for f in
                        (actual.get(k) for k in ("source_failure","index_failure","alternate_index_failure"))
                        if isinstance(f,dict))
                    retry=max([retry]+[v for v in upstream if type(v) is int and v>=now])
                state="DEFERRED_BACKOFF" if deferred else "COMMITTED"
                record=dict(state=state,completed_at_utc=now,work_seconds=round(time.monotonic()-started,3) if started is not None else None,**m)
                if deferred:record["retry_at_utc"]=retry
                await drain_heartbeat()
                if heartbeat_errors:record["heartbeat_error_type"]=heartbeat_errors[-1]
                await metadata_call(self.finish,name,owner,record)
                return result
            except Exception as exc:
                await drain_heartbeat()
                record=dict(state="DEFERRED_BACKOFF",reason="STAGE_EXECUTION_FAILED",
                            error_type=type(exc).__name__,completed_at_utc=int(self.clock()),retry_at_utc=int(self.clock())+120,
                            work_seconds=round(time.monotonic()-started,3) if started is not None else None)
                if heartbeat_errors:record["heartbeat_error_type"]=heartbeat_errors[-1]
                await metadata_call(self.finish,name,owner,record)
                raise
            finally:
                # Never cancel a heartbeat whose executor write may still be
                # running. Drain it before the lock is released, even on failure.
                try:await drain_heartbeat()
                finally:os.close(fd)
        task=asyncio.create_task(execute())
        try:return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled await is not proof that a worker thread stopped.
            # Drain the owned job before freeing its lease, rather than retry it.
            await asyncio.shield(task)
            raise


    async def periodic(self,name,call,**kwargs):
        """Keep periodic scheduler alive on metadata errors without bypassing its lease.

        No emergency work dispatch, no synthetic success, no shortened source
        cooldown. The existing outer poll interval remains in effect.
        """
        try:
            value=await self.run(name,call,**kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            event=dict(status="OPERATIONAL_STAGE_ERROR",error_type=type(exc).__name__,
                       observed_at_utc=int(self.clock()))
            self.scheduler_errors[name]=event
            logging.getLogger(__name__).warning("Runtime periodic stage %s: %s",name,type(exc).__name__)
            return event
        if not (isinstance(value,dict) and value.get("status")=="DEFERRED_BACKOFF"
                and value.get("reason")=="LEASE_HELD_OR_BACKOFF"):
            self.scheduler_errors.pop(name,None)
        return value
