"""Shared identity captured once by the isolated application bootstrap."""
import os
import sqlite3
import hashlib
import re
import subprocess
import stat
import time
from pathlib import Path
from hybrid_engine.runtime_stage_state import StageJournal,pin


def klass(obj):
    return type(obj).__module__+"."+type(obj).__qualname__ if obj is not None else None


def install_runtime(state,root):
    segment=state.get("p0_segment_startup") or {}
    release=os.getenv("ZEYNAL_RELEASE_SHA")
    try:
        actual=subprocess.check_output(["git","rev-parse","HEAD"],cwd=Path(__file__).resolve().parents[1],
                                       text=True,stderr=subprocess.DEVNULL,timeout=3).strip()
    except (OSError,subprocess.SubprocessError):
        # Production images intentionally exclude .git. Verify against the
        # immutable SHA written into the image at build time instead.
        marker=Path(__file__).resolve().parents[1]/".release-sha"
        actual=None
        try:
            info=marker.lstat()
            if stat.S_ISREG(info.st_mode) and 1<=info.st_size<=64:
                candidate=marker.read_text(encoding="ascii").strip()
                if re.fullmatch("[0-9a-f]{40}",candidate):
                    actual=candidate
        except (OSError,UnicodeError):
            actual=None
    verified=bool(isinstance(release,str) and re.fullmatch("[0-9a-f]{40}",release) and release==actual)
    root=Path(root).absolute()
    native=state.get("nba_p0_archive_root")
    workspace=str(Path(native).parent) if segment and native else str(root)
    path=Path(workspace)
    baseline=segment.get("baseline_sha256")
    workspace_ok=path.is_dir() and path.resolve()==path and root.is_dir() and root.resolve()==root
    if segment:
        try:
            manifest=path/"baseline.json"
            workspace_ok=bool(workspace_ok and Path(native).is_dir() and not manifest.is_symlink()
                and manifest.stat().st_size<=2*1024*1024
                and hashlib.sha256(manifest.read_bytes()).hexdigest()==baseline)
        except (OSError,TypeError):workspace_ok=False
    research=state.get("research_cycle") or state.get("issue90_research") or state.get("adaptive_v2_worker")
    ident=dict(release_sha=release,checkout_sha=actual,release_verified=verified,
        p0_segment_mode="P0_SEGMENT_OPT_IN_ACTIVE" if segment else "LEGACY_OR_NOT_CONFIGURED",
        baseline_sha=baseline,research_service_class=klass(research),
        workspace=workspace,workspace_verified=workspace_ok,application_data_root=str(root),
        started_at_utc=int(time.time()),entry_profile=state.get("entry_profile"))
    ident["identity_sha256"]=pin(ident)
    key=pin(dict(release=release,baseline=baseline,workspace=workspace))
    state["operational_identity"]=ident
    journal=StageJournal(root/"runtime-observation-v1"/key)
    state["operational_journal"]=journal
    if research is not None and hasattr(research,"stages"):research.operational_journal=journal
    p0=state.get("nba_p0_background")
    if p0 is not None:p0.operational_journal=journal
    return ident


def status(state):
    ident=state.get("operational_identity")
    journal=state.get("operational_journal")
    if not ident or journal is None:return {}
    try:
        stages,observations=journal.status_snapshot()
        analysis=observations.get("last_analysis")
        research=observations.get("last_research")
    except (ValueError,OSError,RuntimeError,sqlite3.Error) as exc:
        return dict(identity=ident,operational_status="OBSERVATION_READ_FAILED",error_type=type(exc).__name__)
    return dict(identity=ident,stages=stages,scheduler_errors=dict(journal.scheduler_errors),
        last_research=research or dict(status="WAITING_UPSTREAM",observed_at_utc=None),
        last_analysis=analysis or dict(status="NO_ANALYSIS_OBSERVED",observed_at_utc=None),
        lease_ttl_seconds=120,soft_watchdog_seconds=120,heartbeat_seconds=15,provider_queries=0,production_changed=False)


def research_lines(state):
    r=status(state)
    if not r:return []
    i=r["identity"]
    lines=["RUNTIME IDENTITY · "+i["identity_sha256"],
        "Release SHA: "+str(i["release_sha"])+" · "+("VERIFIED" if i["release_verified"] else "UNVERIFIED"),
        "Baseline SHA: "+str(i["baseline_sha"] or "NOT_CONFIGURED"),
        "Workspace: "+i["workspace"]+" · "+("VERIFIED_AT_STARTUP" if i["workspace_verified"] else "UNVERIFIED"),
        "Last research UTC: "+str((r.get("last_research") or {}).get("observed_at_utc") or "NOT_OBSERVED"),
        "Last analysis UTC: "+str((r.get("last_analysis") or {}).get("observed_at_utc") or "NOT_OBSERVED")]
    for name,event in r.get("scheduler_errors",{}).items():
        lines.append(name+" · "+event["status"]+" · "+event["error_type"])
    for name,s in r.get("stages",{}).items():
        def count(key):
            v=s.get(key)
            if type(v) is int:return str(v)
            old=(s.get("last_completed") or {}).get(key)
            return str(old)+" (LAST_COMPLETED)" if type(old) is int else "NOT_REPORTED_BY_STAGE"
        lines.append(name+" · "+s["state"]+" · "+s.get("reason","WAITING_UPSTREAM")+
            " · evaluated "+count("evaluated_count")+" · eligible "+count("eligible_count")+" · published "+count("published_count"))
        skips=s.get("skip_reasons") or (s.get("last_completed") or {}).get("skip_reasons")
        if skips:lines.append("  skip: "+str(skips))
        if s.get("queue_seconds") is not None or s.get("work_seconds") is not None:
            lines.append("  queue "+str(s.get("queue_seconds","NOT_STARTED"))+" s · work "+str(s.get("work_seconds","NOT_STARTED"))+" s")
        if s.get("lease_overdue"):lines.append("  LEASE_OVERDUE_NO_DUPLICATE_DISPATCH")
        if s.get("work_over_budget"):
            lines.append("  SOFT_WATCHDOG_120S_NO_DUPLICATE_DISPATCH" if s["state"] in ("LEASED","RUNNING") else "  COMPLETED_OVER_120S_BUDGET")
        if "cursor" in s:lines.append("  Cursor "+str(s["cursor"])+"/"+str(s.get("total_references"))+" · checkpoint "+str(s.get("checkpoint_sha256")))
    return lines
