"""Offline source-normalization index reusable across point-in-time cutoffs.

No model fit or old cutoff is reused. Preserve original reference order,
identity conflicts, latest-version selection and box clocks at each cutoff.
Only admitted frozen snapshot inputs; never use on an active writer tree.
"""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from core.team_identity import digest
from hybrid_engine import adaptive_data as a
from hybrid_engine import runtime_cohort_cache as c
from hybrid_engine import runtime_v3_profile as profile
from hybrid_engine.archive_audit import file_sha
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.runtime_incremental_audit import environment_identity,ledger_pin,IntegrityRefused
from hybrid_engine.snapshot_input_batches import exclusive

MAX_INDEX=64*1024**2
MAX_BOXES=8192

def scope_for(pin,year,env):
    return dict(format="FROZEN_NORMALIZED_FEED_INDEX_V1",snapshot_sha256=pin,
                league="NBA",season_start_year=year,implementation=env)

def plain_versions(versions):
    for group in versions:
        if any(type(r) is not dict or "archive_evidence" in r or getattr(r,"_witness",None) is not None for r in group):
            raise ValueError("INDEX_RUNTIME_WITNESS_NOT_SERIALIZABLE")
    return versions

def write_index(path,body):
    raw=json.dumps(dict(payload=body,sha256=digest(body)),sort_keys=True,
                   separators=(",",":"),allow_nan=False).encode()
    if len(raw)>MAX_INDEX:raise ValueError("INDEX_SIZE")
    fs=os.statvfs(path.parent)
    if fs.f_bavail*fs.f_frsize<c.RESERVE+len(raw):raise ValueError("INDEX_DISK_RESERVE")
    if path.is_symlink():raise ValueError("INDEX_PATH")
    fd,tmp=tempfile.mkstemp(prefix=".cohort-index-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
        d=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(d)
        finally:os.close(d)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

class Index:
    def __init__(self,inputs,out,scope,*,strict=False):
        self.i=inputs;self.scope=scope;self.year=scope["season_start_year"];self.strict=strict
        self.path=out/("index-"+digest(scope)+".json")
        self.hit=self.path.exists()
        self.changed=False
        self.counts=dict(normalized_feeds=0,reused_feeds=0,deferred_feeds=0,
                         normalized_boxes=0,reused_boxes=0,deferred_boxes=0)
        if self.hit:
            raw,_=c.bounded_read(self.path,MAX_INDEX)
            w=json.loads(raw);self.body=w["payload"]
            if digest(self.body)!=w["sha256"] or self.body["scope"]!=scope:
                raise ValueError("INDEX_CHECKPOINT_PIN")
            deps=self.body["dependencies"];self.i.validate(deps,strict=strict)
            self.i.reads=deepcopy(deps["files"]);self.i.missing=set(deps["missing"])
            self.check_bindings()
        else:
            self.body=dict(scope=scope,feeds=[],boxes={})
            self.load_feeds()
            self.changed=True

    def check_bindings(self):
        feeds=self.body["feeds"];boxes=self.body["boxes"]
        if len(feeds)!=len(self.i.feed_order) or len(boxes)>MAX_BOXES:
            raise ValueError("INDEX_MEMBERSHIP")
        if [e["name"] for e in feeds]!=self.i.feed_order:raise ValueError("INDEX_FEED_ORDER")
        files=self.i.reads
        for name,record in files.items():
            p=local_path(name)
            if p.parent==self.i.snapshot/"evidence/feeds":
                key="adaptive-v2/inputs/"+p.name
            elif p.parent==self.i.store.root and p.name.startswith("feed-"):
                continue # remapped wrapper verified against pinned original at admission
            else:key=self.i.rel(p)
            if self.i.pins.get(key)!=record["pin"]:raise ValueError("INDEX_DEPENDENCY_PIN")
        for e in feeds:
            name=e["name"];r=e["ref"]
            if str(self.i.store.root/name) not in files or str(self.i.snapshot/"evidence/feeds"/name) not in files:
                raise ValueError("INDEX_FEED_DEPENDENCY")
            if (r["league"],r["year"])==("NBA",self.year):
                if "ingested" in e and str(local_path(r["path"])) not in files:
                    raise ValueError("INDEX_SOURCE_DEPENDENCY")
        for k,e in boxes.items():
            if k!=digest(dict(path=e["path"],row_sha256=e["row_sha256"])) or e["path"] not in files:
                raise ValueError("INDEX_BOX_DEPENDENCY")

    def load_feeds(self):
        for name in self.i.feed_order:
            w=json.loads(self.i.read(self.i.store.root/name,4096));ref=w["payload"]
            key=digest(dict(league=ref["league"],year=ref["year"],fixtures=ref["fixtures_sha256"]))
            if digest(ref)!=w["sha256"] or name!="feed-"+key+".json":
                raise ValueError("ADAPTIVE_FEED_PIN")
            self.body["feeds"].append(dict(name=name,ref=ref))

    def source(self,ref):
        p=local_path(ref["path"])
        if not any(p.is_relative_to(root) for root in self.i.store.roots):
            raise ValueError("ADAPTIVE_SOURCE_PATH_OR_BUDGET")
        receipt=json.loads(self.i.read(p))
        if digest(receipt)!=ref["sha256"]:raise ValueError("ADAPTIVE_SOURCE_REFERENCE_PIN")
        return receipt

    def versions(self,e,cutoff):
        if "ingested" in e and e["ingested"]>cutoff:
            self.counts["deferred_feeds"]+=1;return []
        if "versions" in e:
            self.counts["reused_feeds"]+=1;return e["versions"]
        receipt=self.source(e["ref"]);ingested=receipt["ingested_at_utc"]
        if "ingested" in e and ingested!=e["ingested"]:raise ValueError("INDEX_SOURCE_CLOCK_CHANGED")
        e["ingested"]=ingested;self.changed=True
        # Just as the original does: no native normalization of future receipts.
        if ingested>cutoff:
            self.counts["deferred_feeds"]+=1;return []
        native=a.native_catalog(receipt,"NBA",self.year)
        if digest(native["payload"]["fixtures"])!=e["ref"]["fixtures_sha256"]:
            raise ValueError("ADAPTIVE_FEED_NATIVE_CONTENT_PIN")
        e["versions"]=plain_versions(a.historical_rows([(native,native["sha256"])]))
        self.counts["normalized_feeds"]+=1;return e["versions"]

    def box(self,row,cutoff):
        path=self.i.store.boxes/"box-receipts"/(digest(dict(provider=row["provider"],url=a.url_for(row)))+".json")
        name=str(path);key=digest(dict(path=name,row_sha256=digest(row)))
        if name in self.i.missing:return None
        if not path.exists():
            if path.is_symlink() or self.i.rel(path) in self.i.pins:
                raise ValueError("INDEX_PINNED_BOX_MISSING")
            self.i.missing.add(name);self.changed=True
            if len(self.i.missing)>5000:raise ValueError("COHORT_MISSING_DEP_LIMIT")
            return None
        e=self.body["boxes"].get(key)
        if e is not None and e["ingested"]>cutoff:
            self.counts["deferred_boxes"]+=1;return None
        if e is not None and "box" in e:
            self.counts["reused_boxes"]+=1
            value=e["box"]
        else:
            if e is None and len(self.body["boxes"])>=MAX_BOXES:raise ValueError("INDEX_BOX_LIMIT")
            receipt=json.loads(self.i.read(path));ingested=receipt["ingested_at_utc"]
            if e is not None and ingested!=e["ingested"]:raise ValueError("INDEX_BOX_CLOCK_CHANGED")
            e=dict(path=name,row_sha256=digest(row),ingested=ingested)
            self.body["boxes"][key]=e;self.changed=True
            if ingested>cutoff:
                self.counts["deferred_boxes"]+=1;return None
            value=a.normalize_box(row,receipt)
            if type(value) is not dict or "archive_evidence" in value or getattr(value,"_witness",None) is not None:
                raise ValueError("INDEX_RUNTIME_WITNESS_NOT_SERIALIZABLE")
            e["box"]=value;self.counts["normalized_boxes"]+=1
        # Never inherit earlier selection or box availability at another cutoff.
        return deepcopy(value) if a.effective_box_time(value)<=cutoff else None

    def replay(self,cutoff):
        if type(cutoff) is not int or not 0<cutoff<=int(time.time()):
            raise ValueError("INDEX_PAST_CUTOFF_REQUIRED")
        latest={};identities={}
        for e in self.body["feeds"]:
            if (e["ref"]["league"],e["ref"]["year"])!=("NBA",self.year):continue
            for versions in self.versions(e,cutoff):
                eligible=[r for r in versions if r["fixture_start_utc"]<a.available_at(r,a.STRICT)<=cutoff and a.regulation(r) is not None]
                if not eligible:continue
                r=max(eligible,key=lambda r:(a.available_at(r,a.STRICT),r["source_catalog_sha256"]))
                identity=(r["fixture_start_utc"],r["home_team_id"],r["away_team_id"])
                for pid in r["provider_fixture_ids"]:
                    if pid in identities and identities[pid]!=identity:raise ValueError("ADAPTIVE_NATIVE_HISTORY_IDENTITY_CHANGED")
                    identities[pid]=identity
                old=latest.get(r["fixture_id"])
                if old is None or (a.available_at(r,a.STRICT),r["source_catalog_sha256"])>(a.available_at(old,a.STRICT),old["source_catalog_sha256"]):
                    latest[r["fixture_id"]]=r
                if len(latest)>5000:raise ValueError("ADAPTIVE_HISTORY_BUDGET")
        rows=[]
        for r in latest.values():
            row=deepcopy(r);box=self.box(row,cutoff)
            if box is not None:row["box"]=box;row["box_versions"]=[box]
            rows.append([row])
        return rows

    def complete(self,rows,expected_sha):
        if digest(rows)!=expected_sha:raise ValueError("INDEX_COHORT_PARITY_FAILED")
        deps=self.i.dependencies()
        self.i.validate(deps)
        self.body["dependencies"]=deps;self.check_bindings()
        if self.changed:write_index(self.path,self.body)

def cached(inputs,out,scope,cutoff,*,expected_sha,strict=False):
    start=time.perf_counter()
    idx=Index(inputs,out,scope,strict=strict)
    rows=idx.replay(cutoff)
    idx.complete(rows,expected_sha)
    return rows,dict(seconds=round(time.perf_counter()-start,3),rows=len(rows),
        cohort_sha256=digest(rows),index_hit=idx.hit,index_updated=idx.changed,
        dependency_count=len(inputs.reads),**idx.counts,**inputs.stats())

def fit_result(rows,cutoff):
    try:return dict(status="FIT_RETURNED",**c.model_semantic(rows,cutoff))
    except Abstain as exc:
        return dict(status="FIT_ABSTAIN",reason=profile.safe_reason(exc))

def model_equal(x,y):
    if x["status"]!=y["status"]:return False
    if x["status"]=="FIT_ABSTAIN":return x["reason"]==y["reason"]
    return x["sha256"]==y["sha256"] and x["training_games"]==y["training_games"]

def run(root,pin,out,env,year,emit,strict=False):
    root=local_path(root);out=local_path(out)
    if out.parent!=root.parent or not out.name.startswith("cohort-index-"):raise ValueError("INDEX_OUTPUT_SCOPE")
    data,db,old,snap=profile.validate(root,pin)
    before=ledger_pin(db);cutoff=old["runtime"]["stages"]["issue90"]["started_at_utc"]
    if before!=snap["sqlite"]["sha256"]:raise ValueError("INDEX_LEDGER_PIN")
    if type(cutoff) is not int or not 21600<cutoff<=int(time.time()):raise ValueError("INDEX_CUTOFF")
    out.mkdir(mode=0o700,exist_ok=True);scope=scope_for(pin,year,env)
    records=[]
    with exclusive(out/"index.lock"):
        # Forward, then backward: both must independently reproduce the old algorithm.
        for phase,at in (("EARLIER",cutoff-21600),("LATEST",cutoff),("BACKWARD",cutoff-21600)):
            start=time.perf_counter();original=c.roots(data).cohort("NBA",year,at)
            baseline_seconds=round(time.perf_counter()-start,3);sha=digest(original)
            original_model=fit_result(original,at);del original
            rows,meta=cached(c.FrozenInputs(root,data,snap),out,scope,at,expected_sha=sha,strict=strict)
            model=fit_result(rows,at);del rows
            if not model_equal(original_model,model):raise ValueError("INDEX_MODEL_PARITY_FAILED")
            r=dict(phase=phase,cutoff_utc=at,baseline_seconds=baseline_seconds,
                   model=model,model_semantic_parity=True,**meta)
            records.append(r);emit(r)
        if ledger_pin(db)!=before:raise ValueError("INDEX_LEDGER_CHANGED")
    return dict(status="COHORT_INDEX_ACCEPTANCE_OBSERVED",snapshot_sha256=pin,release_sha=env["release_sha"],
        phases=records,cohort_parity=True,model_semantic_parity=True,
        model_fit_observed=all(x["model"]["status"]=="FIT_RETURNED" for x in records),
        ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,
        provider_queries=0,production_changed=False,
        integrity_mode="STRICT_RAW_REHASH" if strict else "PREVIOUS_RAW_SHA_AND_UNCHANGED_FILE_METADATA")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True);p.add_argument("--snapshot-sha",required=True)
    p.add_argument("--output",required=True);p.add_argument("--season",type=int,default=2026)
    p.add_argument("--strict-rehash",action="store_true")
    args=p.parse_args()
    def emit(v):print(json.dumps(v,sort_keys=True,allow_nan=False),flush=True)
    try:
        env=environment_identity();env["cohort_index_sha256"]=file_sha(Path(__file__))
        env["cohort_cache_sha256"]=file_sha(Path(c.__file__))
        def deny(event,params):
            if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","socket.sendto",
                         "subprocess.Popen","os.system","os.posix_spawn","os.exec"):raise PermissionError("INDEX_NETWORK_FORBIDDEN")
        sys.addaudithook(deny)
        emit(run(args.snapshot,args.snapshot_sha,args.output,env,args.season,emit,args.strict_rehash));return 0
    except (OSError,ValueError,KeyError,TypeError,IntegrityRefused) as exc:
        emit(dict(status="COHORT_INDEX_REFUSED",reason=profile.safe_reason(exc),
                  provider_queries=0,production_changed=False));return 2

if __name__=="__main__":raise SystemExit(main())
