"""Current ledger row audit, bounded resumable scratch cache, no partial reports.

Original audit_plan and scientific row validators are reused. Never import
offline cursor state, never mutate a source ledger. A busy WAL or changed
generation refuses this turn. Only complete reports can enter calibration.
"""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import os
import sqlite3
import time

from core.team_identity import digest
from hybrid_engine import runtime_audit_plan as plan
from hybrid_engine import prediction_audit,forecast_error_review
from hybrid_engine import runtime_cohort_sqlite as storage
from hybrid_engine import runtime_live_cohort,runtime_cohort_cache
from hybrid_engine.runtime_live_cohort import Generation
from hybrid_engine.runtime_incremental_audit import (
    dependencies,ledger_pin,file_stamp,IntegrityRefused,verified_source)
from hybrid_engine.data import Abstain,local_path
from hybrid_engine import runtime_live_evidence
from unittest.mock import patch
from collections import OrderedDict

class AuditDeferred(Abstain):
    pass

def ledger_identity(path):
    try:return (ledger_pin(path),file_stamp(path))
    except IntegrityRefused as exc:raise ValueError(str(exc)) from None

def implementation():
    # Cache invalidated across any accepted V3 source-pin change.
    from hybrid_engine.issue90_research import pins
    files=[Path(__file__),Path(plan.__file__),Path(prediction_audit.__file__),
           Path(forecast_error_review.__file__),Path(runtime_live_cohort.__file__),
           Path(runtime_cohort_cache.__file__),Path(storage.__file__),Path(runtime_live_evidence.__file__)]
    return digest(dict(science=pins(),adapter={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}))

def key_for(scope,p,refs):
    return digest(dict(scope=scope,snapshot_sha256=digest(p),assets=refs))

class VerifiedReader:
    """One bounded raw read per dependency while resident; canonical validation
    remains mandatory for newly audited rows. Scoped to the canary process."""
    def __init__(self,gen,root):
        self.gen=gen;self.root=root;self.pins={};self.cache=OrderedDict();self.size=0;self.hash_calls=0
    def raw_pin(self,name):
        if name not in self.pins:
            raw=self.gen.read_bytes(self.root/name,4*1024*1024)
            self.pins[name]=dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
            self.hash_calls+=1
            self.remember(name,raw)
        return self.pins[name]
    def remember(self,name,raw):
        old=self.cache.pop(name,None)
        if old is not None:self.size-=len(old)
        while self.cache and self.size+len(raw)>32*1024**2:
            _,v=self.cache.popitem(last=False);self.size-=len(v)
        self.cache[name]=raw;self.size+=len(raw)
    def read(self,ref):
        name=ref["file"]
        if Path(name).name!=name:raise ValueError("AUDIT_ASSET_PATH")
        self.raw_pin(name)
        raw=self.cache.get(name)
        if raw is None:
            raw=self.gen.read_bytes(self.root/name,4*1024**2)
            if dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())!=self.pins[name]:
                raise ValueError("LIVE_AUDIT_RAW_PIN_CHANGED")
            self.hash_calls+=1;self.remember(name,raw)
        else:self.cache.move_to_end(name)
        body=json.loads(raw)
        if digest(body)!=ref["sha256"]:raise ValueError("AUDIT_ASSET_PIN")
        return body

class LiveAudit:
    def __init__(self,directory,ledger,assets,*,slice_seconds=35,historical=None):
        self.root=local_path(directory);self.ledger=local_path(ledger);self.assets=local_path(assets)
        if any(self.root==p or p in self.root.parents or self.root in p.parents for p in (self.ledger.parent,self.assets)):
            raise ValueError("LIVE_AUDIT_SCRATCH_OVERLAP")
        if not self.root.is_dir():raise ValueError("LIVE_AUDIT_SCRATCH_REQUIRED")
        if not 10<=slice_seconds<=60:raise ValueError("LIVE_AUDIT_SLICE_RANGE")
        self.slice=slice_seconds;self.historical=historical
        self.scope=digest(dict(implementation=implementation(),ledger=str(self.ledger),assets=str(self.assets)))
        self.cache=self.root/("audit-"+self.scope+".sqlite")
        self.last=None

    def read_cache(self):
        if not self.cache.exists():return {}
        with closing(storage.connect(self.cache)) as con:
            con.execute("BEGIN")
            if con.execute("SELECT count(*) FROM records").fetchone()[0]>4096:
                raise ValueError("LIVE_AUDIT_CACHE_LIMIT")
            rows={}
            for key,raw,pin in con.execute("SELECT key,raw,sha FROM records WHERE kind='row'"):
                value=storage.unpack((raw,pin))
                if value["key"]!=key:raise ValueError("LIVE_AUDIT_CACHE_KEY")
                rows[key]=value
            return rows

    def save(self,rows):
        if not rows:return
        entries=[storage.pack("row",key,v) for key,v in rows.items()]
        size=sum(len(e[2]) for e in entries)
        if len(entries)>4096 or size>64*1024**2:raise ValueError("LIVE_AUDIT_CACHE_LIMIT")
        fs=os.statvfs(self.root)
        if fs.f_bavail*fs.f_frsize<storage.RESERVE+2*size:raise ValueError("LIVE_AUDIT_CACHE_RESERVE")
        with closing(storage.connect(self.cache,write=True)) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS records(kind TEXT NOT NULL,key TEXT NOT NULL,raw BLOB NOT NULL,sha TEXT NOT NULL,PRIMARY KEY(kind,key)) WITHOUT ROWID")
            con.executemany("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET raw=excluded.raw,sha=excluded.sha",entries)
            # Remove only derived rows outside this current generation.
            keep=set(rows)
            old=con.execute("SELECT key FROM records WHERE kind='row'").fetchall()
            con.executemany("DELETE FROM records WHERE kind='row' AND key=?",[(k,) for (k,) in old if k not in keep])
            con.commit()

    def run(self):
        self.last=None
        start=time.monotonic()
        before=ledger_identity(self.ledger)
        p=plan.prepare(self.ledger,assets_directory=self.assets)
        if p["before"]!=before[0] or p["integrity"]!="ok":raise ValueError("LIVE_AUDIT_LEDGER_GENERATION")
        gen=Generation(SimpleNamespace(root=self.assets))
        gen.entries(self.assets)
        old=self.read_cache();current={};jobs=[]
        for pos,snapshot in p["jobs"]:
            refs=[]
            for name,pin in dependencies(snapshot):
                if Path(name).name!=name:raise ValueError("AUDIT_ASSET_PATH")
                fp=gen.stamp(self.assets/name)
                if fp is None or fp[0]>4*1024*1024:raise ValueError("LIVE_AUDIT_ASSET_MISSING_OR_LIMIT")
                refs.append([name,pin,fp])
            key=key_for(self.scope,snapshot,refs)
            if key in old:current[key]=old[key]
            jobs.append((pos,snapshot,key))
        new=0;reused=0;transferred=0;complete=True
        reader=VerifiedReader(gen,self.assets)
        # Previously committed transferred rows bind exact asset metadata AND
        # original raw pins. Restore just those verified dependency pins.
        if self.historical is not None:
            for pos,snapshot,key in jobs:
                value=current.get(key)
                if value is None:continue
                imported=value.get("historical_raw_pins")
                if imported is None:continue
                expected_row=self.historical.row(snapshot)
                if (expected_row is None or set(imported)!={name for name,pin in dependencies(snapshot)}
                    or any(value[k]!=expected_row[k] for k in ("source_audit","input_profile","calibration_inputs"))):
                    raise ValueError("LIVE_AUDIT_IMPORTED_ROW_BINDING")
                for name,rawpin in imported.items():
                    if rawpin!=self.historical.expected(name):raise ValueError("LIVE_AUDIT_IMPORTED_PIN")
                    reader.pins[name]=rawpin
        for pos,snapshot,key in jobs:
            row=p["rows"][pos]
            value=current.get(key)
            if value is None:
                if time.monotonic()-start>=self.slice-8:
                    complete=False;break
                historical=self.historical.row(snapshot) if self.historical is not None else None
                rawpins={}
                if historical is not None:
                    for name,pin in dependencies(snapshot):
                        expected=self.historical.expected(name)
                        if expected is None or reader.raw_pin(name)!=expected:
                            historical=None;break
                        rawpins[name]=expected
                        # Check between files as well as rows; never publish
                        # an incompletely transferred row.
                        if time.monotonic()-start>=self.slice-8:
                            complete=False;break
                    if not complete:break
                if historical is not None:
                    value=dict(key=key,snapshot_sha256=digest(snapshot),
                        **{k:deepcopy(historical[k]) for k in ("source_audit","input_profile","calibration_inputs")},
                        historical_raw_pins=rawpins)
                    transferred+=1
                else:
                    # Original science is unchanged. Patch only in this
                    # dedicated, synchronous canary process; never in a bot.
                    def assets(directory):
                        if Path(directory)!=self.assets:raise ValueError("LIVE_AUDIT_READER_SCOPE")
                        return reader
                    with patch.object(prediction_audit,"Assets",assets),patch.object(forecast_error_review,"Assets",assets):
                        audit=prediction_audit.audit_snapshot(snapshot,self.assets)
                        if not verified_source(audit,digest(snapshot)):raise ValueError("LIVE_AUDIT_SOURCE_NOT_VERIFIED")
                        profile=forecast_error_review.input_profile(snapshot,self.assets,source_audit=audit)
                        prepared=reader.read(snapshot["prepared_asset"])
                    inputs=dict(inputs_available_max_utc=snapshot["source_data_time_utc"],
                        model_fit_cutoff_utc=snapshot["parameter_fit_cutoff_utc"],
                        model_training_ids=list(prepared["payload"]["model"]["training_ids"]),
                        prepared_artifact_sha256=snapshot["prepared_artifact_sha256"])
                    value=dict(key=key,snapshot_sha256=digest(snapshot),source_audit=audit,input_profile=profile,calibration_inputs=inputs)
                current[key]=value;new+=1
            else:reused+=1
            if value["snapshot_sha256"]!=digest(snapshot) or not verified_source(value["source_audit"],digest(snapshot)):
                raise ValueError("LIVE_AUDIT_CACHE_BINDING")
            row.update({k:deepcopy(value[k]) for k in ("source_audit","input_profile","calibration_inputs")})
        generation=gen.verify()
        if ledger_identity(self.ledger)!=before:raise ValueError("LIVE_AUDIT_LEDGER_CHANGED")
        self.save(current)
        elapsed=round(time.monotonic()-start,3)
        self.last=dict(status="LIVE_AUDIT_FINALIZING" if complete else "LIVE_AUDIT_DEFERRED",
            generation_sha256=generation,ledger_sha256=before[0],new_rows=new,reused_rows=reused,
            completed_native_rows=len(current),total_native_rows=len(jobs),seconds=elapsed,
            transferred_rows=transferred,unique_raw_pins=len(reader.pins),raw_hash_calls=reader.hash_calls,
            physical_reads=gen.reads,physical_bytes=gen.bytes,
            integrity_mode="HISTORICAL_RAW_PIN_REVALIDATED_OR_NATIVE_SCIENCE_PLUS_CURRENT_METADATA")
        if not complete:raise AuditDeferred("LIVE_AUDIT_DEFERRED")
        result=plan.finish(self.ledger,p,p["rows"],assets_directory=self.assets)
        if (ledger_identity(self.ledger)!=before or gen.verify()!=generation or
            not result["database_bytes_unchanged"] or result["performance_status"]!="READ_ONLY_NATIVE_VERIFIED"):
            raise ValueError("LIVE_AUDIT_FINAL_GENERATION_CHANGED")
        if time.monotonic()-start>self.slice:
            raise AuditDeferred("LIVE_AUDIT_SLICE_EXCEEDED")
        self.last.update(status="LIVE_AUDIT_COMPLETE",seconds=round(time.monotonic()-start,3))
        return result
