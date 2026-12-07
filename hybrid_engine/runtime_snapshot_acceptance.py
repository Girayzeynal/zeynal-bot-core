"""Read-only snapshot and one-shot, offline NBA research acceptance.

Never starts Telegram polling, never changes source archives. Copy the current
sealed segment generation with its original baseline pin; SQLite backup is a
separate transaction. Reject mismatched or missing referenced assets. This is
NOT a global atomic snapshot of all leagues or an authenticated Telegram E2E.
"""
import argparse
import asyncio
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from types import SimpleNamespace

from core.team_identity import digest
from hybrid_engine.p0_segment_storage import (
    NativeP0Archive, StorageRefused, _stream_pin, _read, _native_inventory, _CONTROL)
from hybrid_engine.p0_segment_provision import held_existing_lock
from hybrid_engine.data import local_path
from hybrid_engine.snapshot_input_batches import copy_batches, diagnose, exclusive, SnapshotDeferred

MAX_DB_BYTES=512*1024**2
ACTIVE_RELEASE="13bc02ce0837e97961acc66039238f820de4b1e9"


def fresh_path(value):
    p=local_path(value)
    if p.exists() or not p.parent.is_dir():raise ValueError("SNAPSHOT_FRESH_PATH_REQUIRED")
    return p


def write_new(path,body):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with path.open("xb") as out:
        out.write(body);out.flush();os.fsync(out.fileno())


def copy_pinned(source,target,expected=None):
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with target.open("xb") as out:
        row=_stream_pin(source,out);out.flush();os.fsync(out.fileno())
    if (expected is not None and row!=expected) or _stream_pin(target)!=row:
        raise ValueError("SNAPSHOT_CONTENT_PIN")
    return row


@contextmanager
def capture_lock(path,*,wait_seconds=120,progress=None):
    """Only retry contention on the real existing source lock, never replace it."""
    if type(wait_seconds) is not int or not 0<=wait_seconds<=120:
        raise ValueError("SNAPSHOT_LOCK_WAIT_RANGE")
    started=time.monotonic();attempts=0;last_report=-15.0
    while True:
        attempts+=1
        with ExitStack() as stack:
            try:stack.enter_context(held_existing_lock(path))
            except StorageRefused as exc:
                if str(exc)!="P0_CUTOVER_WRITER_ACTIVE":raise
                elapsed=time.monotonic()-started
                if elapsed>=wait_seconds:
                    raise SnapshotDeferred(dict(status="SNAPSHOT_SOURCE_LOCK_DEFERRED",
                        reason="LIVE_SEGMENT_LOCK_BUSY",lock_name=path.name,attempts=attempts,
                        waited_seconds=round(elapsed,3),retry_at_utc=int(time.time())+15,
                        resume_required=True,components_captured=False)) from None
                if progress and elapsed-last_report>=15:
                    progress(dict(status="SNAPSHOT_WAITING_SOURCE_LOCK",lock_name=path.name,
                                  attempts=attempts,waited_seconds=round(elapsed,3),wait_limit_seconds=wait_seconds))
                    last_report=elapsed
            else:
                yield dict(lock_attempts=attempts,lock_wait_seconds=round(time.monotonic()-started,3))
                return
        time.sleep(min(2.,max(0.,wait_seconds-(time.monotonic()-started))))


def clone_segment(source,target,pin,*,lock_wait_seconds=120,progress=None):
    source=local_path(source);target=fresh_path(target)
    if source==target or source in target.parents or target in source.parents:
        raise ValueError("SNAPSHOT_ROOT_OVERLAP")
    view=NativeP0Archive(source,pin)
    started=int(time.time())
    # Capture membership under the existing lock only. Source files are
    # append-only once sealed; verify their bytes during the unlocked copy.
    with capture_lock(source/".storage-cycle.lock",wait_seconds=lock_wait_seconds,progress=progress) as lock_report:
        rows,head,generation=view._load_sealed()
        sizes=_native_inventory(view.root)
        if set(sizes)!=set(rows) or any(sizes[k]!=v["size"] for k,v in rows.items()):
            raise ValueError("SNAPSHOT_UNSEALED_NATIVE")
        if any(view.active.iterdir()):raise ValueError("SNAPSHOT_PENDING_PUBLICATION")
        baseline=_read(source/"baseline.json",2*1024**2)
        if hashlib.sha256(baseline).hexdigest()!=pin:raise ValueError("SNAPSHOT_BASELINE_PIN")
        seals={p.name:_read(p,2*1024**2) for p in view.segments.iterdir()}
        if len(seals)!=generation or any(k!="segment-"+hashlib.sha256(v).hexdigest()+".json" for k,v in seals.items()):
            raise ValueError("SNAPSHOT_SEGMENT_PIN")
        try:control=_read(view.root/_CONTROL,32)
        except FileNotFoundError:control=None
        if control is not None and control.strip() and not control.strip().isdigit():
            raise ValueError("SNAPSHOT_CONTROL_INVALID")
        captured=int(time.time())
    target.mkdir(mode=0o700)
    for name in ("native/roster","native/receipts","active","segments"):
        (target/name).mkdir(mode=0o700,parents=True,exist_ok=True)
    write_new(target/"baseline.json",baseline)
    for k,v in seals.items():write_new(target/"segments"/k,v)
    for key,row in rows.items():
        copy_pinned(view.root/key,target/"native"/key,row)
        if key in view.baseline:(target/"native"/key).chmod(0o400)
    if control is not None:write_new(target/"native"/_CONTROL,control)
    copied=NativeP0Archive(target,pin)
    with copied.cycle():
        used,files,active,_,segments=copied.usage()
        if active or segments!=generation:raise ValueError("SNAPSHOT_SEGMENT_REOPEN")
    return dict(**lock_report,baseline_sha256=pin,sealed_head_sha256=head,generation=generation,
                native_files=files,incremental_bytes=used,capacity_bytes=copied.history_cap,
                captured_at_utc=captured,started_at_utc=started,
                copied_at_utc=int(time.time()),control_preserved=True)


def online_backup(source,target):
    source=local_path(source);target=fresh_path(target)
    if not stat.S_ISREG(source.lstat().st_mode):raise ValueError("SNAPSHOT_SQLITE_SOURCE")
    # Read-only WAL opening must not create new sidecars in the source tree.
    with source.open("rb") as f:header=f.read(100)
    if not header.startswith(b"SQLite format 3\x00"):raise ValueError("SNAPSHOT_SQLITE_HEADER")
    if header[18:20]==b"\x02\x02":
        for suffix in ("-wal","-shm"):
            p=Path(str(source)+suffix)
            if p.is_symlink() or not p.is_file():raise ValueError("SNAPSHOT_WAL_SIDECARS_REQUIRED")
    start=time.time();deadline=time.monotonic()+60
    def progress(status,remaining,total):
        if time.monotonic()>deadline or total*page_size>MAX_DB_BYTES:
            raise ValueError("SNAPSHOT_SQLITE_BACKUP_BUDGET")
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=3)) as src:
        src.execute("PRAGMA query_only=ON")
        page_size=src.execute("PRAGMA page_size").fetchone()[0]
        if src.execute("PRAGMA page_count").fetchone()[0]*page_size>MAX_DB_BYTES:
            raise ValueError("SNAPSHOT_SQLITE_BACKUP_BUDGET")
        # Fresh destination only; sqlite backup pins a coherent DB image.
        fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
        with closing(sqlite3.connect(target,timeout=3)) as dst:
            src.backup(dst,pages=128,progress=progress,sleep=.05)
            dst.execute("PRAGMA journal_mode=DELETE")
            if dst.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
                raise ValueError("SNAPSHOT_SQLITE_INTEGRITY")
    return dict(**_stream_pin(target),backup_started_at_utc=int(start),backup_completed_at_utc=int(time.time()),
                integrity="QUICK_CHECK_OK")


def copy_inputs(source,data,evidence,*,max_batches=None,progress=None):
    result=copy_batches(source,data,evidence,max_batches=max_batches,progress=progress)
    pins=result["original_file_pins"];feed_count=0;excluded=0
    # Preserve the original pinned feed wrappers. Remap paths only in the
    # independent working registry; never rewrite source feed files.
    feed_dir=evidence/"feeds"
    for f in sorted(feed_dir.glob("feed-*.json")):
        if f.stat().st_size>4096:raise ValueError("SNAPSHOT_FEED_SIZE")
        row=json.loads(f.read_text());ref=row["payload"]
        if digest(ref)!=row["sha256"]:raise ValueError("SNAPSHOT_FEED_PIN")
        key=digest(dict(league=ref["league"],year=ref["year"],fixtures=ref["fixtures_sha256"]))
        if f.stem!="feed-"+key:raise ValueError("SNAPSHOT_FEED_NAME_PIN")
        if ref["league"]!="NBA":excluded+=1;continue
        old=local_path(ref["path"])
        allowed=(source/"live-nba/assets",source/"adaptive-v2/inputs/native")
        if not any(old.is_relative_to(p) for p in allowed):
            raise ValueError("SNAPSHOT_FEED_SOURCE_OUTSIDE_NBA_SCOPE")
        relative=old.relative_to(source).as_posix()
        if relative not in pins:raise ValueError("SNAPSHOT_FEED_SOURCE_MISSING")
        copied=data/relative
        if digest(json.loads(copied.read_text()))!=ref["sha256"]:
            raise ValueError("SNAPSHOT_FEED_SOURCE_PIN")
        new=dict(ref,path=str(copied))
        target=data/"adaptive-v2/inputs"/f.name
        body=json.dumps(dict(payload=new,sha256=digest(new)),sort_keys=True).encode()
        if target.exists():
            if target.is_symlink() or target.read_bytes()!=body:raise ValueError("SNAPSHOT_REMAP_PIN")
        else:
            from hybrid_engine.p0_segment_storage import _insert_bytes
            _insert_bytes(target,body,evidence)
        feed_count+=1
    return dict(result,nba_feed_count=feed_count,non_nba_feeds_excluded=excluded)


def active_settings():
    matches=[]
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():continue
        try:
            args=(p/"cmdline").read_bytes().split(b"\0")
            if not any(x.endswith(b"main.py") for x in args) or b"--staging" not in args:continue
            env=dict(x.split(b"=",1) for x in (p/"environ").read_bytes().split(b"\0") if b"=" in x)
            if env.get(b"ZEYNAL_RELEASE_SHA")!=ACTIVE_RELEASE.encode() or env.get(b"ZEYNAL_NBA_P0_SEGMENT_ENABLED")!=b"1":continue
            index=args.index(b"--data-directory")
            matches.append(dict(pid=int(p.name),source_data=os.fsdecode(args[index+1]),
                workspace=os.fsdecode(env[b"ZEYNAL_NBA_P0_SEGMENT_WORKSPACE"]),
                pin=env[b"ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256"].decode()))
        except (OSError,ValueError,KeyError,IndexError):continue
    if len(matches)!=1:raise ValueError("SNAPSHOT_ACTIVE_PROCESS_IDENTITY_UNVERIFIED")
    return matches[0]


def prepare(source_data,source_workspace,pin,dest,*,resume=False,max_batches=None,progress=None,lock_wait_seconds=120):
    source_data=local_path(source_data);source_workspace=local_path(source_workspace);dest=local_path(dest)
    for p in (source_data,source_workspace):
        if p==dest or p in dest.parents or dest in p.parents:raise ValueError("SNAPSHOT_ROOT_OVERLAP")
    if not re.fullmatch("[0-9a-f]{64}",pin):raise ValueError("SNAPSHOT_EXPLICIT_BASELINE_PIN")
    if not resume:
        fresh_path(dest);dest.mkdir(mode=0o700)
    elif not dest.is_dir() or not (dest/"intent.json").is_file():
        raise ValueError("SNAPSHOT_RESUME_INTENT_REQUIRED")
    with exclusive(dest/"prepare.lock"):
        if (dest/"snapshot.json").exists() or (dest/"first-turn.started").exists():
            raise ValueError("SNAPSHOT_ALREADY_FINALIZED")
        data=dest/"data";evidence=dest/"evidence"
        component=dest/"components.json"
        scope=dict(source_data=str(source_data),source_workspace=str(source_workspace),baseline_sha256=pin)
        intent=dest/"intent.json"
        intent_body=json.dumps(scope,sort_keys=True,separators=(",",":")).encode()
        if resume:
            if intent.is_symlink() or intent.read_bytes()!=intent_body or (dest/"intent.sha256").read_text().strip()!=hashlib.sha256(intent_body).hexdigest():
                raise ValueError("SNAPSHOT_RESUME_SCOPE_MISMATCH")
        else:
            write_new(intent,intent_body)
            write_new(dest/"intent.sha256",(hashlib.sha256(intent_body).hexdigest()+"\n").encode())
        if resume and component.is_file():
            raw=component.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=(dest/"components.sha256").read_text().strip():
                raise ValueError("SNAPSHOT_COMPONENT_PIN")
            c=json.loads(raw)
            if c["scope"]!=scope:raise ValueError("SNAPSHOT_RESUME_SCOPE_MISMATCH")
            p0=c["p0"];db=c["sqlite"]
            if _stream_pin(data/"live-nba/nba-hybrid.sqlite")!={k:db[k] for k in ("size","sha256")}:
                raise ValueError("SNAPSHOT_LEDGER_PIN")
            copied=NativeP0Archive(dest/"segment",pin)
            with copied.cycle():
                _,head,generation=copied._load_sealed()
                if head!=p0["sealed_head_sha256"] or generation!=p0["generation"]:
                    raise ValueError("SNAPSHOT_SEGMENT_HEAD_CHANGED")
        else:
            # A busy source lock leaves only intent metadata; no partial
            # component can be mistaken for an admitted snapshot.
            if any(p.exists() or p.is_symlink() for p in (data,evidence,dest/"segment",component,dest/"components.sha256")):
                raise ValueError("SNAPSHOT_PARTIAL_COMPONENTS_NEW_DESTINATION_REQUIRED")
            p0=clone_segment(source_workspace,dest/"segment",pin,
                             lock_wait_seconds=lock_wait_seconds,progress=progress)
            data.mkdir(mode=0o700);evidence.mkdir(mode=0o700)
            (data/"live-nba").mkdir(mode=0o700)
            db=online_backup(source_data/"live-nba/nba-hybrid.sqlite",data/"live-nba/nba-hybrid.sqlite")
            raw=json.dumps(dict(scope=scope,p0=p0,sqlite=db),sort_keys=True,separators=(",",":")).encode()
            write_new(component,raw)
            write_new(dest/"components.sha256",(hashlib.sha256(raw).hexdigest()+"\n").encode())
        inputs=copy_inputs(source_data,data,evidence,max_batches=max_batches,progress=progress)
        from hybrid_engine.runtime_confirmed_nba import read_confirmed_runtime
        from hybrid_engine.prediction_audit import Assets
        rows=read_confirmed_runtime(data/"live-nba/nba-hybrid.sqlite")
        assets=Assets(data/"live-nba/assets")
        seen=set()
        for entry in rows:
            s=entry["snapshot"]
            for ref in (s["input_asset"],s["prepared_asset"],*s["source_assets"]):
                if (ref["file"],ref["sha256"]) not in seen:
                    assets.read(ref);seen.add((ref["file"],ref["sha256"]))
        report=dict(status="CONSISTENT_COMPONENT_SNAPSHOT_PASS",scope="NBA_ONLY_COMPONENT_SNAPSHOTS_NOT_GLOBAL_TRANSACTION",
                    p0=p0,sqlite=db,inputs=inputs,confirmed_originals=len(rows),verified_asset_refs=len(seen),
                    provider_queries=0,source_archives_modified=False,production_changed=False,polling_started=False)
        payload=json.dumps(report,sort_keys=True,separators=(",",":")).encode()
        write_new(dest/"snapshot.json",payload)
        write_new(dest/"snapshot.sha256",(hashlib.sha256(payload).hexdigest()+"\n").encode())
        return {**{k:v for k,v in report.items() if k!="inputs"},
                "inputs":{k:v for k,v in inputs.items() if k!="original_file_pins"},
                "snapshot_sha256":hashlib.sha256(payload).hexdigest()}


async def first_turn(dest):
    """Use actual workers on the copied data; source-dependent work may abstain."""
    from hybrid_engine.adaptive_worker import AdaptiveWorker
    from hybrid_engine.issue90_research import Research
    from hybrid_engine.research_diagnostics import ObservedResearch,ResearchCycle
    from hybrid_engine.current_assessment import CurrentAssessments,nba_p0_archive_assessment
    from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
    from hybrid_engine.p0_automatic_sources import SharedRosterCache,P0AutomaticSources
    from hybrid_engine.data_agent_live import LiveDataAgent
    from hybrid_engine.p0_background import P0Background
    from hybrid_engine.operational_identity import install_runtime,research_lines
    from hybrid_engine.runtime_identity import describe
    from hybrid_engine.isolated_execution import IsolatedExecutor,background_task
    from live_analysis_ledger import LiveAnalysisLedger
    root=local_path(dest);data=root/"data"
    raw=(root/"snapshot.json").read_bytes()
    if hashlib.sha256(raw).hexdigest()!=(root/"snapshot.sha256").read_text().strip():
        raise ValueError("SNAPSHOT_REPORT_PIN")
    snap=json.loads(raw);pin=snap["p0"]["baseline_sha256"]
    if snap["status"]!="CONSISTENT_COMPONENT_SNAPSHOT_PASS":raise ValueError("SNAPSHOT_REQUIRED")
    if _stream_pin(data/"live-nba/nba-hybrid.sqlite")!={k:snap["sqlite"][k] for k in ("size","sha256")}:
        raise ValueError("SNAPSHOT_LEDGER_PIN")
    for key,expected in snap["inputs"]["original_file_pins"].items():
        relative=Path(key)
        if relative.is_absolute() or ".." in relative.parts:raise ValueError("SNAPSHOT_INPUT_PATH")
        is_feed=relative.parent==Path("adaptive-v2/inputs") and relative.name.startswith("feed-")
        target=root/"evidence/feeds"/relative.name if is_feed else data/relative
        if _stream_pin(target)!=expected:raise ValueError("SNAPSHOT_INPUT_PIN")
    # Recheck the captured segment chain; its baseline pin alone is not a head pin.
    sealed=NativeP0Archive(root/"segment",pin)
    with sealed.cycle():
        _,head,generation=sealed._load_sealed()
        if head!=snap["p0"]["sealed_head_sha256"] or generation!=snap["p0"]["generation"]:
            raise ValueError("SNAPSHOT_SEGMENT_HEAD_CHANGED")
    # Single-use execution root. Never run against a live tree or overwrite
    # a previously captured acceptance result.
    write_new(root/"first-turn.started",str(int(time.time())).encode())
    os.chdir(data)
    for key in tuple(os.environ):
        if key in ("API_SPORTS_KEY","TELEGRAM_BOT_TOKEN","ZEYNAL_TEST_BOT_TOKEN") or "ODDS_API" in key or "API_BASKETBALL" in key:
            os.environ.pop(key,None)
    os.environ["PREDICTION_LEDGER_DB"]=str(data/"unused.sqlite")
    os.environ["ZEYNAL_NBA_P0_SEGMENT_ENABLED"]="1"
    os.environ["ZEYNAL_NBA_P0_SEGMENT_WORKSPACE"]=str(root/"segment")
    os.environ["ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256"]=pin
    os.environ["ZEYNAL_TEST_PROVIDER_QUOTA_HOLD"]="1"
    os.environ["ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS"]="1"
    os.environ["ZEYNAL_TEST_MARKET_AUTO_ENABLED"]="0"
    view=NativeP0Archive(root/"segment",pin)
    denied=[]
    def deny(*args,**kwargs):
        denied.append("SOURCE_FETCH_BLOCKED")
        raise ValueError("OFFLINE_ACCEPTANCE_NETWORK_FORBIDDEN")
    class OfflineAgent(LiveDataAgent):
        def __init__(self,*args,**kwargs):super().__init__(*args,fetcher=deny,**kwargs)
        def _native(self,provider,url):
            denied.append("P0_NATIVE_CACHE_MISS")
            return dict(provider=provider,source_url=url,status="OFFLINE_ACCEPTANCE_NETWORK_FORBIDDEN",actual_http_attempted=False)
        def _roster_get(self,url,**kwargs):
            denied.append("P0_ROSTER_CACHE_MISS")
            return dict(status="OFFLINE_ACCEPTANCE_NETWORK_FORBIDDEN",actual_http_attempted=False)
    nba=SimpleNamespace(ledger=LiveAnalysisLedger(data/"live-nba/nba-hybrid.sqlite"),assets=data/"live-nba/assets")
    worker=AdaptiveWorker(data/"adaptive-v2",nba=nba,fetcher=deny,research_directory=data/"new-v2-research")
    study=ObservedResearch(Research(data/"new-v3-research",worker))
    assess=CurrentAssessments(data/"new-assessment",worker,study,overtime_research=True)
    cycle=ResearchCycle(worker,study,assess)
    shared=SharedRosterCache(view.root/"roster")
    sources=P0AutomaticSources(view.root,shared,archive_view=view,agent_factory=OfflineAgent)
    def calculate(original,review):
        with view.cycle():
            return nba_p0_archive_assessment(view.root,review,original=original,live=True,
                release_sha=os.environ["ZEYNAL_RELEASE_SHA"],output=data/"new-p0-assessment",
                quotes=(),price_status="OFFLINE_ACCEPTANCE_NO_PRICE_REQUEST")
    p0=P0Background(nba.ledger,sources,calculate,lambda:os.environ["ZEYNAL_RELEASE_SHA"])
    warmup=NBAOvertimeWarmup(assess)
    state=dict(entry_profile="OFFLINE_FIRST_TURN_NO_POLLING",research_cycle=cycle,issue90_research=study,
               adaptive_v2_worker=worker,current_assessments=assess,nba_p0_background=p0,
               nba_p0_archive_root=str(view.root),p0_segment_startup=dict(baseline_sha256=pin))
    install_runtime(state,data);journal=state["operational_journal"];warmup.operational_journal=journal
    ident=state["operational_identity"]
    if not ident["release_verified"] or not ident["workspace_verified"]:
        raise ValueError("OFFLINE_FIRST_TURN_IDENTITY_UNVERIFIED")
    # Defense in depth for direct Python network/subprocess routes not using
    # injected fetchers. This is a process-local guard, not an OS sandbox.
    def audit(event,args):
        if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr",
                     "socket.sendto","subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            denied.append(event)
            raise PermissionError("OFFLINE_ACCEPTANCE_NETWORK_OR_CHILD_FORBIDDEN")
    sys.addaudithook(audit)
    loop=asyncio.get_running_loop();loop.set_default_executor(IsolatedExecutor())
    lags=[];done=False
    async def monitor():
        while not done:
            target=time.monotonic()+.1;await asyncio.sleep(.1)
            lags.append(max(0.,time.monotonic()-target))
    probe=asyncio.create_task(monitor())
    try:
        app=SimpleNamespace(bot_data=state)
        await background_task(cycle._stage("current_assessment",assess.tick,app))
        # Frozen membership, actual slice algorithm; no fixed 349 assumption.
        for index in range(260):
            result=await journal.periodic("overtime_history_verifier",warmup.tick,asynchronous=True,reporter=warmup.operational_report)
            if isinstance(result,dict) and result.get("status") in ("OPERATIONAL_STAGE_ERROR","DEFERRED_BACKOFF"):break
            if warmup.status!="ARCHIVE_CONTINUATION_PENDING":break
            if index%16==15:print("OFFLINE_OVERTIME_PROGRESS "+json.dumps(warmup.operational_report(),sort_keys=True),flush=True)
            await asyncio.sleep(.01)
        await journal.periodic("p0_prepare",p0.tick)
        await background_task(cycle._stage("adaptive_v2",worker.tick,app,asynchronous=True))
        await background_task(cycle._stage("issue90",study.tick,app))
    finally:
        done=True;await probe
    ordered=sorted(lags)
    timing=dict(samples=len(ordered),interval_ms=100,max_lag_ms=round(1000*max(ordered),2) if ordered else None,
        p95_lag_ms=round(1000*ordered[int(.95*(len(ordered)-1))],2) if ordered else None,
        above_250ms=sum(x>.25 for x in ordered),scope="OFFLINE_WORKER_LOOP_NOT_TELEGRAM_LATENCY")
    timing["proposed_gate"]="INSUFFICIENT_SAMPLES" if len(ordered)<20 else (
        "PASS" if timing["p95_lag_ms"]<=100 and timing["max_lag_ms"]<=250 else "LATENCY_BUDGET_EXCEEDED")
    result=dict(status="OFFLINE_FIRST_TURN_OBSERVED",runtime=describe(state,private=True),
        research=research_lines(state),overtime=warmup.operational_report(),loop_lag=timing,
        blocked_source_attempts=len(denied),actual_telegram_delivery_verified=False,production_changed=False,
        provider_queries=0,scope="NBA_COPY_ONLY_NO_LIVE_PUBLICATION")
    write_new(root/"first-turn.json",json.dumps(result,ensure_ascii=False,sort_keys=True).encode())
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination")
    parser.add_argument("--diagnose-only",action="store_true")
    parser.add_argument("--diagnose-content",action="store_true")
    parser.add_argument("--lock-wait-seconds",type=int,default=120)
    parser.add_argument("--resume",action="store_true")
    parser.add_argument("--max-copy-batches",type=int)
    parser.add_argument("--source-data");parser.add_argument("--source-workspace");parser.add_argument("--baseline-sha")
    parser.add_argument("--run-first-turn",action="store_true")
    args=parser.parse_args()
    explicit=[args.source_data,args.source_workspace,args.baseline_sha]
    try:
        if any(explicit) and not all(explicit):raise ValueError("SNAPSHOT_ALL_EXPLICIT_PATHS_REQUIRED")
        settings=dict(source_data=args.source_data,workspace=args.source_workspace,pin=args.baseline_sha) if all(explicit) else active_settings()
        if args.diagnose_only:
            print(json.dumps(dict(status="SNAPSHOT_INPUT_DIAGNOSIS",**diagnose(settings["source_data"],check_content=args.diagnose_content)),sort_keys=True),flush=True)
            return
        if not args.destination:raise ValueError("SNAPSHOT_DESTINATION_REQUIRED")
        def emit(report):print(json.dumps(report,ensure_ascii=False,sort_keys=True),flush=True)
        emit(prepare(settings["source_data"],settings["workspace"],settings["pin"],args.destination,
                     resume=args.resume,max_batches=args.max_copy_batches,progress=emit,lock_wait_seconds=args.lock_wait_seconds))
        if args.run_first_turn:emit(asyncio.run(first_turn(args.destination)))
    except SnapshotDeferred as exc:
        print(json.dumps(dict(exc.report,destination=args.destination,first_turn_started=False,
                              provider_queries=0,production_changed=False),sort_keys=True),flush=True)
        return 75
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error,RuntimeError) as exc:
        parser.exit(2,"SNAPSHOT_OR_FIRST_TURN_REFUSED: "+type(exc).__name__+" "+str(exc)[:400]+"\n")


if __name__=="__main__":raise SystemExit(main())
