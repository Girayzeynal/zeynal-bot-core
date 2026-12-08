"""Exact-cutoff cohort memo for an admitted, isolated research snapshot.

The original FeatureStore.cohort implementation is the sole scientific
producer. A fresh reference and cold/warm reproduction are compared in the
acceptance CLI. No use on live paths, no model/plan changes, no network.
"""
import argparse
from collections import defaultdict
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
import time
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import adaptive_data, nba_dynamic, runtime_v3_profile
from hybrid_engine.archive_audit import file_sha
from hybrid_engine.data import local_path
from hybrid_engine.p0_segment_storage import _insert_bytes
from hybrid_engine.runtime_incremental_audit import ledger_pin, IntegrityRefused, environment_identity
from hybrid_engine.snapshot_input_batches import exclusive

MAX_FILE=16*1024**2
MAX_RESULT=64*1024**2
MAX_DEPS=8192
RESERVE=128*1024**2
HEX="0123456789abcdef"

def raw_pin(raw):return dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
def pin_ok(pin):return isinstance(pin,str) and len(pin)==64 and all(c in HEX for c in pin)
def stamp(path):
    if path.resolve()!=path:raise ValueError("COHORT_SYMLINK")
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode):raise ValueError("COHORT_FILE_TYPE")
    return fingerprint(s)

def fingerprint(s):
    return [s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_ino,s.st_dev]

def phase_budget(start,*,budget=120):
    elapsed=time.perf_counter()-start
    return dict(work_seconds=round(elapsed,3),budget_seconds=budget,work_over_budget=elapsed>=budget)

def directory_stamp(path):
    if path.resolve()!=path:raise ValueError("COHORT_DIRECTORY_SYMLINK")
    try:s=path.lstat()
    except FileNotFoundError:return None
    if not stat.S_ISDIR(s.st_mode):raise ValueError("COHORT_DIRECTORY_TYPE")
    return fingerprint(s)

def bounded_read(path,limit):
    before=stamp(path)
    if before[0]>limit:raise ValueError("COHORT_INPUT_LIMIT")
    with path.open("rb") as f:raw=f.read(limit+1)
    if len(raw)!=before[0] or stamp(path)!=before:raise ValueError("COHORT_INPUT_CHANGED")
    return raw,before

def roots(data):
    root=local_path(data/"adaptive-v2/inputs")
    s=adaptive_data.FeatureStore.__new__(adaptive_data.FeatureStore)
    s.root=root;s.native=root/"native";s.boxes=root/"boxes"
    s.roots=(local_path(data/"live-nba/assets"),s.native)
    def deny(*a,**kw):raise ValueError("COHORT_NETWORK_FORBIDDEN")
    s.fetcher=deny
    return s

class FrozenInputs:
    """Track exactly the original method's feed order and file accesses."""
    def __init__(self,snapshot,data,manifest):
        self.snapshot=snapshot;self.data=data;self.store=roots(data)
        self.pins=manifest["inputs"]["original_file_pins"]
        self.reads={};self.missing=set();self.read_parents={};self.physical_reads=0;self.physical_bytes=0
        self.raw_hash_calls=0;self.raw_hash_seconds=0.0
        self.metadata_checks=0;self.metadata_scans=0;self.metadata_stat_calls=0;self.metadata_seconds=0.0
        self.feed_order=self.members()
        # The remapped wrapper isn't itself pinned by the original manifest.
        # Bind it to the original evidence wrapper and exact source path.
        self.feed_count=manifest["inputs"]["nba_feed_count"]
        if len(self.feed_order)!=self.feed_count:raise ValueError("COHORT_FEED_COUNT")
    def members(self):
        root=self.store.root
        if root.resolve()!=root:raise ValueError("COHORT_ROOT_CHANGED")
        return [p.name for p in root.glob("feed-*.json")]
    def rel(self,p):
        p=local_path(p)
        if not p.is_relative_to(self.data):raise ValueError("COHORT_PATH_OUTSIDE_COPY")
        return p.relative_to(self.data).as_posix()
    def record(self,p,actual,fp,expected):
        if actual!=expected:raise ValueError("COHORT_RAW_PIN")
        key=str(p);value=dict(pin=expected,stamp=fp)
        if key in self.reads and self.reads[key]!=value:raise ValueError("COHORT_REPEAT_PIN")
        if len(self.reads)>=MAX_DEPS and key not in self.reads:raise ValueError("COHORT_DEPENDENCY_LIMIT")
        self.reads[key]=value
    def read_once(self,p,limit):
        parent=p.parent
        if parent not in self.read_parents:
            initial=directory_stamp(parent)
            if initial is None:raise ValueError("COHORT_SOURCE_PARENT_MISSING")
            self.read_parents[parent]=initial
        # O_NOFOLLOW on the leaf, parent identity checked at admission and
        # at bulk validation. Hash the bytes from this same bounded read once.
        fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            before=os.fstat(f.fileno());fp=fingerprint(before)
            if not stat.S_ISREG(before.st_mode) or before.st_size>limit:
                raise ValueError("COHORT_INPUT_LIMIT_OR_TYPE")
            raw=f.read(limit+1)
            if len(raw)!=before.st_size or fingerprint(os.fstat(f.fileno()))!=fp:
                raise ValueError("COHORT_INPUT_CHANGED")
        after=p.lstat()
        if not stat.S_ISREG(after.st_mode) or fingerprint(after)!=fp:
            raise ValueError("COHORT_INPUT_CHANGED")
        start=time.perf_counter();actual=raw_pin(raw)
        self.raw_hash_seconds+=time.perf_counter()-start;self.raw_hash_calls+=1
        self.physical_reads+=1;self.physical_bytes+=len(raw)
        return raw,fp,actual

    def read(self,p,limit=MAX_FILE):
        p=self.path_for(str(p))
        if not p.is_relative_to(self.data):raise ValueError("COHORT_PATH_OUTSIDE_COPY")
        rel=p.relative_to(self.data).as_posix()
        raw,fp,actual=self.read_once(p,limit)
        if p.parent==self.store.root and p.name.startswith("feed-"):
            original=self.snapshot/"evidence/feeds"/p.name
            original_raw,original_fp,original_pin=self.read_once(original,4096)
            self.record(original,original_pin,original_fp,self.pins.get(rel))
            old=json.loads(original_raw);ref=old["payload"]
            if digest(ref)!=old["sha256"] or ref["league"]!="NBA":raise ValueError("COHORT_ORIGINAL_FEED_PIN")
            old_path=Path(ref["path"])
            candidates=[]
            for prefix in ("live-nba/assets","adaptive-v2/inputs/native"):
                key=prefix+"/"+old_path.name
                if key in self.pins and old_path.as_posix().endswith("/"+key):candidates.append(key)
            if len(candidates)!=1:raise ValueError("COHORT_FEED_REMAP_PATH")
            new=dict(ref,path=str(self.data/candidates[0]))
            remapped=dict(payload=new,sha256=digest(new))
            if json.loads(raw)!=remapped:raise ValueError("COHORT_FEED_REMAP_PIN")
            expected=actual
        else:
            expected=self.pins.get(rel)
        self.record(p,actual,fp,expected)
        return raw.decode("utf-8")
    def build(self,year,cutoff):
        if threading.active_count()!=1:raise ValueError("COHORT_DEDICATED_PROCESS_REQUIRED")
        original_read=Path.read_text;original_exists=Path.exists
        owner=self
        def read(path,*a,**kw):
            if path.is_relative_to(owner.data):
                return owner.read(path,4096 if path.parent==owner.store.root and path.name.startswith("feed-") else MAX_FILE)
            return original_read(path,*a,**kw)
        def exists(path):
            value=original_exists(path)
            if path.parent==owner.store.boxes/"box-receipts" and not value:
                owner.missing.add(str(path))
                if len(owner.missing)>5000:raise ValueError("COHORT_MISSING_DEP_LIMIT")
            return value
        # The original method, order, native normalization, clock checks and
        # identity conflict semantics execute unchanged inside a dedicated CLI.
        with patch.object(Path,"read_text",read),patch.object(Path,"exists",exists):
            rows=self.store.cohort("NBA",year,cutoff)
        if len(rows)>5000:raise ValueError("COHORT_ROW_LIMIT")
        return rows
    def dependencies(self):
        return dict(files=self.reads,missing=sorted(self.missing),feed_order=self.feed_order)
    def path_for(self,name):
        # Lexical containment here; resolve each distinct parent once in
        # validate(), not every file (very expensive in PRoot).
        if not isinstance(name,str):raise ValueError("COHORT_CACHE_PATH")
        path=Path(name)
        if not path.is_absolute() or str(path)!=name or ".." in path.parts:
            raise ValueError("COHORT_CACHE_PATH")
        if not (path.is_relative_to(self.data) or path.parent==self.snapshot/"evidence/feeds"):
            raise ValueError("COHORT_CACHE_PATH")
        return path

    def validate(self,deps,strict=False):
        started=time.perf_counter()
        if len(deps["files"])>MAX_DEPS or len(deps["missing"])>5000:raise ValueError("COHORT_DEPENDENCY_LIMIT")
        if len(deps["missing"])!=len(set(deps["missing"])):raise ValueError("COHORT_DUPLICATE_MISSING")
        expected=defaultdict(dict);absent=defaultdict(set)
        for name,record in deps["files"].items():
            path=self.path_for(name)
            expected[path.parent][path.name]=record
        for name in deps["missing"]:
            path=self.path_for(name)
            if path.parent!=self.store.boxes/"box-receipts":raise ValueError("COHORT_MISSING_PATH")
            if path.name in expected[path.parent]:raise ValueError("COHORT_DEPENDENCY_CONFLICT")
            absent[path.parent].add(path.name)
        # Include the feed registry even when the cohort is empty; preserve
        # original scandir/Path.glob iteration order, not alphabetical order.
        parents=set(expected)|set(absent)|{self.store.root}
        for parent in sorted(parents):
            before=directory_stamp(parent)
            if parent in self.read_parents and before!=self.read_parents[parent]:raise ValueError("COHORT_DIRECTORY_CHANGED")
            wanted=expected[parent];missing=absent[parent]
            self.metadata_checks+=len(wanted)+len(missing)
            found={};feed_order=[]
            if before is not None:
                self.metadata_scans+=1
                with os.scandir(parent) as entries:
                    for entry in entries:
                        name=entry.name
                        if parent==self.store.root and fnmatchcase(name,"feed-*.json"):
                            feed_order.append(name)
                        if name in missing:raise ValueError("COHORT_MISSING_INPUT_APPEARED")
                        if name not in wanted:continue
                        info=entry.stat(follow_symlinks=False);self.metadata_stat_calls+=1
                        if not stat.S_ISREG(info.st_mode):
                            raise ValueError("COHORT_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")
                        found[name]=fingerprint(info)
                if directory_stamp(parent)!=before:raise ValueError("COHORT_DIRECTORY_CHANGED")
            elif directory_stamp(parent) is not None:raise ValueError("COHORT_DIRECTORY_CHANGED")
            if parent==self.store.root and (before is None or feed_order!=deps["feed_order"]):
                raise ValueError("COHORT_FEED_MEMBERSHIP_CHANGED")
            if len(found)!=len(wanted):raise ValueError("COHORT_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")
            for name,record in wanted.items():
                if found[name]!=record["stamp"]:raise ValueError("COHORT_METADATA_CHANGED_NEW_SNAPSHOT_REQUIRED")
                if strict:
                    raw,_=bounded_read(parent/name,MAX_FILE)
                    self.physical_reads+=1;self.physical_bytes+=len(raw)
                    if raw_pin(raw)!=record["pin"]:raise ValueError("COHORT_STRICT_RAW_PIN")
        self.metadata_seconds+=time.perf_counter()-started

    def stats(self):
        return dict(physical_reads=self.physical_reads,physical_bytes=self.physical_bytes,
                    metadata_checks=self.metadata_checks,metadata_scans=self.metadata_scans,
                    metadata_stat_calls=self.metadata_stat_calls,metadata_seconds=round(self.metadata_seconds,3),
                    raw_hash_calls=self.raw_hash_calls,raw_hash_seconds=round(self.raw_hash_seconds,3))


def identity(snapshot_sha,cutoff,year,env):
    return dict(format="FROZEN_EXACT_COHORT_CACHE_V1",snapshot_sha256=snapshot_sha,
                cutoff_utc=cutoff,league="NBA",season_start_year=year,implementation=env)

def cached_cohort(inputs,out,scope,*,strict=False,expected_sha=None):
    start=time.perf_counter()
    key=digest(scope)
    path=out/("cohort-"+key+".json")
    hit=path.exists();cache_read_seconds=0.0;cache_pin_seconds=0.0
    if hit:
        begin=time.perf_counter();raw,_=bounded_read(path,MAX_RESULT)
        wrapper=json.loads(raw);body=wrapper["payload"]
        cache_read_seconds=time.perf_counter()-begin;begin=time.perf_counter()
        if digest(body)!=wrapper["sha256"] or body["scope"]!=scope or digest(body["rows"])!=body["cohort_sha256"]:
            raise ValueError("COHORT_CACHE_PIN")
        if expected_sha is not None and body["cohort_sha256"]!=expected_sha:raise ValueError("COHORT_SEMANTIC_PARITY_FAILED")
        cache_pin_seconds=time.perf_counter()-begin
        inputs.validate(body["dependencies"],strict=strict)
        rows=body["rows"]
    else:
        rows=inputs.build(scope["season_start_year"],scope["cutoff_utc"])
        deps=inputs.dependencies();inputs.validate(deps)
        body=dict(scope=scope,dependencies=deps,rows=rows,cohort_sha256=digest(rows))
        if expected_sha is not None and body["cohort_sha256"]!=expected_sha:raise ValueError("COHORT_SEMANTIC_PARITY_FAILED")
        raw=json.dumps(dict(payload=body,sha256=digest(body)),sort_keys=True,allow_nan=False,separators=(",",":")).encode()
        if len(raw)>MAX_RESULT:raise ValueError("COHORT_CACHE_SIZE")
        fs=os.statvfs(out)
        if fs.f_bavail*fs.f_frsize<RESERVE+len(raw):raise ValueError("COHORT_CACHE_RESERVE")
        _insert_bytes(path,raw,out)
    return rows,dict(cache_hit=hit,seconds=round(time.perf_counter()-start,3),cohort_sha256=body["cohort_sha256"],rows=len(rows),
                     dependency_count=len(body["dependencies"]["files"]),cache_read_seconds=round(cache_read_seconds,3),
                     cache_pin_seconds=round(cache_pin_seconds,3),**inputs.stats())

def model_semantic(rows,cutoff):
    start=time.perf_counter()
    wrapper=nba_dynamic.fit(rows,cutoff_utc=cutoff)
    body=dict(wrapper["payload"])
    if digest(body)!=wrapper["sha256"]:raise ValueError("COHORT_MODEL_PIN")
    # Only the actual model preparation timestamp differs between fit calls.
    body.pop("prepared_at_utc")
    return dict(sha256=digest(body),training_games=len(body["training_ids"]),seconds=round(time.perf_counter()-start,3))

def run(root,pin,out,env,year,emit,strict=False):
    root=local_path(root);out=local_path(out)
    if out.parent!=root.parent or not out.name.startswith("cohort-"):raise ValueError("COHORT_OUTPUT_SCOPE")
    data,db,old,snap=runtime_v3_profile.validate(root,pin)
    cutoff=old["runtime"]["stages"]["issue90"]["started_at_utc"]
    if type(cutoff) is not int or not 0<cutoff<=int(time.time()):raise ValueError("COHORT_CUTOFF")
    before=ledger_pin(db)
    if before!=snap["sqlite"]["sha256"]:raise ValueError("COHORT_LEDGER_PIN")
    out.mkdir(mode=0o700,exist_ok=True)
    scope=identity(pin,cutoff,year,env)
    suite_start=time.perf_counter()
    with exclusive(out/"cohort.lock"):
        start=time.perf_counter()
        original=roots(data).cohort("NBA",year,cutoff)
        baseline=dict(seconds=round(time.perf_counter()-start,3),rows=len(original),cohort_sha256=digest(original))
        baseline["model"]=model_semantic(original,cutoff);del original
        baseline.update(phase_budget(start));emit(dict(phase="original",**baseline))
        start=time.perf_counter()
        a=FrozenInputs(root,data,snap);cold_rows,cold=cached_cohort(a,out,scope,strict=strict,expected_sha=baseline["cohort_sha256"])
        cold["model"]=model_semantic(cold_rows,cutoff);del cold_rows
        cold.update(phase_budget(start));emit(dict(phase="cold",**cold))
        start=time.perf_counter()
        b=FrozenInputs(root,data,snap);warm_rows,warm=cached_cohort(b,out,scope,strict=strict,expected_sha=baseline["cohort_sha256"])
        warm["model"]=model_semantic(warm_rows,cutoff);del warm_rows
        warm.update(phase_budget(start));emit(dict(phase="warm",**warm))
        parity=baseline["cohort_sha256"]==cold["cohort_sha256"]==warm["cohort_sha256"] and baseline["model"]["sha256"]==cold["model"]["sha256"]==warm["model"]["sha256"]
        if not parity:raise ValueError("COHORT_SEMANTIC_PARITY_FAILED")
        if ledger_pin(db)!=before:raise ValueError("COHORT_LEDGER_CHANGED")
        return dict(status="COHORT_CACHE_ACCEPTANCE_OBSERVED",snapshot_sha256=pin,cutoff_utc=cutoff,
            release_sha=env["release_sha"],baseline=baseline,cold=cold,warm=warm,
            exact_cutoff_only=True,cohort_parity=True,model_parity=True,
            phase_budget_pass=not any(r["work_over_budget"] for r in (baseline,cold,warm)),
            suite_seconds=round(time.perf_counter()-suite_start,3),budget_scope="INDEPENDENT_ACCEPTANCE_PHASES_NOT_LIVE_TICK",
            warm_target_pass=warm["seconds"]<3,warm_zero_source_reads=warm["physical_reads"]==0,
            integrity_mode="STRICT_RAW_REHASH" if strict else "PREVIOUS_RAW_SHA_AND_UNCHANGED_FILE_METADATA",
            ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,provider_queries=0,production_changed=False)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True);p.add_argument("--snapshot-sha",required=True);p.add_argument("--output",required=True)
    p.add_argument("--season",type=int,default=2026);p.add_argument("--strict-rehash",action="store_true")
    a=p.parse_args()
    def emit(v):print(json.dumps(v,sort_keys=True,allow_nan=False),flush=True)
    try:
        env=environment_identity();env["cohort_cache_sha256"]=file_sha(Path(__file__))
        def deny(event,args):
            if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","socket.sendto",
                         "subprocess.Popen","os.system","os.posix_spawn","os.exec"):raise PermissionError("COHORT_NETWORK_FORBIDDEN")
        sys.addaudithook(deny)
        emit(run(a.snapshot,a.snapshot_sha,a.output,env,a.season,emit,a.strict_rehash))
        return 0
    except (ValueError,OSError,KeyError,TypeError,IntegrityRefused) as exc:
        reason=str(exc)
        emit(dict(status="COHORT_CACHE_REFUSED",reason=reason if reason.startswith("COHORT_") and len(reason)<100 and reason.isascii() and reason.replace("_","").isalnum() else type(exc).__name__,
                  production_changed=False,provider_queries=0))
        return 2
if __name__=="__main__":raise SystemExit(main())
