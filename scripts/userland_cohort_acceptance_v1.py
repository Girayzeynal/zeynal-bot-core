#!/usr/bin/env python3
"""One-shot, explicitly local opt-in to exact cohort acceptance. No remote shell."""
import argparse
import datetime as dt
import fcntl
import getpass
import hashlib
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
import urllib.request

OWNER="Girayzeynal"
OWNER_ID=239171927
REPO=OWNER+"/zeynal-userland-control"
BASE="https://api.github.com/repos/"+REPO
ISSUE=2
SHA="583a9c52b5650d3c07b29bb5ce303effd45ae7e5"
PIN="c00070458f1893d6050db944266d9b6a53c933027d79227944580ce46679fcc0"
HOME=Path.home()
CHECKOUT=HOME/".local/share/zeynal-cohort-acceptance-v1/checkout"
ROOT=HOME/"zeynal-first-turn-v3.PDom8x"
SNAP=ROOT/"snapshot"
OUT=ROOT/"cohort-acceptance-v1-583a9c5"
TESTS=9
MAX_LOG=2*1024*1024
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
    info=path.lstat()
    if path.resolve()!=path or not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid():
        raise ValueError("COHORT_DIRECTORY_REFUSED")
    return path

def env():
    return dict(PATH="/usr/bin:/bin",HOME=str(HOME),LANG="C.UTF-8",TZ="Europe/Istanbul",
        PYTHONPATH=str(CHECKOUT),PYTHONDONTWRITEBYTECODE="1",OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0")

def git(*args):
    result=subprocess.run(["git","-C",str(CHECKOUT),*args],env=env(),
                          capture_output=True,text=True,timeout=15)
    if result.returncode:raise ValueError("COHORT_GIT_REFUSED")
    return result.stdout.strip()

def preflight():
    safe_dir(CHECKOUT);safe_dir(ROOT);safe_dir(SNAP)
    if git("rev-parse","HEAD")!=SHA:raise ValueError("COHORT_CHECKOUT_PIN")
    if git("status","--porcelain","--untracked-files=normal"):raise ValueError("COHORT_CHECKOUT_DIRTY")
    if git("remote","get-url","origin") not in ("https://github.com/Girayzeynal/zeynal-bot-core.git","https://github.com/Girayzeynal/zeynal-bot-core"):
        raise ValueError("COHORT_ORIGIN_REFUSED")
    p=SNAP/"snapshot.json"
    if p.is_symlink() or not p.is_file() or p.stat().st_size>32*1024**2:raise ValueError("COHORT_MANIFEST_REFUSED")
    if hashlib.sha256(p.read_bytes()).hexdigest()!=PIN or (SNAP/"snapshot.sha256").read_text().strip()!=PIN:
        raise ValueError("COHORT_SNAPSHOT_PIN")

TEST_PROGRAM="""import json,sys,unittest
def deny(event,args):
    if event in ('socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','subprocess.Popen','os.system','os.posix_spawn','os.exec'):
        raise PermissionError('COHORT_TEST_NETWORK_OR_CHILD_FORBIDDEN')
sys.addaudithook(deny)
suite=unittest.defaultTestLoader.discover('tests',pattern='test_runtime_cohort_cache.py')
r=unittest.TextTestRunner(verbosity=2).run(suite)
print(json.dumps(dict(status='UNIT_TEST_RESULT',tests=r.testsRun,failures=len(r.failures),errors=len(r.errors),skipped=len(r.skipped),expected_failures=len(r.expectedFailures),unexpected_successes=len(r.unexpectedSuccesses))),flush=True)
raise SystemExit(0 if r.wasSuccessful() and not r.skipped and not r.expectedFailures and r.testsRun==9 else 2)
"""

def worker(args,limit):
    preflight()
    fd,name=tempfile.mkstemp(prefix="cohort-worker-",suffix=".log",dir=OUT)
    print("LOCAL_LOG:",name,flush=True)
    with os.fdopen(fd,"wb") as log:
        p=subprocess.Popen([sys.executable,"-B",*args],cwd=CHECKOUT,env=env(),stdin=subprocess.DEVNULL,
            stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        start=time.monotonic()
        try:
            while p.poll() is None:
                if time.monotonic()-start>limit or os.fstat(log.fileno()).st_size>MAX_LOG:
                    raise ValueError("COHORT_WORKER_TIME_OR_LOG_LIMIT")
                time.sleep(.25)
        finally:
            if p.poll() is None:
                os.killpg(p.pid,signal.SIGTERM)
                try:p.wait(timeout=5)
                except subprocess.TimeoutExpired:os.killpg(p.pid,signal.SIGKILL);p.wait(timeout=5)
        rc=p.returncode
    if Path(name).stat().st_size>MAX_LOG:raise ValueError("COHORT_LOG_LIMIT")
    try:result=json.loads(Path(name).read_text(errors="replace").splitlines()[-1])
    except (ValueError,IndexError):raise ValueError("COHORT_WORKER_RECEIPT_MISSING")
    return rc,result

def num(value):
    if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=10**12:
        raise ValueError("COHORT_RECEIPT_NUMBER")
    return value

def pin(value):
    if not isinstance(value,str) or not re.fullmatch(r"[a-f0-9]{64}",value):raise ValueError("COHORT_RECEIPT_DIGEST")
    return value

def test_receipt(r,rc):
    if r.get("status")!="UNIT_TEST_RESULT":raise ValueError("COHORT_TEST_RECEIPT")
    out={k:num(r[k]) for k in ("tests","failures","errors","skipped","expected_failures","unexpected_successes")}
    out["passed"]=rc==0 and out["tests"]==TESTS and all(out[k]==0 for k in ("failures","errors","skipped","expected_failures","unexpected_successes"))
    return out

def result_receipt(r,rc):
    if rc or r.get("status")!="COHORT_CACHE_ACCEPTANCE_OBSERVED":raise ValueError("COHORT_PROFILE_NOT_COMPLETE")
    if r.get("release_sha")!=SHA or r.get("snapshot_sha256")!=PIN:raise ValueError("COHORT_RECEIPT_IDENTITY")
    for k in ("cohort_parity","model_parity","ledger_bytes_unchanged","ledger_matches_original_snapshot","exact_cutoff_only"):
        if r.get(k) is not True:raise ValueError("COHORT_RECEIPT_PARITY")
    if r.get("production_changed") is not False or r.get("provider_queries")!=0:raise ValueError("COHORT_RECEIPT_SAFETY")
    if r.get("integrity_mode")!="PREVIOUS_RAW_SHA_AND_UNCHANGED_FILE_METADATA":raise ValueError("COHORT_RECEIPT_MODE")
    out=dict(status="COHORT_CACHE_ACCEPTANCE_OBSERVED",release_sha=SHA,snapshot_sha256=PIN,cutoff_utc=num(r["cutoff_utc"]),
             cohort_parity=True,model_parity=True,ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,
             provider_queries=0,production_changed=False,exact_cutoff_only=True,integrity_mode=r["integrity_mode"])
    for phase in ("baseline","cold","warm"):
        v=r[phase]
        m=v["model"]
        out[phase]=dict(seconds=num(v["seconds"]),rows=num(v["rows"]),cohort_sha256=pin(v["cohort_sha256"]),
            model=dict(sha256=pin(m["sha256"]),training_games=num(m["training_games"]),seconds=num(m["seconds"])))
        if phase!="baseline":
            if type(v.get("cache_hit")) is not bool:raise ValueError("COHORT_RECEIPT_CACHE_STATE")
            out[phase].update(cache_hit=v["cache_hit"],physical_reads=num(v["physical_reads"]),
                physical_bytes=num(v["physical_bytes"]),metadata_checks=num(v["metadata_checks"]),
                dependency_count=num(v["dependency_count"]))
    a,b,c=(out[k] for k in ("baseline","cold","warm"))
    if len({v["cohort_sha256"] for v in (a,b,c)})!=1 or len({v["model"]["sha256"] for v in (a,b,c)})!=1 or len({v["rows"] for v in (a,b,c)})!=1:
        raise ValueError("COHORT_RECEIPT_HASH_MISMATCH")
    if len({v["model"]["training_games"] for v in (a,b,c)})!=1 or a["model"]["training_games"]<30:
        raise ValueError("COHORT_RECEIPT_TRAINING_MISMATCH")
    if not c["cache_hit"] or c["physical_reads"]!=0:raise ValueError("COHORT_WARM_PATH_FAILED")
    out.update(warm_target_pass=c["seconds"]<3,warm_zero_source_reads=True,cold_measurement_complete=not b["cache_hit"])
    return out

def post(token,r):
    verify_private(token,ISSUE)
    value=dict(at_utc=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               task="cohort_acceptance_v1",release_sha=SHA,snapshot_sha256=PIN,result=r)
    api(token,f"/issues/{ISSUE}/comments",{"body":"ZEYNAL-COHORT-RESULT-V1\n\n"+json.dumps(value,sort_keys=True,allow_nan=False)})

def self_test():
    from copy import deepcopy
    v=dict(seconds=1.2,rows=50,cohort_sha256="a"*64,model=dict(sha256="b"*64,training_games=35,seconds=.3),
           cache_hit=False,physical_reads=4,physical_bytes=200,metadata_checks=4,dependency_count=4)
    r=dict(status="COHORT_CACHE_ACCEPTANCE_OBSERVED",release_sha=SHA,snapshot_sha256=PIN,cutoff_utc=1000,
           cohort_parity=True,model_parity=True,ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,
           provider_queries=0,production_changed=False,exact_cutoff_only=True,
           integrity_mode="PREVIOUS_RAW_SHA_AND_UNCHANGED_FILE_METADATA",baseline=deepcopy(v),cold=deepcopy(v),
           warm=dict(deepcopy(v),cache_hit=True,physical_reads=0))
    r["raw_log"]="NOT_FOR_UPLOAD"
    assert result_receipt(r,0)["warm_target_pass"]
    assert "raw_log" not in result_receipt(r,0)
    for change in (dict(provider_queries=1),dict(production_changed=True),dict(release_sha="bad"),
                   dict(warm=dict(r["warm"],physical_reads=1)),dict(warm=dict(r["warm"],cohort_sha256="c"*64))):
        try:result_receipt(dict(r,**change),0)
        except ValueError:pass
        else:raise AssertionError("unsafe receipt accepted")
    print("COHORT_RUNNER_SELF_TEST_PASS",flush=True)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--accept-exact-cohort",action="store_true")
    a=p.parse_args()
    if a.self_test:self_test();return 0
    if not a.accept_exact_cohort:p.error("local explicit opt-in required")
    os.umask(0o077);preflight();safe_dir(OUT,True)
    token=getpass.getpass("Existing private control-repo GitHub token: ")
    if not token or any(c.isspace() for c in token):raise SystemExit("TOKEN_REQUIRED")
    verify_private(token,ISSUE)
    fd=os.open(OUT/"acceptance.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    tests=None
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        rc,r=worker(["-c",TEST_PROGRAM],180);tests=test_receipt(r,rc)
        post(token,dict(status="COHORT_DEVICE_TESTS_OBSERVED",tests=tests))
        if not tests["passed"]:print("COHORT_DEVICE_TESTS_FAILED",flush=True);return 2
        print("COHORT_DEVICE_TESTS_PASS",flush=True)
        rc,r=worker(["-m","hybrid_engine.runtime_cohort_cache","--snapshot",str(SNAP),
                     "--snapshot-sha",PIN,"--output",str(OUT),"--season","2026"],240)
        receipt=result_receipt(r,rc);receipt["tests"]=tests
        # Persist only the allowlisted receipt; network delivery failure never
        # changes the local scientific result.
        path=OUT/"acceptance-receipt.json"
        if path.is_symlink():raise ValueError("COHORT_RECEIPT_SYMLINK")
        tmp_fd,tmp_name=tempfile.mkstemp(prefix=".receipt-",dir=OUT)
        with os.fdopen(tmp_fd,"w") as f:
            json.dump(receipt,f,sort_keys=True);f.flush();os.fsync(f.fileno())
        os.replace(tmp_name,path)
        print(json.dumps(receipt,sort_keys=True),flush=True)
        post(token,receipt);return 0
    except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        reason=str(exc)
        if not re.fullmatch(r"COHORT_[A-Z0-9_]{1,100}",reason):reason=type(exc).__name__
        result=dict(status="COHORT_ACCEPTANCE_REFUSED",reason=reason,tests=tests,production_changed=False,provider_queries=0)
        print(json.dumps(result),flush=True)
        try:post(token,result)
        except (OSError,ValueError,KeyError,TypeError):print("COHORT_RECEIPT_DELIVERY_UNVERIFIED",flush=True)
        return 2
    finally:os.close(fd)

if __name__=="__main__":raise SystemExit(main())
