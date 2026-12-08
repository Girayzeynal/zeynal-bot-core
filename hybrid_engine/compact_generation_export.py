"""UserLAnd-only compiler: native fit/audit, sealed inference-only package.

No raw cohort, audit rows, or individual native pin tables are exported.
The original V3 fitted wrapper is preserved byte-for-byte in canonical JSON.
"""
import argparse
import errno
import traceback
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace

from hybrid_engine.compact_generation_reader import (
    AUDIT_COUNT,PIN_COUNT,MAX_BYTES,MAX_MODEL,MAX_FIXTURE,MAX_CALIBRATION,
    MAX_MANIFEST,MAX_FIXTURES,TABLES,FORMAT,CompactGeneration,
    encode,sha,digest,portable,file_sha,science_pins,seal,read_key)
from hybrid_engine.compact_v3_adapter import predict_compact,assert_parity
from hybrid_engine import nba_dynamic
from hybrid_engine.data import local_path,Abstain
from hybrid_engine.runtime_live_v3_canary import build_worker
from hybrid_engine.runtime_live_audit import LiveAudit,ledger_identity,key_for
from hybrid_engine.runtime_live_evidence import HistoricalRows,prior_witness,AUDIT_PIN,SNAPSHOT_PIN
from hybrid_engine.runtime_incremental_audit import dependencies,verified_source
from hybrid_engine.runtime_live_cohort import Generation
from hybrid_engine.forward_nba_results import read_confirmed
from hybrid_engine.snapshot_input_batches import exclusive
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
from hybrid_engine.p0_segment_storage import _rename_noreplace,_sync_dir

_STAGE = "INITIALIZE"

def stage(name):
    global _STAGE
    _STAGE = name
    print(json.dumps(dict(stage=name),sort_keys=True),file=sys.stderr,flush=True)

def failure_details(exc):
    # Never echo exception strings, file paths or locals that may contain secrets.
    frames = traceback.extract_tb(exc.__traceback__)
    code = getattr(exc, "errno", None)
    return dict(stage=_STAGE, errno=code, errno_name=errno.errorcode.get(code),
                filename=Path(exc.filename).name if isinstance(getattr(exc,"filename",None),str) else None,
                frames=[dict(module=Path(f.filename).name,function=f.name,line=f.lineno)
                        for f in frames[-8:]])


def verified_audit(data, workspace, historical):
    ledger = data/"live-nba/nba-hybrid.sqlite"
    assets = data/"live-nba/assets"
    before = ledger_identity(ledger)
    originals = read_confirmed(ledger)
    if len(originals) != AUDIT_COUNT:
        raise ValueError("COMPACT_BASELINE_155_COUNT_CHANGED")
    audit = LiveAudit(workspace/"audit", ledger, assets, slice_seconds=60, historical=historical)
    report = audit.run()
    if (audit.last["status"] != "LIVE_AUDIT_COMPLETE" or
        audit.last["completed_native_rows"] != AUDIT_COUNT or
        report["issues"] or len(report["rows"]) != AUDIT_COUNT or
        report["performance_status"] != "READ_ONLY_NATIVE_VERIFIED" or
        not report["database_bytes_unchanged"]):
        raise ValueError("COMPACT_NATIVE_AUDIT_INCOMPLETE")
    # Rebind the already native-validated historical raw pins to current
    # metadata and the exact cache row. No path or stat identity is exported.
    gen = Generation(SimpleNamespace(root=assets))
    gen.entries(assets)
    cache = audit.read_cache()
    by_pin = {r["snapshot_sha256"]: r for r in report["rows"]}
    pins = {}; rows = []
    for entry in originals:
        p = entry["snapshot"]; sp = entry["snapshot_sha256"]
        refs = dependencies(p)
        fingerprints = []
        for name, pin in refs:
            fp = gen.stamp(assets/name)
            if fp is None:
                raise ValueError("COMPACT_NATIVE_ASSET_MISSING")
            fingerprints.append([name,pin,fp])
        cached = cache.get(key_for(audit.scope,p,fingerprints))
        historical_row = historical.row(p)
        row = by_pin.get(sp)
        if (not cached or not historical_row or not row or row["findings"] or
            not verified_source(row.get("source_audit"),sp) or
            any(cached[k] != row[k] or row[k] != historical_row[k]
                for k in ("source_audit","input_profile","calibration_inputs"))):
            raise ValueError("COMPACT_NATIVE_AUDIT_BINDING")
        rawpins = cached.get("historical_raw_pins") or {}
        if set(rawpins) != {name for name,pin in refs}:
            raise ValueError("COMPACT_RAW_PIN_CLOSURE")
        for name, pin in refs:
            raw = rawpins[name]
            if raw != historical.expected(name) or raw["size"] != gen.stamp(assets/name)[0]:
                raise ValueError("COMPACT_HISTORICAL_RAW_PIN")
            value = dict(raw_sha256=raw["sha256"], canonical_sha256=pin, size=raw["size"])
            if name in pins and pins[name] != value:
                raise ValueError("COMPACT_SOURCE_PIN_CONFLICT")
            pins[name] = value
        rows.append((sp,dict(audit=row,dependencies=refs)))
    if len(pins) != PIN_COUNT or gen.verify() != audit.last["generation_sha256"] or ledger_identity(ledger) != before:
        raise ValueError("COMPACT_NATIVE_GENERATION_OR_PIN_COUNT")
    return originals, rows, pins, report, dict(audit.last), before, gen


def write_package(directory,model,fixtures,meta,key):
    path=directory/"generation.sqlite"
    manifest_path=directory/"manifest.json"
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
    calibration=dict(status="NOT_CALIBRATED",parameters=None,publication_enabled=False)
    if not 0<len(fixtures)<=MAX_FIXTURES:raise ValueError("INFERENCE_FIXTURE_COUNT")
    with closing(sqlite3.connect(path)) as db:
        for pragma in ("journal_mode=DELETE","synchronous=FULL","cache_size=-2048","mmap_size=0","temp_store=FILE"):
            db.execute("PRAGMA "+pragma)
        page=db.execute("PRAGMA page_size").fetchone()[0]
        db.execute("PRAGMA max_page_count="+str((MAX_BYTES-1)//page))
        for t in TABLES:
            db.execute(f"CREATE TABLE {t}(k TEXT PRIMARY KEY,body BLOB NOT NULL,sha256 TEXT NOT NULL) WITHOUT ROWID")
        def put(t,k,v,limit):
            portable(k);portable(v);raw=encode(v)
            if len(raw)>limit:raise ValueError("INFERENCE_COMPONENT_SIZE")
            db.execute(f"INSERT INTO {t} VALUES(?,?,?)",(k,raw,sha(raw)))
        put("model_artifacts","NBA",model,MAX_MODEL)
        for k,v in sorted(fixtures.items()):put("fixture_inputs",k,v,MAX_FIXTURE)
        put("calibration_state","state",calibration,MAX_CALIBRATION)
        db.commit();db.execute("PRAGMA optimize");db.execute("VACUUM")
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
            raise ValueError("INFERENCE_SQLITE_INTEGRITY")
    body=dict(meta,file_sha256=file_sha(path),file_bytes=path.stat().st_size,
              fixture_count=len(fixtures),fixtures_sha256=digest([[k,digest(v)] for k,v in sorted(fixtures.items())]),
              calibration_sha256=digest(calibration))
    wrapper=seal(body,key);raw=encode(wrapper)
    if len(raw)>=MAX_MANIFEST or path.stat().st_size+len(raw)>=MAX_BYTES:
        raise ValueError("INFERENCE_5_MIB_LIMIT")
    fd=os.open(manifest_path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as f:f.write(raw);f.flush();os.fsync(f.fileno())
    os.chmod(path,0o400);os.chmod(manifest_path,0o400)
    with path.open("rb") as f:os.fsync(f.fileno())
    _sync_dir(directory)
    return dict(size_bytes=path.stat().st_size+len(raw),sqlite_bytes=path.stat().st_size,
                manifest_bytes=len(raw),file_sha256=body["file_sha256"],manifest_sha256=wrapper["sha256"])

def compile_generation(data,workspace,old_snapshot,old_report,output,year,key):
    data=local_path(data);workspace=local_path(workspace);output=local_path(output)
    if (output.exists() or output.is_symlink() or not output.parent.is_dir()
        or any(output==r or r in output.parents for r in (data,workspace))):
        raise ValueError("INFERENCE_FRESH_OUTPUT_REQUIRED")
    stage("HISTORICAL_EVIDENCE")
    historical=HistoricalRows(old_snapshot,old_report)
    stage("CANARY_LOCK")
    with exclusive(workspace/"canary.lock"):
        stage("NATIVE_AUDIT")
        originals,audit_rows,pins,report,audit_meta,ledger_before,asset_gen=verified_audit(data,workspace,historical)
        # Summarize the entire admitted evidence, without copying its raw rows.
        audit_sha=digest(sorted(audit_rows));pin_sha=digest(sorted(pins.items()))
        labels=report["performance"]["forecasts"]
        if len(labels)!=AUDIT_COUNT or {r["snapshot_sha256"] for r in labels}!={k for k,v in audit_rows}:
            raise ValueError("INFERENCE_LABEL_AUDIT_CLOSURE")
        label_sha=digest(sorted(labels,key=lambda r:r["snapshot_sha256"]))
        del audit_rows,pins,report,labels,historical
        stage("COHORT_REFERENCE")
        cutoff=int(time.time())
        worker=build_worker(data,compare=False,witness=prior_witness(workspace/"reference-1fa3db4.json"),auto_reference=True)
        cohort=worker.store.cohort("NBA",year,cutoff);cohort_meta=dict(worker.store.adapter.last)
        if not cohort_meta["reference_parity"] or digest(cohort)!=cohort_meta["cohort_sha256"]:
            raise ValueError("INFERENCE_COHORT_PARITY")
        stage("USERLAND_MODEL_FIT")
        model=nba_dynamic.fit(cohort,cutoff_utc=cutoff)
        cohort_count=len(cohort);del cohort,worker
        stage("FROZEN_FIXTURES")
        fixtures={}
        for entry in originals:
            p=entry["snapshot"]
            if (p["season"]!=f"{year}/{year+1}" or not
                cutoff+PREMATCH_MINIMUM_LEAD_SECONDS<p["fixture_start_utc"]<=cutoff+36*3600):continue
            target=dict(league="NBA",season=p["season"],fixture_id=p["fixture_id"],
                        fixture_start_utc=p["fixture_start_utc"],home_team_id=p["home"]["provider_id"],
                        away_team_id=p["away"]["provider_id"],provider_fixture_ids=p["provider_fixture_ids"])
            k=target["fixture_id"]
            if k in fixtures:raise ValueError("INFERENCE_DUPLICATE_FIXTURE")
            fixtures[k]=dict(target=target,original_snapshot_sha256=entry["snapshot_sha256"],
                original_generated_at_utc=p["prediction_generated_at_utc"],
                fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS")
        del originals
        if not fixtures:raise ValueError("INFERENCE_NO_FUTURE_ORIGINAL_FIXTURE")
        meta=dict(format=FORMAT,league="NBA",season=f"{year}/{year+1}",cutoff_utc=cutoff,
            created_at_utc=int(time.time()),science_pins=science_pins(),native_source_verified_on_compiler=True,
            provider_queries=0,publication_enabled=False,audit_count=AUDIT_COUNT,native_pin_count=PIN_COUNT,
            audit_sha256=audit_sha,source_pins_sha256=pin_sha,calibration_labels_sha256=label_sha,
            cohort_sha256=cohort_meta["cohort_sha256"],cohort_count=cohort_count,source_cohort_parity=True,
            source_ledger_sha256=ledger_before[0],model_sha256=model["sha256"],
            historical_snapshot_sha256=SNAPSHOT_PIN,historical_audit_sha256=AUDIT_PIN,
            source_scope="COMPILER_VERIFIED_COMPONENT_GENERATIONS")
        with tempfile.TemporaryDirectory(prefix=".inference-",dir=output.parent) as temp:
            pending=Path(temp)/"package";pending.mkdir(mode=0o700)
            stage("SQLITE_INFERENCE_COMPILE")
            receipt=write_package(pending,model,fixtures,meta,key)
            stage("EXACT_INFERENCE_PARITY")
            results=[];blocked=[]
            with CompactGeneration(pending,key=key) as reader:
                if reader.model()!=model:raise ValueError("INFERENCE_MODEL_ROUNDTRIP")
                for fid,item in sorted(fixtures.items()):
                    at=int(time.time())
                    try:
                        original=nba_dynamic.predict(model,item["target"],cutoff_utc=at)
                        compact=predict_compact(reader,fid,cutoff_utc=at)
                    except Abstain as exc:
                        blocked.append(dict(fixture_id=fid,reason=str(exc)));continue
                    sig=assert_parity(original,compact)
                    results.append(dict(fixture_id=fid,parity=True,scenarios=10000,
                        model_sha256=sig["model_sha256"],sample_sha256=sig["sample_sha256"],
                        mean=sig["mean"],std=sig["std"],winner=sig["winner"],markets=sig["markets"]))
            if not results:raise ValueError("INFERENCE_NO_NUMERICAL_PARITY_FIXTURE")
            stage("SOURCE_STABILITY")
            if (ledger_identity(data/"live-nba/nba-hybrid.sqlite")!=ledger_before
                or asset_gen.verify()!=audit_meta["generation_sha256"]):
                raise ValueError("INFERENCE_SOURCE_CHANGED_DURING_EXPORT")
            stage("ATOMIC_PACKAGE_PUBLICATION")
            _rename_noreplace(pending,output);_sync_dir(output.parent);_sync_dir(Path(temp))
            if pending.exists() or file_sha(output/"generation.sqlite")!=receipt["file_sha256"]:
                raise ValueError("INFERENCE_PUBLICATION_PIN")
        return dict(status="INFERENCE_C1_C3_DEVICE_PASS",parity=True,source_cohort_parity=True,
            scenarios=10000,audit_rows=AUDIT_COUNT,source_pins=PIN_COUNT,cohort_rows=cohort_count,
            cohort_exported=False,audit_rows_exported=False,individual_source_pins_exported=False,
            model_sha256=model["sha256"],size_limit_bytes=MAX_BYTES,output=str(output),
            fit_on_userland=True,fly_fit_required=False,provider_queries=0,publication_enabled=False,
            production_changed=False,fly_memory_verified=False,calibration_status="NOT_CALIBRATED",
            results=results,blocked_fixtures=blocked,**receipt)

def main():
    home=Path.home();p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=home/"zeynal-test-isolated/data")
    p.add_argument("--workspace",type=Path,default=home/"zeynal-live-v3-canary")
    p.add_argument("--historical-snapshot",type=Path,default=home/"zeynal-first-turn-v3.PDom8x/snapshot")
    p.add_argument("--historical-audit",type=Path,default=home/"zeynal-first-turn-v3.PDom8x/v3-worker-accept.OP3VJg/verified-audit.json")
    p.add_argument("--output",type=Path,required=True);p.add_argument("--key",type=Path,required=True)
    p.add_argument("--year",type=int,default=2026);args=p.parse_args()
    def deny(event,params):
        if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","socket.sendto",
                     "subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("INFERENCE_PROVIDER_OR_CHILD_FORBIDDEN")
    sys.addaudithook(deny)
    try:
        result=compile_generation(args.data,args.workspace,args.historical_snapshot,args.historical_audit,
                                  args.output,args.year,read_key(args.key))
        print(json.dumps(result,sort_keys=True,allow_nan=False),flush=True);return 0
    except BaseException as exc:
        reason=str(exc)
        print(json.dumps(dict(status="INFERENCE_C1_C3_FAIL",parity=False,
            reason=reason if reason.isascii() and reason.replace("_","").isalnum() and len(reason)<120
            else "INFERENCE_EXPORT_OR_EVIDENCE_FAILURE",error_type=type(exc).__name__,provider_queries=0,
            publication_enabled=False,production_changed=False,**failure_details(exc))),flush=True);return 2

if __name__=="__main__":raise SystemExit(main())
