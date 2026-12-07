"""Cursor-based audit of a private admitted copy; no live integration.

Metadata-fast reuse is conditional on previously verified bytes and unchanged
size, mtime, ctime, inode and device. It is NOT a cryptographic re-read of the
current bytes. --strict-rehash rechecks the original bytes each invocation.
All scientific checks run unchanged for new rows.
"""
import argparse
from contextlib import closing, ExitStack
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
import zlib
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import archive_audit, prediction_audit, forecast_error_review
from hybrid_engine import runtime_audit_plan as plan_module
from hybrid_engine import runtime_v3_profile as profile
from hybrid_engine.runtime_incremental_audit import (
    PinnedAssets, IntegrityRefused, Deferred, dependencies, deterministic_reason,
    file_stamp, ledger_pin, environment_identity, repeated_references, verified_source)
from hybrid_engine.snapshot_input_batches import exclusive
from hybrid_engine.data import local_path
from hybrid_engine.p0_segment_storage import _insert_bytes

MAX_DB=128*1024**2
MAX_PLAN=32*1024**2
MAX_RESULT=4*1024**2
MAX_REPORT=32*1024**2
MAX_SHARED=32*1024**2
RESERVE=128*1024**2
MAX_ASSET=4*1024**2

def encoded(v):return json.dumps(v,sort_keys=True,allow_nan=False,separators=(",",":"))

def semantic(report):
    r=deepcopy(report);r.pop("observed_at_utc",None)
    for row in r["rows"]:
        if "source_audit" in row:row["source_audit"].pop("audit_at_utc",None)
    return digest(r)

def check_room(path,extra):
    if path.stat().st_size+extra+65536>MAX_DB:raise IntegrityRefused("CURSOR_DB_BUDGET")
    fs=os.statvfs(path.parent)
    if fs.f_bavail*fs.f_frsize<RESERVE+extra+65536:raise IntegrityRefused("CURSOR_DISK_RESERVE")

class Journal:
    def __init__(self,path,scope,make_plan):
        self.path=path;self.scope=digest(scope)
        if path.is_symlink():raise IntegrityRefused("CURSOR_JOURNAL_SYMLINK")
        self.db=sqlite3.connect(path,timeout=3)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            with self.db:
                self.db.execute("CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT,sha TEXT)")
                self.db.execute("CREATE TABLE IF NOT EXISTS plan(seq INTEGER PRIMARY KEY,body TEXT NOT NULL,sha TEXT NOT NULL)")
                self.db.execute("CREATE TABLE IF NOT EXISTS result(seq INTEGER PRIMARY KEY,body TEXT NOT NULL,sha TEXT NOT NULL)")
                self.db.execute("CREATE TABLE IF NOT EXISTS assets(name TEXT PRIMARY KEY,body TEXT NOT NULL,sha TEXT NOT NULL)")
                self.db.execute("CREATE TABLE IF NOT EXISTS shared(name TEXT PRIMARY KEY,raw BLOB NOT NULL)")
                row=self.db.execute("SELECT body,sha FROM state WHERE id=1").fetchone()
                if row is None:
                    p=make_plan();jobs=p.pop("jobs");rows=p.pop("rows")
                    jobmap=dict(jobs)
                    items=[dict(row=row,snapshot=jobmap.get(i)) for i,row in enumerate(rows)]
                    total=sum(len(encoded(item).encode()) for item in items)
                    if total>MAX_PLAN or len(items)>4096:raise IntegrityRefused("CURSOR_PLAN_BUDGET")
                    check_room(path,total)
                    self.state=dict(scope=self.scope,header=p,count=len(items),cursor=0,chain=digest([]),
                                    plan_chain=digest([digest(x) for x in items]),ema_row_sec=None,shared_bytes=0,
                                    asset_count=0,asset_chain=digest([]))
                    self.db.executemany("INSERT INTO plan VALUES(?,?,?)",[(i,encoded(x),digest(x)) for i,x in enumerate(items)])
                    self.save()
                else:
                    self.state=json.loads(row[0])
                    if digest(self.state)!=row[1] or self.state["scope"]!=self.scope:
                        raise IntegrityRefused("CURSOR_SCOPE_PIN")
            self.validate_prefix()
        except BaseException:
            self.db.close();raise
    def save(self):
        self.db.execute("INSERT OR REPLACE INTO state VALUES(1,?,?)",(encoded(self.state),digest(self.state)))
    def validate_prefix(self):
        s=self.state
        if not 0<=s["cursor"]<=s["count"]<=4096:raise IntegrityRefused("CURSOR_RANGE")
        n,lo,hi=self.db.execute("SELECT count(*),min(seq),max(seq) FROM result").fetchone()
        if n!=s["cursor"] or (n and (lo!=0 or hi!=n-1)):raise IntegrityRefused("CURSOR_RESULT_GAP")
        n,lo,hi=self.db.execute("SELECT count(*),min(seq),max(seq) FROM plan").fetchone()
        if n!=s["count"] or (n and (lo!=0 or hi!=n-1)):raise IntegrityRefused("CURSOR_PLAN_GAP")
        # Bind the plan to a frozen ledger once; index digest checks are cheap
        # relative to scientific work. No asset bytes are read here.
        pins=[v[0] for v in self.db.execute("SELECT sha FROM plan ORDER BY seq")]
        if digest(pins)!=s["plan_chain"]:raise IntegrityRefused("CURSOR_PLAN_PIN")
        chain=digest([])
        for seq,pin in self.db.execute("SELECT seq,sha FROM result ORDER BY seq"):
            chain=digest([chain,seq,pin])
        if chain!=s["chain"]:raise IntegrityRefused("CURSOR_PREFIX_PIN")
        chain=digest([]);count=0
        for name,pin in self.db.execute("SELECT name,sha FROM assets ORDER BY rowid"):
            chain=digest([chain,name,pin]);count+=1
        if chain!=s["asset_chain"] or count!=s["asset_count"]:raise IntegrityRefused("CURSOR_ASSET_CHAIN_PIN")
        if self.db.execute("SELECT coalesce(sum(length(raw)),0) FROM shared").fetchone()[0]!=s["shared_bytes"]:
            raise IntegrityRefused("CURSOR_SHARED_SIZE_PIN")
    def item(self,seq):
        body,pin=self.db.execute("SELECT body,sha FROM plan WHERE seq=?",(seq,)).fetchone()
        v=json.loads(body)
        if digest(v)!=pin:raise IntegrityRefused("CURSOR_ITEM_PIN")
        return v
    def fingerprints(self):
        result={}
        for name,body,pin in self.db.execute("SELECT name,body,sha FROM assets"):
            v=json.loads(body)
            if digest(v)!=pin or v["name"]!=name:raise IntegrityRefused("CURSOR_ASSET_CHECKPOINT_PIN")
            result[name]=v
        return result
    def shared(self,name):
        row=self.db.execute("SELECT raw FROM shared WHERE name=?",(name,)).fetchone()
        return row[0] if row else None
    def commit(self,seq,row,refs,new_assets,shared,elapsed):
        if seq!=self.state["cursor"]:raise IntegrityRefused("CURSOR_OUT_OF_ORDER")
        entry=dict(seq=seq,row=row,dependencies=refs)
        body=encoded(entry);pin=digest(entry)
        if len(body.encode())>MAX_RESULT:raise IntegrityRefused("CURSOR_ROW_BUDGET")
        check_room(self.path,len(body.encode())+sum(len(encoded(v)) for v in new_assets.values())+sum(map(len,shared.values())))
        with self.db:
            for name,v in sorted(new_assets.items()):
                asset_pin=digest(v)
                self.db.execute("INSERT INTO assets VALUES(?,?,?)",(name,encoded(v),asset_pin))
                self.state["asset_count"]+=1
                self.state["asset_chain"]=digest([self.state["asset_chain"],name,asset_pin])
            for name,blob in shared.items():
                self.db.execute("INSERT INTO shared VALUES(?,?)",(name,blob))
                self.state["shared_bytes"]+=len(blob)
            self.db.execute("INSERT INTO result VALUES(?,?,?)",(seq,body,pin))
            self.state["cursor"]=seq+1
            self.state["chain"]=digest([self.state["chain"],seq,pin])
            prev=self.state["ema_row_sec"]
            self.state["ema_row_sec"]=elapsed if prev is None else .25*elapsed+.75*prev
            self.save()
    def rows(self):
        rows=[];chain=digest([])
        for seq,raw,pin in self.db.execute("SELECT seq,body,sha FROM result ORDER BY seq"):
            v=json.loads(raw)
            if seq!=len(rows) or v["seq"]!=seq or digest(v)!=pin:raise IntegrityRefused("CURSOR_RESULT_PIN")
            rows.append(v["row"]);chain=digest([chain,seq,pin])
        if len(rows)!=self.state["count"] or chain!=self.state["chain"]:raise IntegrityRefused("CURSOR_INCOMPLETE")
        return rows
    def final_report(self):
        info=self.state.get("final_report")
        if info is None:return None
        if self.state["cursor"]!=self.state["count"]:
            raise IntegrityRefused("CURSOR_FINAL_BEFORE_COMPLETE")
        name=info["file"]
        if name!="cursor-report-"+info["report_digest"]+".json":
            raise IntegrityRefused("CURSOR_FINAL_PATH")
        path=self.path.parent/name
        if path.is_symlink() or path.stat().st_size>MAX_REPORT:raise IntegrityRefused("CURSOR_FINAL_SIZE")
        raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=info["raw_sha256"]:
            raise IntegrityRefused("CURSOR_FINAL_REPORT_PIN")
        report=json.loads(raw)
        if report["snapshots_examined"]!=self.state["count"] or report["database_sha256_after"]!=self.state["header"]["before"]:
            raise IntegrityRefused("CURSOR_FINAL_REPORT_BINDING")
        return report,info
    def publish_report(self,report):
        if self.state["cursor"]!=self.state["count"] or self.state.get("final_report") is not None:
            raise IntegrityRefused("CURSOR_FINAL_STATE")
        body=encoded(report).encode()
        if len(body)>MAX_REPORT:raise IntegrityRefused("CURSOR_FINAL_SIZE")
        fs=os.statvfs(self.path.parent)
        if fs.f_bavail*fs.f_frsize<RESERVE+len(body):raise IntegrityRefused("CURSOR_REPORT_DISK_RESERVE")
        report_digest=digest(report)
        name="cursor-report-"+report_digest+".json"
        path=self.path.parent/name
        if not path.exists():_insert_bytes(path,body,self.path.parent)
        elif path.is_symlink() or path.read_bytes()!=body:raise IntegrityRefused("CURSOR_REPORT_PIN")
        info=dict(file=name,report_digest=report_digest,raw_sha256=hashlib.sha256(body).hexdigest(),
                  semantic_sha256=semantic(report))
        with self.db:
            self.state["final_report"]=info;self.save()
        return info
    def close(self):self.db.close()

class DurableAssets(PinnedAssets):
    def __init__(self,root,pins,journal,*,repeated,strict=False):
        super().__init__(root,pins,repeated=repeated)
        self.journal=journal;self.records=journal.fingerprints();self.pending={};self.pending_shared={}
        self.stats.update(metadata_checks=0,persistent_digest_hits=0,persistent_blob_hits=0,shared_bytes=journal.state["shared_bytes"])
        self.strict=strict
        st=self.root.lstat()
        if not stat.S_ISDIR(st.st_mode):raise IntegrityRefused("CURSOR_ASSET_ROOT")
        self.root_identity=(st.st_dev,st.st_ino)
        # Seed verified fingerprints from the sealed journal. Check metadata
        # for every distinct dependency before report publication; newly
        # consumed old assets are also checked at point of use.
        for name,v in self.records.items():
            expected=self.pins.get("live-nba/assets/"+name)
            if Path(name).name!=name or expected!=v["raw_pin"]:raise IntegrityRefused("CURSOR_ASSET_MANIFEST_PIN")
            path=self.root/name
            if strict:
                if tuple(v["stamp"])!=file_stamp(path):raise IntegrityRefused("CURSOR_ASSET_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")
                super().raw(path,expected)
            else:self.verified[name]=tuple(v["stamp"])
    def raw(self,path,expected):
        name=path.name
        if name in self.records or name in self.pending:
            v=self.records.get(name) or self.pending[name]
            if v["raw_pin"]!=expected or tuple(v["stamp"])!=file_stamp(path):
                raise IntegrityRefused("CURSOR_ASSET_CHANGED")
            blob=self.pending_shared.get(name)
            if blob is None:blob=self.journal.shared(name)
            if blob is not None:
                # Bounded decompression, verify against the original raw hash.
                d=zlib.decompressobj();body=d.decompress(blob,MAX_ASSET+1)
                if not d.eof or d.unused_data or len(body)!=expected["size"] or hashlib.sha256(body).hexdigest()!=expected["sha256"]:
                    raise IntegrityRefused("CURSOR_SHARED_BLOB_PIN")
                self.stats["persistent_blob_hits"]+=1
                return body
        return super().raw(path,expected)
    def read(self,ref):
        path,expected,key=self.binding(ref)
        value=super().read(ref)
        name=path.name
        if name not in self.records:
            self.pending[name]=dict(name=name,raw_pin=expected,stamp=list(self.verified[name]),canonical_sha256=key[1])
        else:
            if self.records[name]["canonical_sha256"] not in (None,key[1]):raise ValueError("AUDIT_ASSET_PIN")
        return value
    def verify(self,ref):
        path,expected,key=self.binding(ref)
        name=path.name
        v=self.records.get(name) or self.pending.get(name)
        if v is not None:
            if tuple(v["stamp"])!=file_stamp(path) or v["raw_pin"]!=expected:
                raise IntegrityRefused("CURSOR_ASSET_CHANGED")
            if v.get("canonical_sha256") not in (None,key[1]):raise ValueError("AUDIT_ASSET_PIN")
            self.stats["persistent_digest_hits"]+=1
            return
        super().verify(ref)
        self.pending[name]=dict(name=name,raw_pin=expected,stamp=list(self.verified[name]),canonical_sha256=None)
    def committed(self):
        self.records.update(self.pending);self.pending={};self.pending_shared={}
    def assert_stable(self):
        # Check once per invocation, not once per row. This covers files
        # used by the cursor prefix even if they were never opened.
        st=self.root.lstat()
        if not stat.S_ISDIR(st.st_mode) or (st.st_dev,st.st_ino)!=self.root_identity:
            raise IntegrityRefused("CURSOR_ASSET_ROOT_CHANGED")
        checked=set()
        with os.scandir(self.root) as entries:
            for e in entries:
                expected=self.verified.get(e.name)
                if expected is None:continue
                s=e.stat(follow_symlinks=False)
                self.stats["metadata_checks"]+=1
                if (not stat.S_ISREG(s.st_mode) or
                    (s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_ino,s.st_dev)!=expected):
                    raise IntegrityRefused("CURSOR_ASSET_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")
                checked.add(e.name)
        st=self.root.lstat()
        if len(checked)!=len(self.verified) or not stat.S_ISDIR(st.st_mode) or (st.st_dev,st.st_ino)!=self.root_identity:
            raise IntegrityRefused("CURSOR_ASSET_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")

# Cache raw bytes at the moment they have passed the original raw SHA.
# Keep the additional storage bounded, never force caching unique assets.
def durable_raw(self,path,expected):
    body=DurableAssets.raw(self,path,expected)
    name=path.name
    if (name not in self.records and name not in self.pending_shared and
        name in self.repeated_names):
        blob=zlib.compress(body,1)
        if self.journal.state["shared_bytes"]+sum(map(len,self.pending_shared.values()))+len(blob)<=MAX_SHARED:
            self.pending_shared[name]=blob
    return body

class AssetReader(DurableAssets):
    def __init__(self,*args,**kw):
        super().__init__(*args,**kw);self.repeated_names={n for n,_ in self.repeated}
    def raw(self,path,expected):return durable_raw(self,path,expected)

def guard_allows(elapsed,ema,budget,*,reserve=8):
    # Soft guard only. Kernel/PRoot stalls are not preemptible here.
    estimate=max(0.1,ema if ema is not None else 2.0)
    return elapsed+1.5*estimate+reserve<=budget

def audit_row(row,p,assets):
    if p is None:return row,[]
    refs=dependencies(p)
    try:
        row["source_audit"]=prediction_audit.audit_snapshot(p,assets.root)
        row["input_profile"]=forecast_error_review.input_profile(p,assets.root,source_audit=row["source_audit"])
        prepared=assets.read(p["prepared_asset"])
        row["calibration_inputs"]=dict(inputs_available_max_utc=p["source_data_time_utc"],
            model_fit_cutoff_utc=p["parameter_fit_cutoff_utc"],
            model_training_ids=list(prepared["payload"]["model"]["training_ids"]),
            prepared_artifact_sha256=p["prepared_artifact_sha256"])
    except Exception as exc:
        # Retry unknown / transient failures, do not commit them as immutable.
        if type(exc) is not ValueError or not deterministic_reason(str(exc)):raise IntegrityRefused("CURSOR_NONDETERMINISTIC_ROW_FAILURE") from exc
        row["findings"].append("NATIVE_ASSET_AUDIT_FAILED");row["error_type"]=type(exc).__name__
    for name,pin in refs:assets.verify(dict(file=name,sha256=pin))
    return row,refs

def run(root,expected,out,environment,*,emit,slice_seconds=100,strict=False,max_rows=0):
    started=time.monotonic()
    if not math.isfinite(slice_seconds) or not 10<=slice_seconds<=120:raise ValueError("CURSOR_SLICE_RANGE")
    root=local_path(root);out=local_path(out)
    if out.parent!=root.parent or not out.name.startswith("audit-") or out==root:raise ValueError("CURSOR_OUTPUT_SCOPE")
    data,db,old,snap=profile.validate(root,expected)
    cutoff=old["runtime"]["stages"]["issue90"]["started_at_utc"]
    if type(cutoff) is not int or not 0<cutoff<=int(time.time()) or snap["sqlite"]["backup_completed_at_utc"]>cutoff:raise ValueError("CURSOR_CUTOFF")
    before=ledger_pin(db);stamp=file_stamp(db)
    if before!=snap["sqlite"]["sha256"]:raise IntegrityRefused("CURSOR_LEDGER_PIN")
    out.mkdir(mode=0o700,exist_ok=True)
    scope=dict(snapshot_sha256=expected,cutoff_utc=cutoff,ledger_sha256=before,implementation=environment,
               assets_root=str(data/"live-nba/assets"),semantics="CURSOR_FULL_FROZEN_LEDGER_V1")
    with exclusive(out/"cursor.lock"):
        journal=Journal(out/"cursor.sqlite",scope,lambda:plan_module.prepare(db,assets_directory=data/"live-nba/assets"))
        try:
            initial=journal.state["cursor"]
            # Build the hint only for cold work; warm does not scan the ledger payloads.
            repeated=repeated_references(db) if initial<journal.state["count"] else set()
            assets=AssetReader(data/"live-nba/assets",snap["inputs"]["original_file_pins"],journal,repeated=repeated,strict=strict)
            prep=time.monotonic()-started
            new=0
            with ExitStack() as stack:
                stack.enter_context(patch.object(prediction_audit,"Assets",lambda _:assets))
                stack.enter_context(patch.object(forecast_error_review,"Assets",lambda _:assets))
                while journal.state["cursor"]<journal.state["count"]:
                    if (max_rows and new>=max_rows) or not guard_allows(time.monotonic()-started,journal.state["ema_row_sec"],slice_seconds):break
                    t=time.monotonic();seq=journal.state["cursor"];item=journal.item(seq)
                    row,refs=audit_row(item["row"],item["snapshot"],assets)
                    journal.commit(seq,row,refs,assets.pending,assets.pending_shared,time.monotonic()-t)
                    assets.committed();new+=1
                    if new%16==0:emit(dict(status="CURSOR_AUDIT_PROGRESS",cursor=journal.state["cursor"],total=journal.state["count"],new_attempts=new,elapsed_seconds=round(time.monotonic()-started,3)))
            report=None;final_info=None;final_reused=False
            if journal.state["cursor"]==journal.state["count"]:
                cached=journal.final_report()
                if cached is not None:
                    report,final_info=cached;final_reused=True
                else:report=plan_module.finish(db,journal.state["header"],journal.rows(),assets_directory=assets.root)
            assets.assert_stable()
            if ledger_pin(db)!=before or file_stamp(db)!=stamp:raise IntegrityRefused("CURSOR_LEDGER_CHANGED")
            result=dict(status="INCREMENTAL_AUDIT_COMPLETE" if report is not None else "INCREMENTAL_AUDIT_DEFERRED",
                scope="ISOLATED_FROZEN_COPY_NO_V3_PUBLICATION",snapshot_sha256=expected,cutoff_utc=cutoff,
                release_sha=environment["release_sha"],checkpoint_scope_sha256=journal.scope,
                cursor=journal.state["cursor"],committed_before=initial,committed_rows=journal.state["cursor"],
                total_rows=journal.state["count"],new_attempts=new,reused_rows=initial,
                ema_row_sec=journal.state["ema_row_sec"],asset_stats=assets.stats,preflight_seconds=round(prep,3),
                integrity_mode="STRICT_RAW_REHASH" if strict else "PREVIOUS_RAW_SHA_AND_UNCHANGED_FILE_METADATA",
                current_asset_bytes_rehashed=strict,ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,
                provider_queries=0,production_changed=False,actual_telegram_delivery_verified=False)
            if report is None and not new:result["reason"]="NO_NEW_CHECKPOINT_PROGRESS"
            result["dependency_count"]=journal.state["asset_count"]
            result["dependency_checkpoint_sha256"]=journal.state["asset_chain"]
            if report is not None:
                if not report["database_bytes_unchanged"] or report["database_sha256_after"]!=before:raise IntegrityRefused("CURSOR_REPORT_LEDGER_PIN")
                if final_info is None:final_info=journal.publish_report(report)
                result.update(semantic_sha256=final_info["semantic_sha256"],snapshots_examined=report["snapshots_examined"],
                              rows_with_findings=sum(bool(r["findings"]) for r in report["rows"]),
                              verified_native_rows=sum((r.get("source_audit") or {}).get("status")=="VERIFIED_WITH_LIMITATIONS" and not r["findings"] for r in report["rows"]),
                              report_file=final_info["file"],final_report_reused=final_reused,
                              report_observed_at_utc=report["observed_at_utc"])
            result["seconds"]=round(time.monotonic()-started,3)
            result["slice_over_budget"]=result["seconds"]>slice_seconds
            return result,report
        finally:journal.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True);p.add_argument("--snapshot-sha",required=True);p.add_argument("--output",required=True)
    p.add_argument("--slice-seconds",type=float,default=100);p.add_argument("--strict-rehash",action="store_true")
    p.add_argument("--profile-season",type=int)
    a=p.parse_args()
    def emit(v):print(json.dumps(v,sort_keys=True),flush=True)
    try:
        env=environment_identity();env["cursor_adapter_sha256"]=archive_audit.file_sha(Path(__file__));env["plan_sha256"]=archive_audit.file_sha(Path(plan_module.__file__))
        def deny(event,args):
            if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr",
                         "socket.sendto","subprocess.Popen","os.system","os.posix_spawn","os.exec"):raise PermissionError("CURSOR_NETWORK_OR_CHILD_FORBIDDEN")
        sys.addaudithook(deny)
        def execute():return run(a.snapshot,a.snapshot_sha,a.output,env,emit=emit,slice_seconds=a.slice_seconds,strict=a.strict_rehash)
        if a.profile_season is not None:
            observed=[]
            def audit(*args,**kwargs):
                r,report=execute();observed.append(r);emit(r)
                if report is None:raise ValueError("CURSOR_PROFILE_INCOMPLETE")
                return report
            # The original probe instruments scientific functions; warm mode
            # needs none of those calls. Use only its component orchestration.
            with patch.object(profile,"audit_ledger",audit):
                r=profile.probe(a.snapshot,a.snapshot_sha,a.profile_season,emit)
            r["cursor_audit"]=observed[-1] if observed else None
            complete=(observed and observed[-1]["status"]=="INCREMENTAL_AUDIT_COMPLETE"
                      and all(phase["status"]=="RETURNED" for phase in r["phases"])
                      and r["ledger_bytes_unchanged"] and r["ledger_matches_original_snapshot"])
            r["status"]="V3_CURSOR_COMPONENT_PROFILE_OBSERVED" if complete else "V3_CURSOR_COMPONENT_PROFILE_INCOMPLETE"
            emit(r);return 0 if r["status"]=="V3_CURSOR_COMPONENT_PROFILE_OBSERVED" else 75
        r,_=execute();emit(r);return 0 if r["status"]=="INCREMENTAL_AUDIT_COMPLETE" else 75
    except (IntegrityRefused,ValueError,OSError,KeyError,TypeError,sqlite3.Error) as exc:
        emit(dict(status="CURSOR_AUDIT_REFUSED",reason=str(exc) if isinstance(exc,IntegrityRefused) else type(exc).__name__,provider_queries=0,production_changed=False))
        return 2

if __name__=="__main__":raise SystemExit(main())
