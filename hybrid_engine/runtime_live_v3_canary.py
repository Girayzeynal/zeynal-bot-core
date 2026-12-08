"""Explicit current-data V3 canary, not production or polling.

The original registered Research implementation remains untouched. This
versioned subclass reuses its fit/admit/performance and mirrors its tick
with one injected audit reader and a resumable audit-deferred branch.
Publication is unconditionally disabled. No historical replay clock.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from core.team_identity import digest
from hybrid_engine import nba_dynamic,shadow_learning
from hybrid_engine.issue90_research import Research,POLICY,pins,reason
from hybrid_engine.adaptive_research import read_wrapper
from hybrid_engine.adaptive_worker import AdaptiveWorker,read_confirmed
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.europe_prematch import publication_lock
from hybrid_engine.runtime_cohort_cache import roots
from hybrid_engine.runtime_live_cohort import V3StoreView
from hybrid_engine.runtime_live_audit import LiveAudit,AuditDeferred,ledger_identity,implementation
from hybrid_engine.runtime_live_evidence import HistoricalRows,prior_witness
from hybrid_engine.research_diagnostics import ObservedResearch,ResearchCycle
from hybrid_engine.runtime_stage_state import StageJournal
from hybrid_engine.snapshot_input_batches import exclusive

CANARY_POLICY=dict(POLICY,operational_scope="CURRENT_GENERATION_READ_ONLY_CANARY_V1",publication_enabled=False)

def canary_pins():
    from hybrid_engine import runtime_live_cohort,runtime_live_audit
    return dict(original=pins(),adapters={Path(p).name:hashlib.sha256(Path(p).read_bytes()).hexdigest()
        for p in (__file__,runtime_live_cohort.__file__,runtime_live_audit.__file__)},audit_implementation=implementation())

def deny(*args,**kwargs):
    raise Abstain("CANARY_PUBLICATION_AND_PROVIDER_FORBIDDEN")

class ReadOnlyStore(V3StoreView):
    ingest=observe=acquire_boxes=deny

class AutoReferenceStore(ReadOnlyStore):
    """Only recompute the reference when the current generation invalidates
    the previously observed equivalence. Reuse this process's admitted memo."""
    def cohort(self,league,year,cutoff):
        rows=self.adapter.cohort(league,year,cutoff,compare=False,witness=self.witness)
        if self.adapter.last["reference_parity"]:return rows
        first=dict(self.adapter.last)
        rows=self.adapter.cohort(league,year,cutoff,compare=True)
        self.adapter.last.update(reference_mode="CURRENT_RECOMPUTE_AFTER_GENERATION_CHANGE",
            initial_selection_seconds=first["seconds"],initial_selection_physical_reads=first["physical_reads"],
            initial_selection_physical_bytes=first["physical_bytes"])
        return rows

class GenerationResearch(Research):
    def __init__(self,directory,worker,audit):
        super().__init__(directory,worker)
        self.audit=audit;self.audit_value=None;self.audit_deferred=False
        self.calls=dict(fit=0,audit=0);self.model=None
    def plan(self):
        path=self.root/"plan.json";source_pins=canary_pins()
        with publication_lock(self.root):
            if not path.exists():
                p=dict(policy=CANARY_POLICY,source_pins=source_pins,registered_at_utc=int(time.time()),
                    registration="LOCAL_CANARY_NO_PUBLICATION")
                publish_json(path,dict(payload=p,sha256=digest(p)))
        w=read_wrapper(path);p=w["payload"]
        if p["policy"]!=CANARY_POLICY or p["source_pins"]!=source_pins or not 0<p["registered_at_utc"]<=int(time.time()):
            raise ValueError("CANARY_PLAN_CHANGED")
        return w
    def fit(self,season):
        model,new=super().fit(season)
        if not new:raise Abstain("CANARY_FRESH_MODEL_REQUIRED")
        body=dict(model["payload"])
        if digest(body)!=model["sha256"]:raise ValueError("CANARY_MODEL_PIN")
        body.pop("prepared_at_utc")
        self.model=dict(sha256=digest(body),training_games=len(body["training_ids"]))
        self.calls["fit"]+=1
        return model,new
    capture=capture_shadow=deny
    def audit_for_calibration(self):
        if self.audit_deferred:raise AuditDeferred("LIVE_AUDIT_DEFERRED")
        if self.audit_value is None:
            try:self.audit_value=self.audit.run()
            except AuditDeferred:
                self.audit_deferred=True;raise
            self.calls["audit"]+=1
        return self.audit_value
    def tick(self):
        plan=self.plan();cases=[c for c in self.worker.cases() if c['code']=='NBA'];captures=[];now=int(time.time())
        for c in cases:self.admit(c,plan)
        latest={};calibrators={};state='CHECKED';shadow_captures=[]
        # Expensive audited calibration fits run at most once per six-hour slot.
        slot=now//21600
        saved={r['payload']['fixture']['canonical_id'] for r in self.registry.records()}
        shadow_saved={r['payload']['fixture']['canonical_id'] for r in self.shadow_registry.records()}
        ready=[c for c in cases if (c['target']['fixture_id'] not in saved and
                self.retry_after.get(('score',c['target']['fixture_id']),0)<=now) or
                (c['target']['fixture_id'] not in shadow_saved and self.retry_after.get(('shadow',c['target']['fixture_id']),0)<=now)]
        # Result-blind fair rotation: two unsupported early fixtures cannot
        # monopolize every later tick. The admission denominator stays intact.
        ready.sort(key=lambda c:(self.last_attempt.get(c['target']['fixture_id'],0),c['target']['fixture_start_utc'],c['target']['fixture_id']))
        score_queue = [c for c in ready if c['target']['fixture_id'] not in saved
                       and self.retry_after.get(('score',c['target']['fixture_id']),0)<=now]
        for c in score_queue[:2]:
            fid=c['target']['fixture_id'];self.last_attempt[fid]=now
            try:
                if c['target']['season'] not in latest:latest[c['target']['season']]=self.fit(c['target']['season'])[0]
                p,new=self.capture(c,latest[c['target']['season']],plan)
                captures.append(dict(fixture_id=c['target']['fixture_id'],status='ARCHIVED' if new else 'REPLAY',sha256=digest(p)))
            except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
                self.retry_after[('score',fid)]=now+300
                state='PARTIAL_ABSTAIN';captures.append(dict(fixture_id=c['target']['fixture_id'],status='ABSTAIN',reason=reason(exc),error_type=type(exc).__name__))
        # Shadow-only work has its own quota and cannot delay a due score.
        shadow_queue = [c for c in ready if c['target']['fixture_id'] not in shadow_saved
                        and self.retry_after.get(('shadow',c['target']['fixture_id']),0)<=now]
        for c in shadow_queue[:2]:
            fid=c['target']['fixture_id'];self.last_attempt.setdefault(fid,now)
            try:
                season=c['target']['season']
                md=c['snapshot']['model_digest'];scope=(md,season)
                ck=digest(dict(slot=slot,model=md,season=season));cp=self.root/('calibrator-'+ck+'.json')
                if cp.exists():calibrators[scope]=read_wrapper(cp)
                elif (slot,md,season) not in self.calibration_attempted:
                    self.calibration_attempted={key for key in self.calibration_attempted if key[0]==slot}
                    if len(self.calibration_attempted)>=128:raise Abstain('SHADOW_MODEL_SCOPE_BUDGET')
                    self.calibration_attempted.add((slot,md,season))
                    audit=self.audit_for_calibration()
                    try:
                        calibrators[scope]=shadow_learning.fit(audit,model_digest=md,season=season);publish_json(cp,calibrators[scope])
                    except Abstain:pass
                if scope in calibrators:
                    p,new=self.capture_shadow(c,calibrators[scope],plan)
                    shadow_captures.append(dict(fixture_id=c['target']['fixture_id'],status='ARCHIVED' if new else 'REPLAY',sha256=digest(p)))
                else:
                    self.retry_after[('shadow',fid)]=now+900
                    shadow_captures.append(dict(fixture_id=fid,status='ABSTAIN',reason='SHADOW_HUNDRED_NATIVE_SETTLED_ORIGINALS_REQUIRED'))
            except AuditDeferred as exc:
                self.calibration_attempted.discard((slot,md,season))
                self.retry_after[('shadow',fid)]=now+30
                state='PARTIAL_ABSTAIN';shadow_captures.append(dict(fixture_id=fid,status='ABSTAIN',reason=reason(exc),error_type=type(exc).__name__))
            except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
                self.retry_after[('shadow',fid)]=now+900
                state='PARTIAL_ABSTAIN';shadow_captures.append(dict(fixture_id=fid,status='ABSTAIN',reason=reason(exc),error_type=type(exc).__name__))
        if any(c['status']=='ABSTAIN' for c in shadow_captures):state='PARTIAL_ABSTAIN'
        self.last_report=dict(status=state,evaluation_version=POLICY['version'],observed_at_utc=int(time.time()),
            protocol_sha256=plan['sha256'],captures=captures,shadow_captures=shadow_captures,
            actual_telegram_delivery_verified=False,production_changed=False)
        try:
            self.last_report['performance']=self.performance(self.worker.labels(),plan)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
            from hybrid_engine.runtime_reports import failure
            self.last_report.update(status='PARTIAL_ABSTAIN',performance_issue=failure(exc))
        p=self.last_report
        if any(c['status']=='ARCHIVED' for c in captures+shadow_captures) or int(time.time())-self.last_journal>=3600:
            if len(list(self.root.glob('report-*.json')))<4096:
                publish_json(self.root/('report-'+digest(p)+'.json'),dict(payload=p,sha256=digest(p)))
            self.last_journal=int(time.time())
        return p


def build_worker(data,*,compare=True,witness=None,auto_reference=False):
    ledger=data/"live-nba/nba-hybrid.sqlite";assets=data/"live-nba/assets"
    w=AdaptiveWorker.__new__(AdaptiveWorker)
    w.root=data/"adaptive-v2";w.nba=SimpleNamespace(ledger=SimpleNamespace(path=ledger),assets=assets)
    w.europe={};w.progress={}
    # No original asset harvesting from this canary. A newly appended original
    # during the turn is a generation change, not permission to ingest.
    w.seen={x["snapshot_sha256"] for x in read_confirmed(ledger)}
    view=AutoReferenceStore if auto_reference else ReadOnlyStore
    w.store=view(roots(data),compare=compare,witness=witness);w.transport=w.verify=deny
    return w

async def one_turn(data,workspace,release,*,compare=True,witness=None,historical=None,auto_reference=False):
    started=time.monotonic();stamp=int(time.time())
    ledger=data/"live-nba/nba-hybrid.sqlite";before=ledger_identity(ledger)
    worker=build_worker(data,compare=compare,witness=witness,auto_reference=auto_reference)
    scratch=workspace/"audit";scratch.mkdir(mode=0o700,exist_ok=True)
    turn=Path(tempfile.mkdtemp(prefix="turn-",dir=workspace))
    adapter=LiveAudit(scratch,ledger,data/"live-nba/assets",slice_seconds=35 if compare else 60,historical=historical)
    base=GenerationResearch(turn/"study",worker,adapter);study=ObservedResearch(base)
    cycle=ResearchCycle(worker,study);cycle.operational_journal=StageJournal(turn/"journal")
    app=SimpleNamespace(bot_data={})
    await cycle._stage("issue90",study.tick,app)
    report=app.bot_data.get("last_issue90_poll") or {}
    stage=cycle.operational_journal.snapshot().get("issue90") or {}
    cohort=worker.store.adapter.last or {}
    captures=report.get("captures",[])+report.get("shadow_captures",[])
    elapsed=round(time.monotonic()-started,3)
    ledger_ok=ledger_identity(ledger)==before
    gates=dict(
        current_clock=stamp<=int(time.time()) and type(cohort.get("cutoff_utc")) is int and stamp<=cohort["cutoff_utc"]<=int(time.time()),
        worker_completed=cycle.stages.get("issue90",{}).get("status")=="COMPLETED",
        cohort_reference_parity=cohort.get("reference_parity") is True,
        fit_observed=base.calls["fit"]>=1,
        full_current_audit_returned=base.calls["audit"]>=1 and base.audit_value is not None,
        settled_labels_read="performance" in report,
        publication_disabled=all(r.get("status")=="ABSTAIN" for r in captures) and not study.registry.records() and not study.shadow_registry.records(),
        journal_committed=stage.get("state")=="COMMITTED",
        budget_pass=elapsed<=120 and stage.get("work_over_budget") is False,
        ledger_unchanged=ledger_ok)
    passed=all(gates.values())
    deferred=base.audit_deferred and not passed
    return dict(status="CURRENT_STAGING_V3_CANARY_PASS" if passed else "CURRENT_STAGING_V3_CANARY_DEFERRED" if deferred else "CURRENT_STAGING_V3_CANARY_NOT_ACCEPTED",
        release_sha=release,current_clock_utc=stamp,seconds=elapsed,worker_report_status=report.get("status"),
        eligible_nba_fixtures=worker.progress.get("eligible_nba_fixtures"),calls=base.calls,cohort=cohort,
        model=base.model,audit=adapter.last,gates=gates,current_staging_worker_integration_verified=passed,
        live_v3_worker_integration_verified=False,actual_telegram_delivery_verified=False,
        historical_replay=False,provider_queries=0,production_changed=False,polling_started=False,
        evidence_directory=str(turn))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workspace",required=True,type=Path)
    p.add_argument("--release-sha",required=True)
    p.add_argument("--current-staging-canary",action="store_true")
    p.add_argument("--skip-reference-recompute",action="store_true")
    p.add_argument("--prior-reference",type=Path)
    p.add_argument("--auto-reference-recompute",action="store_true")
    p.add_argument("--reuse-verified-historical-rows",action="store_true")
    args=p.parse_args()
    if not args.current_staging_canary:p.error("explicit current staging canary opt-in required")
    if len(args.release_sha)!=40 or any(c not in "0123456789abcdef" for c in args.release_sha):raise ValueError("CANARY_RELEASE_PIN")
    repo=Path(__file__).resolve().parents[1]
    head=subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True,timeout=10).strip()
    dirty=subprocess.check_output(["git","status","--porcelain"],cwd=repo,text=True,timeout=10)
    if head!=args.release_sha or dirty:raise ValueError("CANARY_RELEASE_PIN")
    data=local_path(Path.home()/"zeynal-test-isolated/data")
    workspace=local_path(args.workspace)
    if workspace.parent!=Path.home() or not workspace.name.startswith("zeynal-live-v3-canary"):
        raise ValueError("CANARY_WORKSPACE_SCOPE")
    workspace.mkdir(mode=0o700,exist_ok=True)
    if workspace.stat().st_mode&0o077:raise ValueError("CANARY_WORKSPACE_PERMISSIONS")
    def guard(event,args):
        if event in ("socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","socket.sendto",
                     "subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("CANARY_NETWORK_OR_CHILD_FORBIDDEN")
    sys.addaudithook(guard)
    if args.skip_reference_recompute and args.prior_reference is None:raise ValueError("CANARY_PRIOR_REFERENCE_REQUIRED")
    if args.auto_reference_recompute and not args.skip_reference_recompute:raise ValueError("CANARY_AUTO_REFERENCE_REQUIRES_PRIOR")
    witness=prior_witness(args.prior_reference) if args.skip_reference_recompute else None
    historical=None
    if args.reuse_verified_historical_rows:
        old=Path.home()/"zeynal-first-turn-v3.PDom8x"
        historical=HistoricalRows(old/"snapshot",old/"v3-worker-accept.OP3VJg/verified-audit.json")
    with exclusive(workspace/"canary.lock"):
        result=asyncio.run(one_turn(data,workspace,head,compare=not args.skip_reference_recompute,witness=witness,historical=historical,auto_reference=args.auto_reference_recompute))
    print(json.dumps(result,sort_keys=True,allow_nan=False),flush=True)
    return 0 if result["current_staging_worker_integration_verified"] else 75 if result["status"].endswith("DEFERRED") else 2

if __name__=="__main__":
    try:raise SystemExit(main())
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error) as exc:
        print(json.dumps(dict(status="CURRENT_STAGING_V3_CANARY_REFUSED",reason=reason(exc),
            current_staging_worker_integration_verified=False,live_v3_worker_integration_verified=False,
            provider_queries=0,production_changed=False)),flush=True)
        raise SystemExit(2)
