#!/usr/bin/env python3
"""Exclusive temporary cutover of the existing LOCAL staging bot.

Exact process identity and rollback config are captured in memory before
requesting shutdown. No tokens are printed or saved. If proc/lock evidence
is inaccessible, refuse before stopping anything. The original staging
release is restored in the foreground after the private one-shot test.
Normal-scheduler acceptance is a separate opt-in using the same rollback.
No Fly.io / production deploy or new V3 publication switch is implemented.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from hybrid_engine.data import local_path
from hybrid_engine.runtime_v3_private_entry import write_once,validate_worker
from hybrid_engine.runtime_live_evidence import prior_witness,HistoricalRows

BASE="a8b4eccd577466d4c9ab9ddf6f5395883deb2595"
SHA=re.compile("[0-9a-f]{40}")

def git(repo,*args):
    return subprocess.check_output(["git",*args],cwd=repo,text=True,stderr=subprocess.DEVNULL,timeout=12).strip()

def clean_repo(repo,sha):
    if not SHA.fullmatch(sha) or git(repo,"rev-parse","HEAD")!=sha or git(repo,"status","--porcelain"):
        raise ValueError("EXACT_CLEAN_CHECKOUT_REQUIRED")

def read_small(path,limit):
    with path.open("rb") as f:r=f.read(limit+1)
    if len(r)>limit:raise ValueError("CUTOVER_INPUT_LIMIT")
    return r

def proc_start(pid):
    raw=Path("/proc")/str(pid)/"stat"
    fields=read_small(raw,8192).decode().rsplit(")",1)[1].split()
    return None if fields[0] in ("Z","X") else fields[19]

def proc_record(pid,token,lock,home):
    p=Path("/proc")/str(pid)
    try:
        start=proc_start(pid)
        if start is None:return None
        argv=[x.decode() for x in read_small(p/"cmdline",65536).split(b"\0") if x]
        env=dict(x.decode().split("=",1) for x in read_small(p/"environ",512*1024).split(b"\0") if b"=" in x)
        if env.get("ZEYNAL_TEST_BOT_TOKEN")!=token or env.get("ZEYNAL_V3_PRIVATE_CUTOVER")=="1":return None
        if not (len(argv)>=3 and "main.py" in argv[:3] and "--staging" in argv[:4]):return None
        if "--data-directory" not in argv or argv[argv.index("--data-directory")+1]!=str(home/"zeynal-test-isolated/data"):return None
        if "--archive-directory" not in argv or argv[argv.index("--archive-directory")+1]!=str(home/"zeynal-test-isolated/archive"):return None
        if env.get("ZEYNAL_TEST_BOT_ID")!=token.split(":",1)[0]:return None
        if not re.fullmatch("[1-9][0-9]{0,15}",env.get("ZEYNAL_TEST_CHAT_ID","")):return None
        if not any(x in env.get("ZEYNAL_TEST_BOT_USERNAME","").lower() for x in ("test","sandbox","research")):return None
        if not os.path.samefile(p/"fd/9",lock) or proc_start(pid)!=start:return None
        repo=local_path(env["PYTHONPATH"]);sha=env["ZEYNAL_RELEASE_SHA"]
        exe=shutil.which(argv[0],path=env.get("PATH"))
        if exe is None or not Path(exe).is_absolute() or not SHA.fullmatch(sha):return None
        return dict(pid=pid,start=start,argv=argv,env=env,repo=repo,sha=sha,exe=exe)
    except (OSError,ValueError,IndexError,KeyError,UnicodeError):return None

def running_staging(token,lock,home):
    rows=[]
    for item in Path("/proc").iterdir():
        if not item.name.isdigit():continue
        r=proc_record(int(item.name),token,lock,home)
        if r is not None:rows.append(r)
    if len(rows)!=1:raise ValueError("EXACT_RUNNING_STAGING_PROCESS_NOT_OBSERVED")
    r=rows[0];clean_repo(r["repo"],r["sha"])
    return r

def same_process(old,token,lock,home):
    current=proc_record(old["pid"],token,lock,home)
    return bool(current and current["start"]==old["start"] and current["argv"]==old["argv"]
        and current["sha"]==old["sha"] and current["repo"]==old["repo"])

def pointer(path,target):
    if path.exists() and not path.is_symlink():raise ValueError("CUTOVER_POINTER_TYPE")
    tmp=path.with_name(".pointer-"+secrets.token_hex(8))
    try:
        tmp.symlink_to(target,target_is_directory=True);os.replace(tmp,path)
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        if tmp.is_symlink():tmp.unlink()

def candidate_env(old,repo,release,session,nonce):
    # Only dedicated staging identity, never sports or production credentials.
    allowed=("HOME","PATH","LANG","LC_ALL","TZ","LD_LIBRARY_PATH","VIRTUAL_ENV","PYTHONHOME",
        "SSL_CERT_FILE","SSL_CERT_DIR","TMPDIR","TERM","PORT","ZEYNAL_TEST_BOT_TOKEN",
        "ZEYNAL_TEST_BOT_ID","ZEYNAL_TEST_BOT_USERNAME","ZEYNAL_TEST_CHAT_ID")
    env={k:old["env"][k] for k in allowed if k in old["env"]}
    env.update(PYTHONPATH=str(repo),PYTHONDONTWRITEBYTECODE="1",ZEYNAL_RELEASE_SHA=release,
        ZEYNAL_V3_PRIVATE_CUTOVER="1",ZEYNAL_V3_PRIVATE_SESSION=str(session),ZEYNAL_V3_PRIVATE_NONCE=nonce,
        OPENBLAS_NUM_THREADS="1",OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",TZ="Europe/Istanbul",
        ENABLE_LEGACY_SCHEDULER="0")
    return env

def normal_candidate_env(old,repo,release,session,worker_repo,prior):
    # Keep the original isolated staging configuration, not production secrets
    # from this controller. Hold commercial providers for this acceptance only.
    env=dict(old["env"])
    for key in ("ZEYNAL_V3_PRIVATE_CUTOVER","ZEYNAL_V3_PRIVATE_SESSION","ZEYNAL_V3_PRIVATE_NONCE"):
        env.pop(key,None)
    env.update(PYTHONPATH=str(repo),PYTHONDONTWRITEBYTECODE="1",ZEYNAL_RELEASE_SHA=release,
        ZEYNAL_V3_NORMAL_ACCEPTANCE="1",ZEYNAL_V3_NORMAL_SESSION=str(session),
        ZEYNAL_V3_NORMAL_PRIOR=str(prior),ZEYNAL_V3_NORMAL_WORKER_REPO=str(worker_repo),
        ZEYNAL_TEST_PROVIDER_QUOTA_HOLD="1",ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS="1",
        ODDS_API_KEY="",THE_ODDS_API_KEY="",ENABLE_LEGACY_SCHEDULER="0")
    return env


def read_json(path):
    if path.is_symlink():raise ValueError("CUTOVER_RECEIPT_SYMLINK")
    return json.loads(read_small(path,2*1024**2))

def old_alive(old):
    try:return proc_start(old["pid"])==old["start"]
    except (FileNotFoundError,ProcessLookupError):return False

def acquire_after_exit(fd,old,seconds=30):
    deadline=time.monotonic()+seconds
    while True:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:pass
        else:
            if not old_alive(old):return True
        if time.monotonic()>=deadline:return False
        time.sleep(.25)

def await_document(child,path,seconds):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        if path.exists():
            try:return read_json(path)
            except json.JSONDecodeError:pass # writer may be finishing its durable record
        if child.poll() is not None:break
        time.sleep(.25)
    return None

# Human/Telegram arrival and admitted computation have independent deadlines.
COMMAND_WAIT_SECONDS = 245
RECEIPT_WAIT_SECONDS = 150  # 117s worker + bounded journal/Telegram delivery headroom


def await_private_receipt(child, session, release, ready):
    attempt = await_document(child, session/"attempt.json", COMMAND_WAIT_SECONDS)
    if attempt is None:
        raise ValueError("PRIVATE_COMMAND_NOT_OBSERVED")
    if (not isinstance(attempt, dict) or attempt.get("release_sha") != release
        or type(attempt.get("update_id")) is not int or attempt["update_id"] < 0
        or type(attempt.get("at_utc")) is not int
        or type(ready.get("ready_at_utc")) is not int
        or not ready["ready_at_utc"] <= attempt["at_utc"] <= int(time.time())):
        raise ValueError("PRIVATE_COMMAND_ATTEMPT_BINDING")
    receipt = await_document(child, session/"receipt.json", RECEIPT_WAIT_SECONDS)
    if receipt is None or receipt.get("release_sha") != release:
        raise ValueError("PRIVATE_E2E_RECEIPT_NOT_OBSERVED_AFTER_COMMAND")
    if (receipt.get("status") == "CONTROLLED_LIVE_STAGING_PRIVATE_E2E_PASS"
        and receipt.get("command_update_id") != attempt["update_id"]):
        raise ValueError("PRIVATE_RECEIPT_COMMAND_BINDING")
    return receipt


def stop_owned(child):
    if child.poll() is not None:return True
    child.send_signal(signal.SIGINT)
    # main_async drains its own admitted handler before stopping polling.
    # The worker child has a 117s hard timeout. Never overlap pollers.
    try:child.wait(timeout=140);return True
    except subprocess.TimeoutExpired:return False

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release-sha",required=True)
    modes=p.add_mutually_exclusive_group(required=True)
    modes.add_argument("--controlled-private-cutover",action="store_true")
    modes.add_argument("--controlled-normal-scheduler",action="store_true")
    p.add_argument("--worker-repo",type=Path)
    p.add_argument("--prior-session",type=Path)
    a=p.parse_args()
    if a.controlled_normal_scheduler and not (a.worker_repo and a.prior_session):
        p.error("worker repo and prior session required")
    if a.controlled_private_cutover and (a.worker_repo or a.prior_session):
        p.error("normal scheduler options not allowed in private mode")
    os.umask(0o077);home=Path.home();repo=local_path(Path(__file__).resolve().parents[1]);clean_repo(repo,a.release_sha)
    workspace=local_path(home/"zeynal-live-v3-canary")
    if not workspace.is_dir() or workspace.stat().st_mode&0o077:raise ValueError("PRIVATE_WORKSPACE_REQUIRED")
    prior_witness(workspace/"reference-1fa3db4.json")
    old_result=read_json(workspace/"fast-result-a8b4ecc.json")
    if (not validate_worker(old_result,BASE,0)
        or old_result.get("audit",{}).get("completed_native_rows")!=155
        or old_result.get("cohort",{}).get("rows")!=309):
        raise ValueError("PREVIOUS_DEVICE_ACCEPTANCE_REQUIRED")
    hist=home/"zeynal-first-turn-v3.PDom8x"
    HistoricalRows(hist/"snapshot",hist/"v3-worker-accept.OP3VJg/verified-audit.json")
    if a.controlled_normal_scheduler:
        from hybrid_engine.runtime_v3_normal_acceptance import WORKER_SHA,verify_prior
        worker_repo=local_path(a.worker_repo)
        prior=local_path(a.prior_session)
        if prior.parent!=workspace/"private-cutovers" or not prior.is_dir() or prior.stat().st_mode&0o077:
            raise ValueError("NORMAL_PRIOR_SCOPE")
        clean_repo(worker_repo,WORKER_SHA)
        verify_prior(prior)
    token_path=local_path(home/".zeynal-elite-test-token")
    token=read_small(token_path,512).decode().strip()
    if not re.fullmatch("[1-9][0-9]{0,15}:[A-Za-z0-9_-]{20,128}",token):raise ValueError("TEST_TOKEN_FORMAT")
    lock=local_path(home/"zeynal-test-isolated/test-bot.lock")
    if not lock.is_file():raise ValueError("EXISTING_POLLING_LOCK_REQUIRED")
    old=running_staging(token,lock,home)
    if old["repo"]==repo:raise ValueError("SEPARATE_ROLLBACK_CHECKOUT_REQUIRED")
    control=workspace/"private-cutovers";control.mkdir(mode=0o700,exist_ok=True)
    if local_path(control)!=control or control.stat().st_mode&0o077:raise ValueError("CUTOVER_DIRECTORY_SCOPE")
    with (control/"controller.lock").open("a") as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        session=Path(tempfile.mkdtemp(prefix="session-",dir=control));nonce=secrets.token_hex(12)
        write_once(session/"rollback.json",dict(old_release_sha=old["sha"],old_repo=str(old["repo"]),
            old_pid=old["pid"],old_process_start=old["start"],argv_sha256=hashlib.sha256(json.dumps(old["argv"]).encode()).hexdigest(),
            candidate_release_sha=a.release_sha,production_changed=False,normal_publication_enabled=False))
        print("Rollback SHA:",old["sha"],"\nCandidate:",a.release_sha,"\nEvidence:",session,flush=True)
        print("Existing staging will be stopped for ONE "+
            ("normal scheduler" if a.controlled_normal_scheduler else "private")+
            " acceptance, then restored here.",flush=True)
        if input("Type CUTOVER to authorize the temporary staging switch: ").strip()!="CUTOVER":
            raise ValueError("CUTOVER_NOT_AUTHORIZED")
        if not same_process(old,token,lock,home):raise ValueError("OLD_PROCESS_IDENTITY_CHANGED")
        fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW)
        stopped=False;child=None;signal_sent=False
        try:
            # Confirm a live owner holds this exact lock before stopping.
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:pass
            else:raise ValueError("OLD_SINGLE_POLLER_LOCK_NOT_HELD")
            os.kill(old["pid"],signal.SIGINT);signal_sent=True
            # Existing StageJournal shields and drains admitted scientific work.
            # Do not mistake a graceful long shutdown for a free polling slot.
            stopped=acquire_after_exit(fd,old,seconds=180)
            if not stopped:raise ValueError("OLD_POLLER_DID_NOT_EXIT_NO_NEW_POLLER")
            clean_repo(old["repo"],old["sha"]);clean_repo(repo,a.release_sha)
            active=control/"active-release";pointer(active,old["repo"]);pointer(active,repo)
            env=(normal_candidate_env(old,repo,a.release_sha,session,worker_repo,prior)
                 if a.controlled_normal_scheduler else candidate_env(old,repo,a.release_sha,session,nonce))
            os.set_inheritable(fd,True)
            # Candidate logs remain private. No raw Bot API URLs in console.
            with (session/"candidate.log").open("xb") as log:
                child=subprocess.Popen(old["argv"],executable=old["exe"],cwd=active,env=env,pass_fds=(fd,),
                    stdout=log,stderr=subprocess.STDOUT)
            if a.controlled_normal_scheduler:
                ready=await_document(child,session/"scheduler-ready.json",120)
                if ready is None or ready.get("host_release_sha")!=a.release_sha:
                    raise ValueError("NORMAL_SCHEDULER_NOT_READY")
                print("Normal polling ready; no Telegram command required.",flush=True)
                attempt=await_document(child,session/"scheduler-attempt.json",600)
                if attempt is None or attempt.get("host_release_sha")!=a.release_sha:
                    raise ValueError("NORMAL_SCHEDULER_STAGE_NOT_OBSERVED")
                r=await_document(child,session/"scheduler-receipt.json",150)
                if (r is None or r.get("host_release_sha")!=a.release_sha
                    or r.get("worker_release_sha")!=WORKER_SHA
                    or r.get("prior_private_receipt_sha256")!=ready.get("prior_private_receipt_sha256")
                    or r.get("scheduler_started_at_utc")!=attempt.get("scheduler_started_at_utc")):
                    raise ValueError("NORMAL_SCHEDULER_RECEIPT_NOT_OBSERVED")
            else:
                ready=await_document(child,session/"ready.json",35)
                if ready is None or ready.get("release_sha")!=a.release_sha:raise ValueError("CANDIDATE_NOT_READY")
                print("Send to your existing private Telegram test bot:",ready["command"],flush=True)
                r=await_private_receipt(child,session,a.release_sha,ready)
            print(json.dumps(r,sort_keys=True),flush=True)
        except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError,KeyboardInterrupt) as exc:
            reason=str(exc) if isinstance(exc,ValueError) and re.fullmatch("[A-Z0-9_]{1,120}",str(exc)) else type(exc).__name__
            failure=dict(status="CONTROLLED_CUTOVER_NOT_ACCEPTED",reason=reason,old_signal_sent=signal_sent,
                old_exit_confirmed=stopped,production_changed=False,normal_publication_enabled=False)
            write_once(session/"controller-failure.json",failure)
            print(json.dumps(failure,sort_keys=True),flush=True)
        finally:
            # Never create a second poller if candidate termination is uncertain.
            if child is not None and not stop_owned(child):
                print("CANDIDATE_STOP_UNCONFIRMED_NO_ROLLBACK_POLLER_STARTED",flush=True)
                return 2
            # A Ctrl+C during the old shutdown must not silently abandon a
            # stopped bot. Recover only after its process AND lock are free.
            if signal_sent and not stopped:
                stopped=acquire_after_exit(fd,old,seconds=5)
            if stopped:
                try:
                    clean_repo(old["repo"],old["sha"])
                    pointer(control/"active-release",old["repo"])
                    write_once(session/"rollback-start.json",dict(release_sha=old["sha"],
                        status="ORIGINAL_STAGING_RESTART_REQUESTED_NOT_YET_OBSERVED",at_utc=int(time.time())))
                    print("Restoring exact previous staging in THIS terminal:",old["sha"],flush=True)
                    # The normal launcher originally supplied FD 9. Preserve
                    # that exact lock descriptor across the rollback exec.
                    if fd!=9:
                        os.dup2(fd,9,inheritable=True);os.close(fd);fd=9
                    else:os.set_inheritable(fd,True)
                    os.chdir(old["repo"])
                    os.execve(old["exe"],old["argv"],old["env"])
                except (OSError,ValueError,subprocess.SubprocessError):
                    print("ROLLBACK_EXEC_FAILED_NO_SECOND_POLLER_STARTED",flush=True)
            os.close(fd)
    return 2

if __name__=="__main__":
    try:raise SystemExit(main())
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError,KeyboardInterrupt) as exc:
        # Never print exception arguments that might contain secrets.
        reason=str(exc) if isinstance(exc,ValueError) and re.fullmatch("[A-Z0-9_]{1,120}",str(exc)) else type(exc).__name__
        print(json.dumps(dict(status="CONTROLLED_CUTOVER_REFUSED",reason=reason,
            production_changed=False,normal_publication_enabled=False)),flush=True)
        raise SystemExit(2)
