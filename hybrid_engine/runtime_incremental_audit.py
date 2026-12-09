"""Isolated, resumable acceleration of the *unchanged* frozen NBA audit.

Only for an admitted offline snapshot copy. The scoped adapter is installed
inside a dedicated CLI process, never a running bot or a scientific plan.
All original row/receipt/label/conflict checks still execute. Successful
source audit + input profile pairs are memoized under exact snapshot,
cutoff, ledger and implementation identities. Deterministic scientific refusals
are separately cached as failures, never as verified records. No partial report is usable.
"""
import argparse
from collections import OrderedDict, Counter
from contextlib import closing, ExitStack
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import archive_audit, prediction_audit, forecast_error_review
from hybrid_engine.data import local_path
from hybrid_engine.runtime_v3_profile import validate
from hybrid_engine.snapshot_input_batches import exclusive

MAX_ASSET=4*1024**2
CACHE_BYTES=16*1024**2
CACHE_ITEMS=96
MAX_ROW=4*1024**2
MAX_ROWS=4096
MAX_JOURNAL_BYTES=128*1024**2
RESERVE=128*1024**2
SLICE_SECONDS=100
HEX=re.compile(r"[0-9a-f]{64}")


class Deferred(BaseException):
    """Not a row-level scientific failure: leave the original report incomplete."""


class IntegrityRefused(BaseException):
    """Never swallowed by the original audit's per-row Exception handler."""


def file_stamp(path):
    if path.resolve()!=path:raise IntegrityRefused("AUDIT_COPY_SYMLINK")
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode):raise IntegrityRefused("AUDIT_COPY_NOT_REGULAR")
    return s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_ino,s.st_dev


def ledger_pin(path):
    for suffix in ("-wal","-journal"):
        side=Path(str(path)+suffix)
        if side.is_symlink() or (side.exists() and side.stat().st_size):
            raise IntegrityRefused("AUDIT_COPY_SQLITE_ACTIVE_SIDECAR")
    return archive_audit.file_sha(path)


class PinnedAssets:
    """Manifest raw SHA + original canonical SHA, bounded invocation-local LRU."""
    def __init__(self,root,pins,*,repeated=None):
        self.root=local_path(root);self.pins=pins;self.repeated=repeated
        self.verified={};self.cache=OrderedDict();self.bytes=0
        self.stats=dict(logical_reads=0,physical_reads=0,physical_bytes=0,
                        parsed_cache_hits=0,canonical_decodes=0,raw_pin_reuses=0,
                        max_cached_raw_bytes=0,evictions=0)
    def binding(self,ref):
        name=ref["file"];pin=ref["sha256"]
        if not isinstance(name,str) or Path(name).name!=name or not isinstance(pin,str) or not HEX.fullmatch(pin):
            raise ValueError("AUDIT_ASSET_PATH")
        expected=self.pins.get("live-nba/assets/"+name)
        if not isinstance(expected,dict) or type(expected.get("size")) is not int or not isinstance(expected.get("sha256"),str) or not HEX.fullmatch(expected["sha256"]):
            raise IntegrityRefused("AUDIT_ASSET_NOT_IN_FROZEN_MANIFEST")
        if not 0<=expected["size"]<=MAX_ASSET:raise ValueError("AUDIT_ASSET_BUDGET")
        return self.root/name,expected,(name,pin)
    def raw(self,path,expected):
        before=file_stamp(path)
        if before[0]!=expected["size"]:raise IntegrityRefused("AUDIT_ASSET_RAW_SIZE")
        with path.open("rb") as f:body=f.read(MAX_ASSET+1)
        self.stats["physical_reads"]+=1;self.stats["physical_bytes"]+=len(body)
        if len(body)!=expected["size"] or hashlib.sha256(body).hexdigest()!=expected["sha256"] or file_stamp(path)!=before:
            raise IntegrityRefused("AUDIT_ASSET_RAW_PIN")
        self.verified[path.name]=before
        return body
    def verify(self,ref):
        path,expected,key=self.binding(ref)
        if path.name in self.verified:
            if file_stamp(path)!=self.verified[path.name]:raise IntegrityRefused("AUDIT_ASSET_CHANGED")
            self.stats["raw_pin_reuses"]+=1
        else:self.raw(path,expected)
    def read(self,ref):
        self.stats["logical_reads"]+=1
        path,expected,key=self.binding(ref)
        if key in self.cache:
            self.verify(ref);value,size=self.cache.pop(key);self.cache[key]=(value,size)
            self.stats["parsed_cache_hits"]+=1
            return deepcopy(value)
        body=self.raw(path,expected)
        # Identical canonical hashing rule to the original Assets.read.
        value=json.loads(body.decode("utf-8"))
        self.stats["canonical_decodes"]+=1
        if digest(value)!=key[1]:raise ValueError("AUDIT_ASSET_PIN")
        size=len(body)
        if size<=CACHE_BYTES and (self.repeated is None or key in self.repeated):
            while self.cache and (self.bytes+size>CACHE_BYTES or len(self.cache)>=CACHE_ITEMS):
                _,(_,old)=self.cache.popitem(last=False);self.bytes-=old;self.stats["evictions"]+=1
            self.cache[key]=(deepcopy(value),size);self.bytes+=size
            self.stats["max_cached_raw_bytes"]=max(self.stats["max_cached_raw_bytes"],self.bytes)
        return value
    def assert_stable(self):
        for name,stamp in self.verified.items():
            if file_stamp(self.root/name)!=stamp:raise IntegrityRefused("AUDIT_ASSET_CHANGED_DURING_RUN")


def dependencies(snapshot):
    refs=[snapshot["input_asset"],snapshot["prepared_asset"],*snapshot["source_assets"]]
    return sorted({(r["file"],r["sha256"]) for r in refs})


def repeated_references(dbpath):
    """Bounded read-only cache admission hint; never used as audit evidence."""
    counts=Counter();size=0
    with closing(sqlite3.connect(dbpath.as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
        db.execute("PRAGMA query_only=ON");db.execute("BEGIN")
        for index,(raw,) in enumerate(db.execute("SELECT payload FROM live_analysis_snapshots WHERE league='NBA' ORDER BY fixture_id,model_digest LIMIT ?",(MAX_ROWS+1,))):
            size+=len(raw.encode())
            if index>=MAX_ROWS or size>16*1024**2:raise IntegrityRefused("AUDIT_CACHE_HINT_BUDGET")
            try:
                p=json.loads(raw)
                # Same input read twice, prepared read three times by the
                # unmodified source/profile/calibration trace functions.
                refs=[p["input_asset"]]*2+[p["prepared_asset"]]*3+p["source_assets"]
                for r in refs:
                    name,pin=r["file"],r["sha256"]
                    if isinstance(name,str) and isinstance(pin,str):counts[(name,pin)]+=1
            except (ValueError,KeyError,TypeError):continue
    return {key for key,count in counts.items() if count>1}


def deterministic_reason(reason):
    return isinstance(reason,str) and re.fullmatch(r"(AUDIT_|ERROR_REVIEW_)[A-Z0-9_]{1,120}",reason) is not None


def verified_source(audit,key):
    return isinstance(audit,dict) and audit.get("snapshot_sha256")==key and audit.get("status")=="VERIFIED_WITH_LIMITATIONS" and audit.get("frozen_history_features_reconstructed") is True and audit.get("replay_only") is False


class RowCache:
    def __init__(self,path,scope):
        self.path=path;self.scope=digest(scope);self.scope_body=scope
        if path.is_symlink():raise IntegrityRefused("AUDIT_CACHE_SYMLINK")
        if path.exists() and path.stat().st_size>MAX_JOURNAL_BYTES:raise IntegrityRefused("AUDIT_CACHE_BUDGET")
        with closing(self.connect()) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS scope(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL,sha TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS rows(key TEXT PRIMARY KEY,body TEXT NOT NULL,sha TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO scope VALUES(1,?,?)",(json.dumps(scope,sort_keys=True),self.scope))
            row=db.execute("SELECT body,sha FROM scope WHERE id=1").fetchone()
            if row[1]!=self.scope or digest(json.loads(row[0]))!=self.scope:
                raise IntegrityRefused("AUDIT_CACHE_SCOPE_MISMATCH")
    def connect(self):
        db=sqlite3.connect(self.path,timeout=3)
        db.execute("PRAGMA synchronous=FULL")
        return db
    def count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM rows").fetchone()[0]
    def failure_count(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT count(*) FROM rows WHERE json_extract(body,'$.kind')='REFUSED'").fetchone()[0]
    def get(self,snapshot):
        key=digest(snapshot)
        with closing(self.connect()) as db:
            row=db.execute("SELECT body,sha FROM rows WHERE key=?",(key,)).fetchone()
        if row is None:return None
        if len(row[0].encode())>MAX_ROW:raise IntegrityRefused("AUDIT_CHECKPOINT_SIZE")
        body=json.loads(row[0])
        if (digest(body)!=row[1] or body["scope"]!=self.scope or body["snapshot_sha256"]!=key
            or body["dependencies"]!=[list(x) for x in dependencies(snapshot)]):
            raise IntegrityRefused("AUDIT_CHECKPOINT_PIN")
        if body.get("kind")=="REFUSED":
            if (body.get("phase") not in ("audit","profile") or not deterministic_reason(body.get("reason"))
                or body.get("error_type")!="ValueError"
                or (body["phase"]=="profile" and not verified_source(body.get("audit"),key))
                or (body["phase"]=="audit" and body.get("audit") is not None)):
                raise IntegrityRefused("AUDIT_FAILURE_CHECKPOINT_PIN")
        elif (body.get("kind")!="VERIFIED_PAIR" or not verified_source(body.get("audit"),key)
            or body["profile"]["snapshot_sha256"]!=key):
            raise IntegrityRefused("AUDIT_CHECKPOINT_PIN")
        return body
    def put(self,snapshot,audit,profile):
        key=digest(snapshot)
        if not verified_source(audit,key) or profile.get("snapshot_sha256")!=key:
            raise IntegrityRefused("AUDIT_CHECKPOINT_INCOMPLETE")
        self._put(key,dict(kind="VERIFIED_PAIR",scope=self.scope,snapshot_sha256=key,dependencies=dependencies(snapshot),audit=audit,profile=profile))
    def put_failure(self,snapshot,phase,exc,audit=None):
        key=digest(snapshot)
        if type(exc) is not ValueError or not deterministic_reason(str(exc)) or phase not in ("audit","profile"):
            raise IntegrityRefused("AUDIT_NONDETERMINISTIC_FAILURE")
        if phase=="profile" and not verified_source(audit,key):raise IntegrityRefused("AUDIT_FAILURE_CHECKPOINT_BINDING")
        self._put(key,dict(kind="REFUSED",scope=self.scope,snapshot_sha256=key,dependencies=dependencies(snapshot),
                           phase=phase,error_type="ValueError",reason=str(exc),audit=audit))
    def _put(self,key,body):
        text=json.dumps(body,sort_keys=True,allow_nan=False)
        if len(text.encode())>MAX_ROW:raise IntegrityRefused("AUDIT_CHECKPOINT_SIZE")
        if self.path.stat().st_size>MAX_JOURNAL_BYTES-len(text.encode())-65536:
            raise IntegrityRefused("AUDIT_CACHE_BUDGET")
        fs=os.statvfs(self.path.parent)
        if fs.f_bavail*fs.f_frsize<RESERVE+len(text.encode())+65536:
            raise IntegrityRefused("AUDIT_CACHE_PHYSICAL_RESERVE")
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM rows").fetchone()[0]>=MAX_ROWS:
                raise IntegrityRefused("AUDIT_CACHE_ROW_LIMIT")
            db.execute("INSERT INTO rows VALUES(?,?,?)",(key,text,digest(body)))


class Session:
    def __init__(self,assets,cache,*,emit,slice_seconds=SLICE_SECONDS,max_new_rows=0):
        self.assets=assets;self.cache=cache;self.emit=emit
        self.slice_seconds=slice_seconds;self.max_new_rows=max_new_rows
        self.started=time.monotonic();self.last_progress=self.started
        self.new_attempts=0;self.reused=0;self.saved=0;self.seen=0;self.pending=None
        self.reused_refusals=0;self.saved_refusals=0;self.noncacheable_failures=0
        self.original_audit=prediction_audit.audit_snapshot
        self.original_profile=forecast_error_review.input_profile
    def reader(self,directory):
        if local_path(directory)!=self.assets.root:raise IntegrityRefused("AUDIT_ASSET_ROOT_CHANGED")
        return self.assets
    def progress(self):
        if self.seen%16==0 or time.monotonic()-self.last_progress>=15:
            self.emit(dict(status="INCREMENTAL_AUDIT_PROGRESS",seen=self.seen,new_attempts=self.new_attempts,
                           reused=self.reused,committed_rows=self.cache.count(),refused_rows=self.cache.failure_count(),elapsed_seconds=round(time.monotonic()-self.started,3)))
            self.last_progress=time.monotonic()
    def audit(self,snapshot,directory,*,replay=False):
        if replay:raise IntegrityRefused("AUDIT_REPLAY_NOT_IN_ACCELERATOR")
        self.reader(directory);self.pending=None
        try:cached=self.cache.get(snapshot)
        except (sqlite3.Error,OSError,ValueError,KeyError,TypeError) as exc:
            raise IntegrityRefused("AUDIT_CHECKPOINT_READ_FAILED") from exc
        if cached is not None:
            # Rehash raw bytes once per invocation, including warm checkpoints.
            for name,pin in cached["dependencies"]:self.assets.verify(dict(file=name,sha256=pin))
            self.reused+=1;self.seen+=1
            if cached["kind"]=="REFUSED":
                self.reused_refusals+=1;self.progress()
                if cached["phase"]=="audit":raise ValueError(cached["reason"])
            self.pending=(cached["snapshot_sha256"],cached)
            self.progress()
            return deepcopy(cached["audit"])
        if self.new_attempts and ((self.max_new_rows and self.new_attempts>=self.max_new_rows)
                or time.monotonic()-self.started>=self.slice_seconds):
            raise Deferred("AUDIT_SLICE_BUDGET")
        self.new_attempts+=1;self.seen+=1
        try:audit=self.original_audit(snapshot,directory,replay=False)
        except Exception as exc:
            self.save_failure(snapshot,"audit",exc)
            self.progress()
            raise
        self.progress()
        return audit
    def save_failure(self,snapshot,phase,exc,audit=None):
        if type(exc) is not ValueError or not deterministic_reason(str(exc)):
            self.noncacheable_failures+=1;return
        # A negative result is reusable only when *all* declared source
        # bytes still match this exact admitted copy.
        for name,pin in dependencies(snapshot):self.assets.verify(dict(file=name,sha256=pin))
        try:self.cache.put_failure(snapshot,phase,exc,audit)
        except (sqlite3.Error,OSError,ValueError) as err:raise IntegrityRefused("AUDIT_CHECKPOINT_WRITE_FAILED") from err
        self.saved_refusals+=1
    def profile(self,snapshot,directory,*,source_audit=None):
        self.reader(directory);key=digest(snapshot)
        if self.pending is not None:
            saved_key,body=self.pending;self.pending=None
            if saved_key!=key or source_audit!=body["audit"]:raise IntegrityRefused("AUDIT_PROFILE_CHECKPOINT_BINDING")
            if body["kind"]=="REFUSED":raise ValueError(body["reason"])
            return deepcopy(body["profile"])
        try:profile=self.original_profile(snapshot,directory,source_audit=source_audit)
        except Exception as exc:
            self.save_failure(snapshot,"profile",exc,source_audit)
            raise
        # Only commit complete successful pairs. Original audit_ledger still
        # reads the prepared artifact and validates index/receipt/label fields.
        if source_audit is not None:
            for name,pin in dependencies(snapshot):self.assets.verify(dict(file=name,sha256=pin))
            try:self.cache.put(snapshot,source_audit,profile)
            except (sqlite3.Error,OSError,ValueError) as exc:raise IntegrityRefused("AUDIT_CHECKPOINT_WRITE_FAILED") from exc
            self.saved+=1
        return profile
    def run(self,db):
        # Global function patches are permitted only from the dedicated CLI's
        # main thread. Background-thread invocation inside a bot process is
        # refused; unrelated library threads do not falsely reject the CLI.
        if threading.current_thread() is not threading.main_thread():
            raise IntegrityRefused('AUDIT_DEDICATED_PROCESS_REQUIRED')
        # The three original functions and scientific code pins stay unchanged.
        with ExitStack() as stack:
            stack.enter_context(patch.object(prediction_audit,"Assets",self.reader))
            stack.enter_context(patch.object(forecast_error_review,"Assets",self.reader))
            stack.enter_context(patch.object(prediction_audit,"audit_snapshot",self.audit))
            stack.enter_context(patch.object(forecast_error_review,"input_profile",self.profile))
            try:return archive_audit.audit_ledger(db,assets_directory=self.assets.root)
            finally:self.assets.assert_stable()


def environment_identity():
    import importlib.metadata
    root=Path(__file__).resolve().parents[1]
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=root,stderr=subprocess.DEVNULL,timeout=15)
    release=git("rev-parse","HEAD").decode().strip()
    if not re.fullmatch("[0-9a-f]{40}",release):raise ValueError("AUDIT_RELEASE_SHA")
    if git("status","--porcelain","--untracked-files=normal").strip():
        raise ValueError("AUDIT_CLEAN_CHECKOUT_REQUIRED")
    return dict(release_sha=release,python=sys.version,numpy=importlib.metadata.version("numpy"),
                scipy=importlib.metadata.version("scipy"),adapter_sha256=archive_audit.file_sha(Path(__file__)),
                audit_sha256=archive_audit.file_sha(Path(archive_audit.__file__)),
                source_audit_sha256=archive_audit.file_sha(Path(prediction_audit.__file__)),
                input_profile_sha256=archive_audit.file_sha(Path(forecast_error_review.__file__)))


def run(root,expected,out,environment,*,emit,slice_seconds=SLICE_SECONDS,max_new_rows=0):
    if not isinstance(slice_seconds,(float,int)) or not math.isfinite(slice_seconds) or not 1<=slice_seconds<=120:
        raise ValueError("AUDIT_SLICE_SECONDS")
    if type(max_new_rows) is not int or not 0<=max_new_rows<=MAX_ROWS:raise ValueError("AUDIT_SLICE_ROWS")
    root=local_path(root);out=local_path(out)
    if out.parent!=root.parent or not out.name.startswith("audit-") or out==root:
        raise ValueError("AUDIT_OUTPUT_MUST_BE_SNAPSHOT_SIBLING")
    data,db,old,snap=validate(root,expected)
    cutoff=old["runtime"]["stages"]["issue90"]["started_at_utc"]
    if type(cutoff) is not int or not 0<cutoff<=int(time.time()) or snap["sqlite"]["backup_completed_at_utc"]>cutoff:
        raise ValueError("AUDIT_FROZEN_CUTOFF")
    before=ledger_pin(db);stamp=file_stamp(db)
    if before!=snap["sqlite"]["sha256"]:raise IntegrityRefused("AUDIT_LEDGER_ORIGINAL_PIN")
    out.mkdir(mode=0o700,exist_ok=True)
    scope=dict(snapshot_sha256=expected,cutoff_utc=cutoff,ledger_sha256=before,implementation=environment,
               assets_root=str(data/"live-nba/assets"),semantics="FULL_FROZEN_LEDGER_NOT_LIVE_ASOF_FILTER")
    start=time.monotonic()
    with exclusive(out/"audit.lock"):
        assets=PinnedAssets(data/"live-nba/assets",snap["inputs"]["original_file_pins"],repeated=repeated_references(db))
        cache=RowCache(out/"audit-cache.sqlite",scope)
        initial=cache.count()
        session=Session(assets,cache,emit=emit,slice_seconds=slice_seconds,max_new_rows=max_new_rows)
        try:report=session.run(db)
        except Deferred:report=None
        if ledger_pin(db)!=before or file_stamp(db)!=stamp:raise IntegrityRefused("AUDIT_LEDGER_CHANGED")
        result=dict(status="INCREMENTAL_AUDIT_DEFERRED" if report is None else "INCREMENTAL_AUDIT_COMPLETE",
            scope="ISOLATED_FROZEN_COPY_NO_V3_PUBLICATION",snapshot_sha256=expected,cutoff_utc=cutoff,
            release_sha=environment["release_sha"],checkpoint_scope_sha256=cache.scope,
            committed_before=initial,committed_rows=cache.count(),new_attempts=session.new_attempts,
            checkpoint_refused_rows=cache.failure_count(),checkpoint_verified_pairs=cache.count()-cache.failure_count(),
            reused_rows=session.reused,reused_refusals=session.reused_refusals,noncacheable_failures=session.noncacheable_failures,
            seen_rows=session.seen,asset_stats=assets.stats,
            seconds=round(time.monotonic()-start,3),ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,
            production_changed=False,provider_queries=0,actual_telegram_delivery_verified=False)
        if report is None and cache.count()==initial:
            result["reason"]="NO_NEW_CHECKPOINT_PROGRESS"
        if report is not None:
            if not report["database_bytes_unchanged"] or report["database_sha256_after"]!=before:
                raise IntegrityRefused("AUDIT_LEDGER_REPORT_PIN")
            result.update(snapshots_examined=report["snapshots_examined"],rows_with_findings=sum(bool(r["findings"]) for r in report["rows"]),
                          verified_native_rows=sum((r.get("source_audit") or {}).get("status")=="VERIFIED_WITH_LIMITATIONS" and not r["findings"] for r in report["rows"]),
                          performance_status=report["performance_status"])
            # Ignore only observation timestamps in parity hash, never findings or values.
            normalized=deepcopy(report);normalized.pop("observed_at_utc",None)
            for row in normalized["rows"]:
                if "source_audit" in row:row["source_audit"].pop("audit_at_utc",None)
            result["semantic_sha256"]=digest(normalized)
            target=out/("audit-report-"+digest(report)+".json")
            body=json.dumps(report,sort_keys=True,allow_nan=False).encode()
            from hybrid_engine.p0_segment_storage import _insert_bytes
            if not target.exists():_insert_bytes(target,body,out)
            elif target.read_bytes()!=body:raise IntegrityRefused("AUDIT_REPORT_PIN")
            result["report_file"]=target.name
        return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True);p.add_argument("--snapshot-sha",required=True);p.add_argument("--output",required=True)
    p.add_argument("--slice-seconds",type=float,default=SLICE_SECONDS);p.add_argument("--max-new-rows",type=int,default=0)
    a=p.parse_args()
    def emit(r):print(json.dumps(r,sort_keys=True),flush=True)
    try:
        env=environment_identity()
        def deny(event,args):
            if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr",
                         "socket.sendto","subprocess.Popen","os.system","os.posix_spawn","os.exec"):
                raise PermissionError("AUDIT_NETWORK_OR_CHILD_FORBIDDEN")
        sys.addaudithook(deny)
        result=run(a.snapshot,a.snapshot_sha,a.output,env,emit=emit,slice_seconds=a.slice_seconds,max_new_rows=a.max_new_rows)
        emit(result);return 75 if result["status"]=="INCREMENTAL_AUDIT_DEFERRED" else 0
    except (IntegrityRefused,ValueError,OSError,KeyError,TypeError,sqlite3.Error) as exc:
        emit(dict(status="INCREMENTAL_AUDIT_REFUSED",reason=str(exc) if isinstance(exc,IntegrityRefused) else type(exc).__name__,
                  production_changed=False,provider_queries=0))
        return 2


if __name__=="__main__":raise SystemExit(main())
