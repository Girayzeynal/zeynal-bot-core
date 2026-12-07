#!/usr/bin/env python3
"""Local opt-in, pinned offline audit runner. Not a staging supervisor.

The issue is a request queue, not a shell. No remote parameters or paths.
Only the exact release and snapshot below are eligible. The token is held
by the parent and is never inherited by the isolated audit subprocess.
"""
import argparse
import datetime as dt
import fcntl
import getpass
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

OWNER="Girayzeynal"
OWNER_ID=239171927
REPO=OWNER+"/zeynal-userland-control"
BASE="https://api.github.com/repos/"+REPO
ISSUE=2
SHA="34cc2606034576925703ed2370a512c4235092fa"
PIN="c00070458f1893d6050db944266d9b6a53c933027d79227944580ce46679fcc0"
SEMANTIC="332f018e5e7191984f68ea1acc8d58b8f49d4e3c72d5fec947de19e86a790124"
HOME=Path.home()
CHECKOUT=HOME/".local/share/zeynal-audit-bridge-v3/checkout"
ROOT=HOME/"zeynal-first-turn-v3.PDom8x"
SNAP=ROOT/"snapshot"
OUT=ROOT/"audit-bridge-v3-34cc260"
STATE=HOME/".local/state/zeynal-audit-bridge-v3"
TASK=re.compile(r"ZEYNAL-AUDIT-V3 (status|cursor_acceptance)")
MAX_LOG=2*1024*1024
MAX_ROUNDS=12
def utc():return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def api(token, path="", payload=None):
    if not re.fullmatch(r"(?:|/issues/[1-9][0-9]*(?:/comments(?:\?[^#]*)?)?)", path):
        raise ValueError("API_PATH_REFUSED")
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "zeynal-readonly-bridge/1",
        "Content-Type": "application/json"})
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(req, timeout=15) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("API_RESPONSE_LIMIT")
        return json.loads(raw), bool(re.search(r'rel="next"', response.headers.get("Link", "")))

def verify_private(token, issue):
    repo, _ = api(token)
    if (repo.get("private") is not True or repo.get("visibility") != "private"
            or repo.get("full_name", "").lower() != REPO.lower()
            or repo.get("owner", {}).get("id") != OWNER_ID):
        raise ValueError("PRIVATE_OWNER_REPO_REQUIRED")
    row, _ = api(token, f"/issues/{issue}")
    if row.get("state") != "open" or "pull_request" in row:
        raise ValueError("OPEN_ISSUE_REQUIRED")


def safe_dir(path,create=False):
    if create:path.mkdir(mode=0o700,parents=True,exist_ok=True)
    s=path.lstat()
    if path.resolve()!=path or not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid():
        raise ValueError("DIRECTORY_REFUSED")
    return path

def env():
    # No parent token, PYTHONSTARTUP, proxy, Telegram/Fly/Odds settings.
    return dict(PATH="/usr/bin:/bin",HOME=str(HOME),LANG="C.UTF-8",TZ="Europe/Istanbul",
        PYTHONPATH=str(CHECKOUT),PYTHONDONTWRITEBYTECODE="1",OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0")

def git(*args):
    r=subprocess.run(["git","-C",str(CHECKOUT),*args],env=env(),capture_output=True,text=True,timeout=15)
    if r.returncode:raise ValueError("CHECKOUT_GIT_REFUSED")
    return r.stdout.strip()

def preflight():
    safe_dir(CHECKOUT);safe_dir(ROOT);safe_dir(SNAP)
    if git("rev-parse","HEAD")!=SHA:raise ValueError("PINNED_CHECKOUT_REQUIRED")
    if git("status","--porcelain","--untracked-files=normal"):raise ValueError("CLEAN_CHECKOUT_REQUIRED")
    if git("remote","get-url","origin") not in ("https://github.com/Girayzeynal/zeynal-bot-core.git","https://github.com/Girayzeynal/zeynal-bot-core"):
        raise ValueError("CHECKOUT_ORIGIN_REFUSED")
    import hashlib
    p=SNAP/"snapshot.json"
    if p.is_symlink() or not p.is_file() or p.stat().st_size>32*1024**2:
        raise ValueError("SNAPSHOT_MANIFEST_REFUSED")
    if hashlib.sha256(p.read_bytes()).hexdigest()!=PIN:raise ValueError("SNAPSHOT_PIN_MISMATCH")
    if (SNAP/"snapshot.sha256").read_text().strip()!=PIN:raise ValueError("SNAPSHOT_PIN_MISMATCH")

def save(path,body):
    if path.is_symlink():raise ValueError("STATE_SYMLINK")
    fd,tmp=tempfile.mkstemp(prefix=".pending-",dir=path.parent)
    try:
        with os.fdopen(fd,"w") as f:
            json.dump(body,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
        d=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(d)
        finally:os.close(d)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def read_state(path,default):
    if not path.exists():return default
    if path.is_symlink() or path.stat().st_size>256*1024:raise ValueError("STATE_FILE_REFUSED")
    return json.loads(path.read_text())

def number(x):
    if type(x) in (int,float) and math.isfinite(x) and 0<=x<=10**12:return x
    return None

def summary(r):
    # Never transmit paths, raw logs, labels, model inputs, arbitrary strings.
    if r.get("release_sha")!=SHA or r.get("snapshot_sha256")!=PIN:
        raise ValueError("CHILD_IDENTITY_REFUSED")
    status=r.get("status")
    if status not in ("INCREMENTAL_AUDIT_COMPLETE","INCREMENTAL_AUDIT_DEFERRED"):raise ValueError("CHILD_STATUS_REFUSED")
    if r.get("provider_queries")!=0 or r.get("production_changed") is not False or r.get("ledger_bytes_unchanged") is not True or r.get("ledger_matches_original_snapshot") is not True:
        raise ValueError("CHILD_SAFETY_RECEIPT_REFUSED")
    v=dict(status=status,release_sha=SHA,snapshot_sha256=PIN,
           ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,provider_queries=0,production_changed=False)
    for k in ("cursor","total_rows","committed_before","committed_rows","new_attempts","reused_rows","seconds","ema_row_sec"):
        v[k]=number(r.get(k))
    for k in ("slice_over_budget","final_report_reused"):
        v[k]=r.get(k) is True
    stats=r.get("asset_stats",{})
    v["asset_stats"]={k:number(stats.get(k)) for k in ("physical_reads","metadata_checks","canonical_decodes","persistent_blob_hits")}
    if status=="INCREMENTAL_AUDIT_COMPLETE":
        if r.get("semantic_sha256")!=SEMANTIC:raise ValueError("SEMANTIC_PARITY_FAILED")
        v["semantic_sha256"]=SEMANTIC
    return v

def child(profile=False):
    preflight()
    safe_dir(OUT,True)
    cmd=[sys.executable,"-B","-m","hybrid_engine.runtime_cursor_audit",
         "--snapshot",str(SNAP),"--snapshot-sha",PIN,"--output",str(OUT),"--slice-seconds","100"]
    if profile:cmd+=["--profile-season","2026"]
    # Logs remain local; bounded output monitored by a file size limit.
    # Process group belongs only to this worker; never signal the bot.
    def limit():
        try:os.nice(10)
        except OSError:pass  # PRoot may not implement nice; do not claim priority.
    fd,name=tempfile.mkstemp(prefix="bridge-worker-",suffix=".log",dir=OUT)
    with os.fdopen(fd,"wb") as log:
        p=subprocess.Popen(cmd,cwd=CHECKOUT,env=env(),stdin=subprocess.DEVNULL,
            stdout=log,stderr=subprocess.STDOUT,start_new_session=True,preexec_fn=limit)
        start=time.monotonic()
        try:
            while p.poll() is None:
                if time.monotonic()-start>180 or os.fstat(log.fileno()).st_size>MAX_LOG:
                    raise ValueError("CHILD_TIME_OR_LOG_LIMIT")
                time.sleep(.25)
        finally:
            if p.poll() is None:
                os.killpg(p.pid,signal.SIGTERM)
                try:p.wait(timeout=5)
                except subprocess.TimeoutExpired:os.killpg(p.pid,signal.SIGKILL);p.wait(timeout=5)
        rc=p.returncode
    if Path(name).stat().st_size>MAX_LOG:raise ValueError("CHILD_LOG_LIMIT")
    lines=Path(name).read_text(errors="replace").splitlines()
    try:r=json.loads(lines[-1])
    except (ValueError,IndexError):raise ValueError("CHILD_RESULT_MISSING")
    if profile:
        if rc!=0 or r.get("status")!="V3_CURSOR_COMPONENT_PROFILE_OBSERVED":raise ValueError("PROFILE_NOT_COMPLETE")
        if r.get("snapshot_sha256")!=PIN:raise ValueError("PROFILE_PIN")
        a=summary(r["cursor_audit"])
        if r.get("ledger_bytes_unchanged") is not True or r.get("ledger_matches_original_snapshot") is not True or r.get("provider_queries")!=0 or r.get("production_changed") is not False:
            raise ValueError("PROFILE_SAFETY_RECEIPT")
        allowed=("feature_store_cohort","nba_dynamic_fit","archive_audit_ledger","settled_labels_read")
        phases={x["phase"]:number(x.get("seconds")) for x in r.get("phases",[]) if x.get("phase") in allowed and x.get("status")=="RETURNED"}
        if set(phases)!=set(allowed) or None in phases.values():raise ValueError("PROFILE_PHASES_INCOMPLETE")
        return dict(audit=a,phases=phases)
    if rc not in (0,75):raise ValueError("AUDIT_CHILD_REFUSED")
    v=summary(r)
    if (rc==0)!=(v["status"]=="INCREMENTAL_AUDIT_COMPLETE"):raise ValueError("CHILD_EXIT_MISMATCH")
    return v

def acceptance(progress,notify):
    # Journal on disk is authoritative. The bridge only persists summaries,
    # avoids a fresh output directory and resumes a deferred cursor.
    history=progress.setdefault("cold",[])
    if not progress.get("warm"):
        if not history or history[-1]["status"]!="INCREMENTAL_AUDIT_COMPLETE":
            for _ in range(MAX_ROUNDS):
                result=child()
                previous=history[-1]["committed_rows"] if history else 0
                if result["committed_before"]!=previous:
                    progress["cold_measurement_incomplete"]=True
                history.append(result);notify(progress)
                if result["status"]=="INCREMENTAL_AUDIT_COMPLETE":break
                if result["committed_rows"] is None or result["committed_rows"]<=result["committed_before"]:
                    raise ValueError("NO_CURSOR_PROGRESS")
            else:return dict(status="DEFERRED_ROUND_BUDGET",completed_rows=history[-1]["committed_rows"])
        progress["warm"]=child();notify(progress)
    w=progress["warm"]
    if w["status"]!="INCREMENTAL_AUDIT_COMPLETE" or w["new_attempts"]!=0 or w["asset_stats"]["physical_reads"]!=0 or not w["final_report_reused"]:
        raise ValueError("WARM_FAST_PATH_FAILED")
    if not progress.get("profile"):
        progress["profile"]=child(True);notify(progress)
    return dict(status="ACCEPTANCE_OBSERVED",release_sha=SHA,snapshot_sha256=PIN,semantic_sha256=SEMANTIC,
        cold_measurement_complete=not progress.get("cold_measurement_incomplete",False),
        cold_seconds=round(sum(x["seconds"] for x in history),3),cold_slices=len(history),
        cold_physical_reads=sum(x["asset_stats"]["physical_reads"] for x in history),
        warm_seconds=w["seconds"],warm_physical_reads=w["asset_stats"]["physical_reads"],
        warm_metadata_checks=w["asset_stats"]["metadata_checks"],warm_new_attempts=w["new_attempts"],
        warm_target_pass=w["seconds"]<3,slice_budget_pass=not any(x["slice_over_budget"] for x in history),
        phases=progress["profile"]["phases"],provider_queries=0,production_changed=False,
        ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,actual_telegram_delivery_verified=False)

def eligible(row,state,now):
    created=row.get("created_at","")
    if row.get("user",{}).get("id")!=OWNER_ID or created!=row.get("updated_at"):return None
    m=TASK.fullmatch(row.get("body",""))
    if not m or created<state["since"]:return None
    age=(now-dt.datetime.fromisoformat(created.replace("Z","+00:00"))).total_seconds()
    return m.group(1) if 0<=age<=900 else None

def post(token,body):
    verify_private(token,ISSUE)
    api(token,f"/issues/{ISSUE}/comments",{"body":"ZEYNAL-AUDIT-RESULT-V3\n\n"+json.dumps(body,sort_keys=True,allow_nan=False)})

def poll(token,state,path,progress_path):
    verify_private(token,ISSUE)
    pending=STATE/"pending-receipt.json"
    if pending.exists():
        post(token,read_state(pending,{}));pending.unlink()
    rows=[]
    for page in range(1,11):
        query=urllib.parse.urlencode(dict(since=state["since"],per_page=100,page=page))
        batch,more=api(token,f"/issues/{ISSUE}/comments?"+query)
        if not isinstance(batch,list):raise ValueError("COMMENT_LIST_REFUSED")
        rows.extend(batch)
        if not more:break
    else:raise ValueError("COMMENT_PAGE_LIMIT")
    for row in sorted(rows,key=lambda x:x["id"]):
        cid=row["id"]
        if cid<=state["last_id"]:continue
        name=eligible(row,state,dt.datetime.now(dt.timezone.utc))
        state["last_id"]=cid
        # Record consumption before executing, no replay after a crash.
        # An interrupted request can be explicitly requested again.
        save(path,state)
        if not name:continue
        try:
            preflight()
            if name=="status":result=dict(status="READY_PINNED_OFFLINE_ONLY",release_sha=SHA,snapshot_sha256=PIN)
            else:
                progress=read_state(progress_path,{})
                def notify(p):
                    save(progress_path,p)
                    last=p.get("cold",[])[-1]
                    print("AUDIT_CURSOR",last["committed_rows"],last["status"],flush=True)
                    phase="PROFILE" if p.get("profile") else "WARM" if p.get("warm") else "COLD"
                    try:
                        post(token,dict(task_id=cid,task=name,at_utc=utc(),result=dict(status="TASK_PROGRESS",
                            phase=phase,committed_rows=last["committed_rows"],total_rows=last["total_rows"],
                            release_sha=SHA,snapshot_sha256=PIN)))
                    except (OSError,ValueError,KeyError,TypeError):
                        print("PROGRESS_DELIVERY_DEFERRED",flush=True)
                if progress.get("profile") and progress.get("warm"):
                    result=acceptance(progress,notify)
                    result["receipt_scope"]="PREVIOUS_COMPLETED_ACCEPTANCE"
                else:result=acceptance(progress,notify)
        except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError) as exc:
            label=str(exc)
            result=dict(status="REFUSED",reason=label if re.fullmatch(r"[A-Z][A-Z0-9_]{1,80}",label) else type(exc).__name__)
        receipt=dict(task_id=cid,task=name,at_utc=utc(),result=result)
        save(STATE/"last-receipt.json",receipt)
        save(pending,receipt)
        post(token,receipt);pending.unlink()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--start-audit-only",action="store_true")
    a=p.parse_args()
    if not a.start_audit_only:p.error("local explicit opt-in required")
    os.umask(0o077)
    preflight()
    token=getpass.getpass("Existing private control-repo GitHub token: ")
    if not token or any(c.isspace() for c in token):raise SystemExit("TOKEN_REQUIRED")
    safe_dir(STATE,True)
    if STATE.stat().st_mode&0o077:raise SystemExit("STATE_PERMISSIONS")
    fd=os.open(STATE/"agent.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        verify_private(token,ISSUE)
        path=STATE/"queue.json"
        state=read_state(path,dict(since=utc(),last_id=0))
        save(path,state)
        print("BRIDGE_READY_AUDIT_V3",flush=True)
        post(token,dict(task="startup",at_utc=utc(),result=dict(status="READY_PINNED_OFFLINE_ONLY",release_sha=SHA,snapshot_sha256=PIN)))
        while True:
            try:poll(token,state,path,STATE/"progress.json")
            except (OSError,ValueError,KeyError,TypeError,urllib.error.HTTPError) as exc:
                print("BRIDGE_POLL_ERROR",type(exc).__name__,flush=True)
                time.sleep(120);continue
            time.sleep(30)
    finally:os.close(fd)

if __name__=="__main__":main()
