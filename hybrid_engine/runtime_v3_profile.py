"""Read-only timing probe of the expensive V3 components on an admitted copy.

Not a V3 candidate publication, not a rerun of first_turn, and not a proof
of live latency. No source collection, no re-copy, no plan/model changes.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import time
from pathlib import Path
from unittest.mock import patch

from hybrid_engine.data import local_path
from hybrid_engine.adaptive_data import FeatureStore
from hybrid_engine.archive_audit import audit_ledger,file_sha
from hybrid_engine import nba_dynamic, prediction_audit, forecast_error_review
from hybrid_engine.runtime_reports import RuntimeLedgerReports


def safe_reason(exc):
    s=str(exc)
    return s if s and len(s)<128 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789" for c in s) else type(exc).__name__


def validate(root,expected):
    root=local_path(root)
    p=root/"snapshot.json"
    if p.is_symlink() or p.stat().st_size>32*1024**2:raise ValueError("PROFILE_SNAPSHOT_SIZE")
    raw=p.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=expected or (root/"snapshot.sha256").read_text().strip()!=expected:
        raise ValueError("PROFILE_SNAPSHOT_PIN")
    snap=json.loads(raw)
    report=json.loads((root/"first-turn.json").read_text())
    identity=report["runtime"]["identity"]
    data=root/"data"
    if (snap["status"]!="CONSISTENT_COMPONENT_SNAPSHOT_PASS" or report["status"]!="OFFLINE_FIRST_TURN_OBSERVED"
        or identity["application_data_root"]!=str(data) or identity["workspace"]!=str(root/"segment")
        or identity["entry_profile"]!="OFFLINE_FIRST_TURN_NO_POLLING"
        or identity["baseline_sha"]!=snap["p0"]["baseline_sha256"]):
        raise ValueError("PROFILE_ISOLATED_COPY_REQUIRED")
    db=local_path(data/"live-nba/nba-hybrid.sqlite")
    if not db.is_file():raise ValueError("PROFILE_LEDGER_MISSING")
    return data,db,report,snap


def measure(name,fn,emit,records):
    start=time.perf_counter()
    try:
        value=fn()
    except Exception as exc:
        row=dict(phase=name,status="REFUSED",reason=safe_reason(exc),seconds=round(time.perf_counter()-start,3))
        value=None
    else:
        row=dict(phase=name,status="RETURNED",seconds=round(time.perf_counter()-start,3))
    records.append(row);emit(row)
    return value


def probe(root,expected,year,emit):
    data,db,old,snap=validate(root,expected)
    before=file_sha(db)
    cutoff=old["runtime"]["stages"]["issue90"]["started_at_utc"]
    if type(cutoff) is not int or not 0<cutoff<=int(time.time()):
        raise ValueError("PROFILE_CUTOFF")
    # Avoid FeatureStore.__init__ mkdir and all ingestion/fetch methods.
    store=FeatureStore.__new__(FeatureStore)
    store.root=local_path(data/"adaptive-v2/inputs")
    store.native=store.root/"native"
    store.boxes=store.root/"boxes"
    store.roots=(local_path(data/"live-nba/assets"),store.native)
    def deny(*args,**kwargs):raise ValueError("PROFILE_NETWORK_FORBIDDEN")
    store.fetcher=deny
    records=[];nested={}
    def wrap(name,fn):
        def timed(*args,**kwargs):
            start=time.perf_counter()
            try:return fn(*args,**kwargs)
            finally:
                r=nested.setdefault(name,dict(calls=0,seconds=0.0,max_seconds=0.0))
                delta=time.perf_counter()-start;r["calls"]+=1;r["seconds"]+=delta;r["max_seconds"]=max(r["max_seconds"],delta)
        return timed
    # Explicitly time the original audit functions without caching or changing
    # returns/exceptions. Nested times overlap and must not be added together.
    with ExitStack() as stack:
        stack.enter_context(patch.object(prediction_audit,"audit_snapshot",wrap("audit_snapshot",prediction_audit.audit_snapshot)))
        stack.enter_context(patch.object(forecast_error_review,"input_profile",wrap("input_profile",forecast_error_review.input_profile)))
        stack.enter_context(patch.object(prediction_audit.Assets,"read",wrap("asset_read",prediction_audit.Assets.read)))
        stack.enter_context(patch.object(store,"read_source",wrap("feed_read_source",store.read_source)))
        cohort=measure("feature_store_cohort",lambda:store.cohort("NBA",year,cutoff),emit,records)
        if cohort is not None:
            model=measure("nba_dynamic_fit",lambda:nba_dynamic.fit(cohort,cutoff_utc=cutoff),emit,records)
            del model,cohort
        else:records.append(dict(phase="nba_dynamic_fit",status="WAITING_UPSTREAM",seconds=None))
        audit=measure("archive_audit_ledger",lambda:audit_ledger(db,assets_directory=data/"live-nba/assets"),emit,records)
        audited=None if audit is None else audit.get("snapshots_examined")
        del audit
        labels=measure("settled_labels_read",lambda:RuntimeLedgerReports(db).read("NBA",settled_only=True,summarize=False),emit,records)
        label_status=None if labels is None else labels.get("status")
        del labels
    after=file_sha(db)
    return dict(status="V3_COMPONENT_PROFILE_OBSERVED",scope="POST_FIRST_TURN_COPY_COMPONENTS_NOT_EXACT_V3_TICK_REPLAY",
        snapshot_sha256=expected,cutoff_utc=cutoff,season_start_year=year,phases=records,
        nested_overlapping_timings={k:{**v,"seconds":round(v["seconds"],3),"max_seconds":round(v["max_seconds"],3)} for k,v in nested.items()},
        audited_snapshots=audited,label_status=label_status,ledger_bytes_unchanged=before==after,
        ledger_matches_original_snapshot=before==snap["sqlite"]["sha256"],
        previous_v3_seconds=old["runtime"]["stages"]["issue90"]["work_seconds"],
        provider_queries=0,production_changed=False,polling_started=False)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True)
    p.add_argument("--snapshot-sha",required=True)
    p.add_argument("--season",type=int,required=True)
    a=p.parse_args()
    def emit(value):print(json.dumps(value,sort_keys=True),flush=True)
    # Guard direct Python network/child-process paths. Never dispatch providers.
    import sys
    def guard(event,args):
        if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr",
                     "socket.sendto","subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("PROFILE_NETWORK_OR_CHILD_FORBIDDEN")
    sys.addaudithook(guard)
    emit(probe(a.snapshot,a.snapshot_sha,a.season,emit))


if __name__=="__main__":main()
