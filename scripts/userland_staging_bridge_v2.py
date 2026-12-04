#!/usr/bin/env python3
"""Opt-in, fixed staging supervisor over the existing PRIVATE GitHub issue.
Only two locally approved immutable releases. No arbitrary shell, raw log upload,
production control, archive mutation, or supervision of external processes.
"""
import argparse
from collections import deque
import signal
import threading
import datetime as dt
import errno
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OWNER = "Girayzeynal"
OWNER_ID = 239171927
REPO = OWNER + "/zeynal-userland-control"
BASE = "https://api.github.com/repos/" + REPO
HOME = Path.home()
WORKTREE = HOME / "zeynal-nba-p0-acceptance"
ARCHIVE = HOME / "zeynal-test-isolated/data/central-agents"
TARGET = ARCHIVE / "cycle-1796294466971926737/verified_input_bundle.json"
STATE = HOME / ".local/state/zeynal-staging-bridge-v2"
TASK = re.compile(r"ZEYNAL-STAGING-V2 (status|archive_access|activate|rollback)")
BASELINE = "d33c091271e690e926743f655e87b1ea2ed63cef"
CANDIDATE = "5f4f01bcff78a7512525231e6b1252915c5e7db5"
APPROVED = frozenset((BASELINE,CANDIDATE))
ORIGINS = frozenset(("https://github.com/Girayzeynal/zeynal-bot-core.git",
    "https://github.com/Girayzeynal/zeynal-bot-core",
    "git@github.com:Girayzeynal/zeynal-bot-core.git",
    "ssh://git@github.com/Girayzeynal/zeynal-bot-core.git"))
SIGNALS = ("Application started","Bot polling started","SQLITE_INTERRUPT",
    "pinned reader interrupted","OVERTIME_ARCHIVE_READ_DEADLINE",
    "AGENT_ARCHIVE_ACCESS_PARTIAL","DIRFD_RECOVERED_VERIFIED_GENERATION",
    "COLLECTING_HISTORY_WAITING_NEAR_WINDOW","OFFICIAL_SEASON_REGISTRATION_OBSERVED")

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

def metadata(p, open_file=False):
    result = {}
    try:
        s = p.lstat()
        result.update(lstat="OK", owner_matches=s.st_uid == os.geteuid(),
                      mode=oct(stat.S_IMODE(s.st_mode)), regular=stat.S_ISREG(s.st_mode),
                      directory=stat.S_ISDIR(s.st_mode))
    except OSError as e:
        result.update(lstat="ERROR", errno=e.errno)
    if open_file:
        fd = None
        try:
            # Walk fixed components with no symlink following, including parents.
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            parts = p.absolute().parts[1:]
            for i, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if i < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                new = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new
            result["open"] = "OK" if stat.S_ISREG(os.fstat(fd).st_mode) else "TYPE_REFUSED"
        except OSError as e:
            result.update(open="ERROR", open_errno=e.errno)
        finally:
            if fd is not None:
                os.close(fd)
    return result

def status():
    value = {"worktree_exists": WORKTREE.is_dir(), "archive": metadata(ARCHIVE)}
    try:
        r = subprocess.run(["git", "-C", str(WORKTREE), "rev-parse", "--verify", "HEAD"],
                           env={"PATH": "/usr/bin:/bin", "HOME": str(HOME),
                                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                                "GIT_OPTIONAL_LOCKS": "0"},
                           capture_output=True, text=True, timeout=5, check=False)
        sha = r.stdout.strip()
        value["head_sha"] = sha if r.returncode == 0 and re.fullmatch(r"[a-f0-9]{40}", sha) else None
    except (OSError, subprocess.TimeoutExpired):
        value["head_sha"] = None
    return value


class Supervisor:
    def __init__(self):
        self.child=None
        self.release=None
        self.events=deque(maxlen=256)
        self.guard=threading.Lock()
        self.started=None

    def git(self,*args,timeout=20):
        result=subprocess.run(["git","-C",str(WORKTREE),*args],
            capture_output=True,text=True,timeout=timeout,
            env=dict(os.environ,GIT_TERMINAL_PROMPT="0"),check=False)
        if result.returncode:raise ValueError("GIT_OPERATION_REFUSED")
        return result.stdout.strip()

    def preflight(self,sha):
        if sha not in APPROVED:raise ValueError("RELEASE_NOT_APPROVED_LOCALLY")
        if WORKTREE.is_symlink() or not WORKTREE.is_dir():
            raise ValueError("STAGING_WORKTREE_REFUSED")
        if self.git("remote","get-url","origin") not in ORIGINS:
            raise ValueError("STAGING_ORIGIN_REFUSED")
        if self.git("status","--porcelain","--untracked-files=no"):
            raise ValueError("TRACKED_WORKTREE_DIRTY")
        if self.git("rev-parse","HEAD") not in APPROVED:
            raise ValueError("UNKNOWN_STAGING_HEAD")
        try:self.git("cat-file","-e",sha+"^{commit}")
        except ValueError:self.git("fetch","--no-tags","origin",sha,timeout=90)
        if self.git("rev-parse",sha+"^{commit}")!=sha:
            raise ValueError("STAGING_SHA_MISMATCH")

    def external_poller_absent(self):
        lock=HOME/"zeynal-test-isolated/test-bot.lock"
        if lock.parent.is_symlink() or not lock.parent.is_dir():
            raise ValueError("STAGING_LOCK_DIRECTORY_REFUSED")
        fd=os.open(lock,os.O_RDONLY|os.O_NOFOLLOW)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid():
                raise ValueError("STAGING_LOCK_OWNER_OR_TYPE")
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise ValueError("EXTERNAL_STAGING_POLLER_ACTIVE")
        finally:os.close(fd)

    def running(self):
        return self.child is not None and self.child.poll() is None

    def stop(self):
        if not self.running():return
        # Only our own child/session, never an externally supplied PID.
        os.killpg(self.child.pid,signal.SIGINT)
        try:self.child.wait(timeout=40)
        except subprocess.TimeoutExpired:
            raise ValueError("STAGING_GRACEFUL_STOP_TIMEOUT")

    def read_output(self,child,events):
        try:
            while True:
                raw=child.stdout.readline(8192)
                if not raw:break
                line=raw.decode("utf-8","replace")
                # Only allowlisted event labels are ever sent to GitHub.
                with self.guard:
                    for event in SIGNALS:
                        if event in line:events.append(event)
                sys.stdout.write(line);sys.stdout.flush()
        finally:child.stdout.close()

    def start(self,sha):
        self.preflight(sha)
        if self.running() and self.release==sha:
            return dict(status="ALREADY_RUNNING",release_sha=sha)
        self.stop()
        self.external_poller_absent()
        previous=self.git("rev-parse","HEAD")
        if previous!=sha:self.git("switch","--detach",sha,timeout=40)
        if self.git("rev-parse","HEAD")!=sha:raise ValueError("STAGING_SHA_MISMATCH")
        env=dict(os.environ,TZ="Europe/Istanbul",PYTHONDONTWRITEBYTECODE="1",
            ZEYNAL_VISUAL_SUMMARY="1",ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED="1",
            ZEYNAL_NBA_P0_ARCHIVE_ROOT=str(HOME/"zeynal-nba-p0-data"),
            ZEYNAL_ROTATION_STAGING_SHA=sha)
        events=deque(maxlen=256)
        try:
            self.child=subprocess.Popen(["bash",str(WORKTREE/"scripts/run_isolated_test_bot.sh"),"--staging"],
                cwd=WORKTREE,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,start_new_session=True)
        except OSError:
            if previous!=sha:self.git("switch","--detach",previous,timeout=40)
            raise
        self.release=sha;self.events=events;self.started=utc()
        threading.Thread(target=self.read_output,args=(self.child,events),daemon=True).start()
        # Process creation is not a delivery or model-acceptance receipt.
        return dict(status="PROCESS_LAUNCHED_NOT_ACCEPTED",release_sha=sha)

    def report(self):
        value=status()
        with self.guard:events=list(self.events)
        value.update(managed_release_sha=self.release,managed_process_running=self.running(),
            process_started_at_utc=self.started,
            managed_exit_code=self.child.poll() if self.child is not None else None,
            application_started_observed="Application started" in events,
            polling_started_observed="Bot polling started" in events,
            recent_event_counts={s:events.count(s) for s in SIGNALS if s in events},
            recent_event_limit=256,raw_logs_uploaded=False,
            actual_telegram_delivery_verified=False)
        return value

    def task(self,name):
        if name=="status":return self.report()
        if name=="archive_access":
            return dict(archive=metadata(ARCHIVE),cycle=metadata(TARGET.parent),
                evidence=metadata(TARGET,open_file=True))
        if name=="activate":return self.start(CANDIDATE)
        if name=="rollback":return self.start(BASELINE)
        raise ValueError("TASK_REFUSED")


def utc():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def save(path,value):
    tmp=path.with_suffix(".tmp")
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"w") as f:
            json.dump(value,f);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if tmp.exists():tmp.unlink()


def poll_v2(token,issue,state_path,state,supervisor):
    verify_private(token,issue)
    endpoint=f"/issues/{issue}/comments"
    rows=[]
    for page in range(1,11):
        params=urllib.parse.urlencode(dict(since=state["since"],per_page=100,page=page))
        batch,more=api(token,endpoint+"?"+params)
        if not isinstance(batch,list):raise ValueError("COMMENT_LIST_REFUSED")
        rows.extend(batch)
        if not more:break
    else:raise ValueError("COMMENT_PAGE_LIMIT")
    for row in sorted(rows,key=lambda x:x["id"]):
        cid=row["id"];created=row.get("created_at","")
        if cid<=state["last_id"] or created<state["since"]:continue
        match=TASK.fullmatch(row.get("body",""))
        # Persist consumption before a potentially state-changing task.
        # A network failure must never replay an activation automatically.
        state["last_id"]=cid;save(state_path,state)
        if not match or row.get("user",{}).get("id")!=OWNER_ID or created!=row.get("updated_at"):continue
        try:
            age=(dt.datetime.now(dt.timezone.utc)-dt.datetime.fromisoformat(created.replace("Z","+00:00"))).total_seconds()
            if not 0<=age<=900:continue
            name=match.group(1);result=supervisor.task(name)
        except (ValueError,OSError,subprocess.SubprocessError) as exc:
            label=str(exc)
            result=dict(status="REFUSED",reason=label if re.fullmatch("[A-Z][A-Z0-9_]{1,80}",label) else type(exc).__name__)
        verify_private(token,issue)
        api(token,endpoint,{"body":"ZEYNAL-STAGING-RESULT-V2\n\n"+
            json.dumps(dict(task_id=cid,task=match.group(1),at_utc=utc(),result=result),sort_keys=True)})


def self_test():
    from unittest.mock import patch
    assert TASK.fullmatch("ZEYNAL-STAGING-V2 activate")
    assert not TASK.fullmatch("ZEYNAL-STAGING-V2 activate "+("a"*40))
    assert not TASK.fullmatch("ZEYNAL-STAGING-V2 exec id")
    assert not TASK.fullmatch("ZEYNAL-STAGING-V2 rollback\nextra")
    s=Supervisor()
    try:s.preflight("a"*40)
    except ValueError as exc:assert str(exc)=="RELEASE_NOT_APPROVED_LOCALLY"
    else:raise AssertionError("unapproved SHA accepted")
    with patch.object(s,"start",return_value={}) as start:
        s.task("activate");start.assert_called_once_with(CANDIDATE)
    with patch.object(s,"start",return_value={}) as start:
        s.task("rollback");start.assert_called_once_with(BASELINE)
    print("V2_DISPATCH_SELF_TEST_PASS (offline; not device acceptance)")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--self-test",action="store_true")
    parser.add_argument("--start-approved",action="store_true",
        help="Local opt-in: supervise the two exact approved staging releases")
    args=parser.parse_args()
    if args.self_test:self_test();return
    if not args.start_approved:parser.error("explicit local --start-approved required")
    token=getpass.getpass("Existing control-repo GitHub token: ")
    if not token or any(c.isspace() for c in token):raise SystemExit("TOKEN_REQUIRED")
    os.umask(0o077);STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid!=os.geteuid() or STATE.stat().st_mode&0o077:
        raise SystemExit("STATE_DIRECTORY_REFUSED")
    lock=os.open(STATE/"agent.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    supervisor=Supervisor()
    try:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        verify_private(token,1)
        path=STATE/"issue-1.json"
        if path.is_symlink():raise SystemExit("STATE_FILE_REFUSED")
        state=dict(since=utc(),last_id=0)
        save(path,state)
        # Local authorization starts the known baseline; remote activate is separate.
        print(json.dumps(supervisor.start(BASELINE)),flush=True)
        print("BRIDGE_READY_STAGING_V2",flush=True)
        while True:
            delay=30
            try:poll_v2(token,1,path,state,supervisor)
            except urllib.error.HTTPError as exc:
                print("GITHUB_HTTP",exc.code,flush=True);delay=300
            except (OSError,ValueError,KeyError,TypeError) as exc:
                print("POLL_ERROR",type(exc).__name__,flush=True);delay=300
            time.sleep(delay)
    finally:
        try:supervisor.stop()
        finally:os.close(lock)


if __name__=="__main__":
    main()
