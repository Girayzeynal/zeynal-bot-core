"""C1: compile the previously accepted 155-row native generation on UserLAnd.

No network, no provider requests, no publication or original archive writes.
Native audit cache is reused only through the existing generation validator.
Any changed baseline count refuses this acceptance; no truncation.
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

from hybrid_engine.compact_generation_reader import (
    AUDIT_COUNT, PIN_COUNT, MAX_BYTES, MAX_ROW, TABLES, FORMAT, LIMITS,
    CompactGeneration, encode, sha, digest, portable, table_pin, file_sha, science_pins)
from hybrid_engine.compact_v3_adapter import predict_compact, assert_parity
from hybrid_engine import nba_dynamic
from hybrid_engine.data import local_path, Abstain
from hybrid_engine.runtime_live_v3_canary import build_worker
from hybrid_engine.runtime_live_audit import LiveAudit, ledger_identity, key_for
from hybrid_engine.runtime_live_evidence import HistoricalRows, prior_witness, AUDIT_PIN, SNAPSHOT_PIN
from hybrid_engine.runtime_incremental_audit import dependencies, verified_source
from hybrid_engine.runtime_live_cohort import Generation
from hybrid_engine.forward_nba_results import read_confirmed
from hybrid_engine.snapshot_input_batches import exclusive
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
from types import SimpleNamespace
from hybrid_engine.p0_segment_storage import _rename_noreplace, _sync_dir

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

def publish_verified(pending, output, expected_sha):
    # Reuse the existing PRoot-safe, kernel-enforced no-replace publication.
    # Never hard-link or replace a previously accepted generation.
    _rename_noreplace(pending, output)
    _sync_dir(output.parent)
    _sync_dir(pending.parent)
    if pending.exists() or file_sha(output) != expected_sha:
        raise ValueError("COMPACT_ATOMIC_PUBLICATION_PIN")

def write_snapshot(path, tables, meta):
    """Fresh file only; never overwrite an admitted generation."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA cache_size=-2048")
            db.execute("PRAGMA mmap_size=0")
            db.execute("PRAGMA temp_store=FILE")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute("PRAGMA max_page_count=" + str(MAX_BYTES // page_size))
            for table in (*TABLES, "generation_manifest"):
                db.execute(f"CREATE TABLE {table}(k TEXT PRIMARY KEY, body BLOB NOT NULL, sha256 TEXT NOT NULL) WITHOUT ROWID")
            for table in TABLES:
                count = 0
                for key, value in tables[table]:
                    portable(key); portable(value)
                    raw = encode(value)
                    if len(raw) > MAX_ROW:
                        raise ValueError("COMPACT_ROW_SIZE_FAIL")
                    db.execute(f"INSERT INTO {table} VALUES(?,?,?)", (key, raw, sha(raw)))
                    count += 1
                    if count > LIMITS[table]:
                        raise ValueError("COMPACT_TABLE_COUNT_FAIL")
            manifest = dict(meta, tables={t: table_pin(db, t) for t in TABLES})
            portable(manifest)
            body = encode(manifest)
            db.execute("INSERT INTO generation_manifest VALUES(?,?,?)", ("manifest",body,sha(body)))
            db.commit()
            db.execute("PRAGMA optimize")
            db.execute("VACUUM")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("COMPACT_SQLITE_INTEGRITY_FAIL")
        if not 0 < path.stat().st_size <= MAX_BYTES:
            raise ValueError("COMPACT_30_MIB_LIMIT_FAIL")
        os.chmod(path, 0o400)
        with path.open("rb") as f:
            os.fsync(f.fileno())
        return dict(file_sha256=file_sha(path), manifest_sha256=sha(body),
                    size_bytes=path.stat().st_size)
    except BaseException:
        # Only this invocation's private output, never a source or old generation.
        for suffix in ("", "-journal", "-wal", "-shm"):
            p = Path(str(path)+suffix)
            if p.exists():
                p.unlink()
        raise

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

def compile_generation(data, workspace, old_snapshot, old_report, output, year):
    data = local_path(data); workspace = local_path(workspace)
    output = local_path(output)
    if output.exists() or output.is_symlink() or any(
        output == root or root in output.parents for root in (data, workspace)):
        raise ValueError("COMPACT_FRESH_OUTPUT_REQUIRED")
    if not output.parent.is_dir():
        raise ValueError("COMPACT_OUTPUT_PARENT")
    stage("HISTORICAL_EVIDENCE")
    historical = HistoricalRows(old_snapshot,old_report)
    stage("CANARY_LOCK")
    with exclusive(workspace/"canary.lock"):
        stage("NATIVE_AUDIT")
        originals, audit_rows, pins, report, audit_meta, ledger_before, asset_gen = verified_audit(data,workspace,historical)
        stage("COHORT_REFERENCE")
        cutoff = int(time.time())
        worker = build_worker(data, compare=False,
                              witness=prior_witness(workspace/"reference-1fa3db4.json"),
                              auto_reference=True)
        cohort = worker.store.cohort("NBA",year,cutoff)
        cohort_meta = worker.store.adapter.last
        if not cohort_meta["reference_parity"] or digest(cohort) != cohort_meta["cohort_sha256"]:
            raise ValueError("COMPACT_REFERENCE_COHORT_PARITY")
        stage("MODEL_FIT")
        model = nba_dynamic.fit(cohort,cutoff_utc=cutoff)
        stage("FIXTURE_LABEL_BINDING")
        fixtures = {}
        for entry in originals:
            p = entry["snapshot"]
            if (p["season"] != f"{year}/{year+1}" or not
                cutoff+PREMATCH_MINIMUM_LEAD_SECONDS < p["fixture_start_utc"] <= cutoff+36*3600):
                continue
            target = dict(league="NBA",season=p["season"],fixture_id=p["fixture_id"],
                          fixture_start_utc=p["fixture_start_utc"],
                          home_team_id=p["home"]["provider_id"],away_team_id=p["away"]["provider_id"],
                          provider_fixture_ids=p["provider_fixture_ids"])
            item = dict(target=target,original_snapshot_sha256=entry["snapshot_sha256"],
                        fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS",
                        original_generated_at_utc=p["prediction_generated_at_utc"])
            if target["fixture_id"] in fixtures:
                raise ValueError("COMPACT_DUPLICATE_FIXTURE")
            fixtures[target["fixture_id"]] = item
        if not fixtures:
            raise ValueError("COMPACT_NO_FUTURE_ORIGINAL_FIXTURE")
        labels = report["performance"]["forecasts"]
        if len({x["snapshot_sha256"] for x in labels}) != len(labels):
            raise ValueError("COMPACT_LABEL_DUPLICATE")
        if set(x["snapshot_sha256"] for x in labels) != set(k for k,v in audit_rows):
            raise ValueError("COMPACT_LABEL_AUDIT_BINDING")
        now = int(time.time())
        meta = dict(format=FORMAT, league="NBA", season=f"{year}/{year+1}", cutoff_utc=cutoff,
                    created_at_utc=now, science_pins=science_pins(),
                    native_source_verified_on_compiler=True, provider_queries=0,
                    audit_count=AUDIT_COUNT, native_pin_count=PIN_COUNT,
                    cohort_sha256=cohort_meta["cohort_sha256"],
                    source_cohort_generation_sha256=cohort_meta["generation_sha256"],
                    source_audit_generation_sha256=audit_meta["generation_sha256"],
                    source_ledger_sha256=ledger_before[0], historical_snapshot_sha256=SNAPSHOT_PIN,
                    historical_audit_semantic_sha256=AUDIT_PIN,
                    cohort_reference_mode=cohort_meta["reference_mode"], model_sha256=model["sha256"],
                    publication_enabled=False, source_scope="COMPILER_VERIFIED_COMPONENT_GENERATIONS")
        tables = dict(cohort_rows=((f"{i:08d}",v) for i,v in enumerate(cohort)),
                      audit_rows=audit_rows, source_pins=pins.items(), model_artifacts=[("NBA",model)],
                      fixture_inputs=fixtures.items(),
                      calibration_state=[("state",dict(status="NOT_CALIBRATED",publication_enabled=False,
                                                       label_count=len(labels),audit_observed_at_utc=report["observed_at_utc"]))]
                      + [("label-"+r["snapshot_sha256"],r) for r in labels])
        # Use a private staging directory; never expose the final path before parity.
        with tempfile.TemporaryDirectory(prefix=".compact-",dir=output.parent) as temp:
            pending = Path(temp)/"generation.sqlite"
            stage("SQLITE_COMPILE")
            receipt = write_snapshot(pending,tables,meta)
            stage("SQLITE_READER_AND_PARITY")
            with CompactGeneration(pending,expected_file_sha256=receipt["file_sha256"],
                                   expected_manifest_sha256=receipt["manifest_sha256"]) as reader:
                # Independent fit from SQLite at the same data cutoff. The real
                # wall-clock preparation stamp is excluded only from fit equivalence.
                refit = nba_dynamic.fit(reader.cohort(),cutoff_utc=cutoff)
                a,b = dict(model["payload"]),dict(refit["payload"])
                a.pop("prepared_at_utc");b.pop("prepared_at_utc")
                if a != b:
                    raise ValueError("COMPACT_REFIT_NUMERICAL_PARITY_FAIL")
                outcomes=[];blocked=[]
                for key, item in sorted(fixtures.items()):
                    at = int(time.time())
                    try:
                        original = nba_dynamic.predict(model,item["target"],cutoff_utc=at,
                                                       method="RQMC_HALTON_8D")
                        compact = predict_compact(reader,key,cutoff_utc=at)
                    except Abstain as exc:
                        blocked.append(dict(fixture_id=key,reason=str(exc)))
                        continue
                    sig = assert_parity(original,compact)
                    outcomes.append(dict(fixture_id=key,parity=True,scenarios=sig["scenarios"],
                                         model_sha256=sig["model_sha256"],sample_sha256=sig["sample_sha256"],
                                         mean=sig["mean"],std=sig["std"],winner=sig["winner"],
                                         markets=sig["markets"]))
                if not outcomes:
                    raise ValueError("COMPACT_NO_NUMERICAL_PARITY_FIXTURE")
            stage("SOURCE_STABILITY")
            if (ledger_identity(data/"live-nba/nba-hybrid.sqlite") != ledger_before or
                asset_gen.verify() != audit_meta["generation_sha256"]):
                raise ValueError("COMPACT_SOURCE_CHANGED_DURING_EXPORT")
            stage("ATOMIC_GENERATION_PUBLICATION")
            publish_verified(pending,output,receipt["file_sha256"])
        return dict(status="COMPACT_C1_C3_DEVICE_PASS",parity=True,refit_parity=True,
                    source_cohort_parity=True,scenarios=10000,size_limit_bytes=MAX_BYTES,
                    audit_rows=AUDIT_COUNT,source_pins=PIN_COUNT,cohort_rows=len(cohort),
                    cohort_sha256=meta["cohort_sha256"],model_sha256=model["sha256"],
                    output=str(output),provider_queries=0,publication_enabled=False,
                    production_changed=False,fly_memory_verified=False,
                    parity_scope="SAME_DEVICE_SAME_PINNED_MODEL_AND_CUTOFF",
                    fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS",
                    results=outcomes,blocked_fixtures=blocked,**receipt)

def main():
    home=Path.home()
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data",type=Path,default=home/"zeynal-test-isolated/data")
    p.add_argument("--workspace",type=Path,default=home/"zeynal-live-v3-canary")
    p.add_argument("--historical-snapshot",type=Path,default=home/"zeynal-first-turn-v3.PDom8x/snapshot")
    p.add_argument("--historical-audit",type=Path,default=home/"zeynal-first-turn-v3.PDom8x/v3-worker-accept.OP3VJg/verified-audit.json")
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--year",type=int,default=2026)
    args=p.parse_args()
    def deny(event,params):
        if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname",
                     "socket.gethostbyaddr","socket.sendto","subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("COMPACT_PROVIDER_OR_CHILD_FORBIDDEN")
    sys.addaudithook(deny)
    try:
        result=compile_generation(args.data,args.workspace,args.historical_snapshot,
                                  args.historical_audit,args.output,args.year)
        print(json.dumps(result,sort_keys=True,allow_nan=False),flush=True)
        return 0
    except BaseException as exc:
        reason=str(exc)
        print(json.dumps(dict(status="COMPACT_C1_C3_FAIL",parity=False,
            reason=reason if reason.isascii() and reason.replace("_","").isalnum() and len(reason)<120
            else "COMPACT_EXPORT_OR_EVIDENCE_FAILURE",
            error_type=type(exc).__name__,provider_queries=0,publication_enabled=False,
            production_changed=False,**failure_details(exc))),flush=True)
        return 2

if __name__=="__main__":
    raise SystemExit(main())
