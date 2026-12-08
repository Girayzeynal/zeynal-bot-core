#!/usr/bin/env python3
"""C4-C7: admit an authenticated package and try one safe Fly shadow turn.

Only /data/v3-compact is writable. The old bot, image, ledger, and publishing
paths are untouched. A low-memory refusal is not a shadow acceptance.
"""
import argparse
from contextlib import closing
import hmac
import http.client
import json
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import tempfile
import time

from hybrid_engine.compact_generation_reader import (
    CompactGeneration,read_key,encode,file_sha,hexpin,MAX_AGE)
from hybrid_engine.sequential_runtime import (
    serial_lane,meminfo,cgroup_memory,oom_count,budget,RESERVE,CONFIGURED_LIMIT,MIB)

ROOT=Path("/data/v3-compact")
MACHINE="830932f77d2598"
APP="zeynal-bot-core"
LEGACY="177e23527c4d3a4beba8f91323360f033fd56972"
STATE="shadow-state.json"

def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)

def private_dir(path):
    s=path.lstat()
    if (path.resolve()!=path or not stat.S_ISDIR(s.st_mode) or
        s.st_uid!=os.geteuid() or s.st_mode&0o077):
        raise ValueError("FLY_SHADOW_PRIVATE_DIRECTORY")

def atomic_state(root,state):
    body=encode(state)
    with tempfile.NamedTemporaryFile(dir=root,prefix=".shadow-state-",delete=False) as f:
        tmp=Path(f.name);f.write(body);f.flush();os.fsync(f.fileno())
    try:
        os.replace(tmp,root/STATE);sync_dir(root)
    finally:tmp.unlink(missing_ok=True)

def load_state(root):
    path=root/STATE
    if not path.exists() and not path.is_symlink():
        return dict(active=None,previous=None,publication_enabled=False)
    if path.is_symlink() or path.stat().st_size>4096:raise ValueError("FLY_SHADOW_POINTER")
    v=json.loads(path.read_bytes())
    if (set(v)!={"active","previous","publication_enabled"} or
        v["publication_enabled"] is not False or
        any(x is not None and not hexpin(x) for x in (v["active"],v["previous"]))):
        raise ValueError("FLY_SHADOW_POINTER")
    return v

def select_package(root,pin,key):
    if not hexpin(pin):raise ValueError("FLY_SHADOW_GENERATION_PIN")
    package=root/"generations"/pin
    private_dir(package)
    with CompactGeneration(package,key=key) as reader:
        if reader.manifest_sha256!=pin:raise ValueError("FLY_SHADOW_DIRECTORY_PIN")
        return dict(reader.manifest)

def admit(root,incoming,expected_model,expected_size,expected_manifest):
    private_dir(root);private_dir(root/"generations");private_dir(root/"incoming")
    private_dir(incoming);private_dir(incoming/"package")
    if incoming.parent!=root/"incoming":raise ValueError("FLY_SHADOW_INCOMING_SCOPE")
    with serial_lane(root/".shadow.lock"):
        uploaded=incoming/"key.upload";key=read_key(uploaded)
        key_path=root/".manifest.key"
        existing=key_path.exists() or key_path.is_symlink()
        if existing and not hmac.compare_digest(key,read_key(key_path)):
            raise ValueError("FLY_SHADOW_EXISTING_KEY_MISMATCH")
        package=incoming/"package"
        if {p.name for p in package.iterdir()}!={"generation.sqlite","manifest.json"}:
            raise ValueError("FLY_SHADOW_PACKAGE_FILES")
        total=sum(p.stat().st_size for p in package.iterdir())
        if total!=expected_size:raise ValueError("FLY_SHADOW_EXPECTED_SIZE")
        with CompactGeneration(package,key=key) as reader:
            manifest=dict(reader.manifest);pin=reader.manifest_sha256
        if pin!=expected_manifest:raise ValueError("FLY_SHADOW_EXPECTED_MANIFEST")
        if manifest["model_sha256"]!=expected_model:
            raise ValueError("FLY_SHADOW_EXPECTED_MODEL")
        if int(time.time())-manifest["cutoff_utc"]>MAX_AGE:
            raise ValueError("FLY_SHADOW_GENERATION_EXPIRED")
        state=load_state(root)
        if state["active"] is not None:
            old=select_package(root,state["active"],key)
            if old["cutoff_utc"]>manifest["cutoff_utc"]:
                raise ValueError("FLY_SHADOW_GENERATION_REGRESSION")
        destination=root/"generations"/pin
        if destination.exists() or destination.is_symlink():
            if select_package(root,pin,key)!=manifest:raise ValueError("FLY_SHADOW_EXISTING_CONFLICT")
        else:
            for p in package.iterdir():
                os.chmod(p,0o400)
                with p.open("rb") as f:os.fsync(f.fileno())
            sync_dir(package)
            # Directory rename is atomic on this volume. The private directory
            # and exclusive lane exclude competing publishers.
            os.rename(package,destination);sync_dir(root/"generations");sync_dir(incoming)
        if not existing:
            # First trusted SSH provisioning. Never replace an existing key.
            os.rename(uploaded,key_path)
            with key_path.open("rb") as f:os.fsync(f.fileno())
            sync_dir(root);sync_dir(incoming)
        else:uploaded.unlink();sync_dir(incoming)
        if state["active"]!=pin:
            atomic_state(root,dict(active=pin,previous=state["active"],publication_enabled=False))
        return dict(status="C4_SHADOW_PACKAGE_ADMITTED",manifest_sha256=pin,
                    model_sha256=expected_model,size_bytes=total,
                    file_sha256=manifest["file_sha256"],rollback_pointer=load_state(root),
                    hmac_verified=True,sqlite_integrity_verified=True,publication_enabled=False,
                    production_service_changed=False,shadow_volume_changed=True)

def rollback(root,expected):
    private_dir(root)
    with serial_lane(root/".shadow.lock"):
        state=load_state(root)
        if state["active"]!=expected:raise ValueError("FLY_SHADOW_ROLLBACK_CURRENT_CHANGED")
        previous=state["previous"]
        if previous is not None:select_package(root,previous,read_key(root/".manifest.key"))
        atomic_state(root,dict(active=previous,previous=expected,publication_enabled=False))
        return dict(status="C4_SHADOW_POINTER_ROLLED_BACK",state=load_state(root),
                    publication_enabled=False,production_service_changed=False)

def health():
    with closing(http.client.HTTPConnection("127.0.0.1",8080,timeout=2)) as con:
        con.request("GET","/health");r=con.getresponse()
        return r.status==200 and json.loads(r.read(4096)).get("ok") is True

def production_identity():
    found=[]
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():continue
        try:
            with (p/"cmdline").open("rb") as f:argv=f.read(16384).split(b"\0")
            if not any(v in (b"main.py",b"/app/main.py") for v in argv[:4]):continue
            if b"--staging" in argv or not Path(os.readlink(p/"exe")).name.startswith("python"):continue
            start=(p/"stat").read_text().rsplit(")",1)[1].split()[19]
            found.append((int(p.name),start))
        except (OSError,IndexError):continue
    if len(found)!=1:raise ValueError("FLY_SHADOW_LEGACY_PROCESS_IDENTITY")
    return found[0]

def fly_identity():
    if (os.environ.get("FLY_APP_NAME")!=APP or os.environ.get("FLY_MACHINE_ID")!=MACHINE
        or os.environ.get("ZEYNAL_RELEASE_SHA")!=LEGACY):
        raise ValueError("FLY_SHADOW_MACHINE_OR_RELEASE_CHANGED")
    if not any(l.split()[1]=="/data" for l in Path("/proc/mounts").read_text().splitlines()):
        raise ValueError("FLY_SHADOW_VOLUME_NOT_MOUNTED")
    private_dir(ROOT)

def shadow(root,source,expected_manifest,expected_model):
    with serial_lane(root/".shadow.lock"):
        state=load_state(root);pin=state["active"]
        if pin is None or pin!=expected_manifest:raise ValueError("FLY_SHADOW_EXPECTED_ACTIVE_CANDIDATE")
        base=dict(manifest_sha256=pin,publication_enabled=False,provider_queries=0,
                  production_service_changed=False,legacy_global_serialization_verified=False,
                  live_v3_publication_verified=False,fly_memory_verified=False)
        before=production_identity()
        if not health():raise ValueError("FLY_SHADOW_LEGACY_HEALTH")
        memory=meminfo();cg=cgroup_memory();limits=budget(memory,cg)
        base.update(memory_before=memory,cgroup_before=cg,**limits)
        if not limits["admitted"]:
            return dict(base,status="C5_C6_SHADOW_DEFERRED_MEMORY",
                        reason="INSUFFICIENT_SAFE_HEADROOM_NO_WORKER_STARTED",worker_started=False)
        before_oom=oom_count();min_available=memory["MemAvailable"]
        began=time.monotonic();reason=None
        env=dict(PATH=os.defpath,PYTHONPATH=str(source),PYTHONDONTWRITEBYTECODE="1",
                 OPENBLAS_NUM_THREADS="1",OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",
                 MALLOC_ARENA_MAX="1",TZ="Europe/Istanbul",PYTHONUNBUFFERED="1")
        cmd=[sys.executable,"-B","-m","hybrid_engine.fly_shadow_worker",
             "--package",str(root/"generations"/pin),"--key",str(root/".manifest.key"),
             "--as-limit",str(limits["worker_as_limit_bytes"])]
        with subprocess.Popen(cmd,cwd=source,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
            try:
                while child.poll() is None:
                    available=meminfo()["MemAvailable"];min_available=min(min_available,available)
                    current_cg=cgroup_memory()
                    if available<RESERVE or (current_cg is not None and current_cg["maximum"] is not None and
                        current_cg["maximum"]-current_cg["current"]<RESERVE):
                        reason="SHADOW_MEMORY_RESERVE";break
                    if time.monotonic()-began>60:
                        reason="SHADOW_DEADLINE";break
                    time.sleep(.05)
                if reason is not None:child.kill()
                out,err=child.communicate(timeout=5)
            finally:
                if child.poll() is None:child.kill();child.wait()
        min_available=min(min_available,meminfo()["MemAvailable"])
        after_cg=cgroup_memory();after_oom=oom_count()
        old_oom=None if cg is None else cg["oom_kill"]
        new_oom=None if after_cg is None else after_cg["oom_kill"]
        same_oom=after_oom==before_oom and old_oom==new_oom
        try:worker=json.loads(out) if len(out)<=65536 else {}
        except (ValueError,UnicodeError):worker={}
        if not isinstance(worker,dict):worker={}
        # Linux ru_maxrss for the sole child includes import and computation peaks.
        child_peak=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss*1024
        reported_peak=worker.get("peak_rss_bytes")
        peak=max(child_peak,reported_peak if type(reported_peak) is int else 0)
        healthy=production_identity()==before and health()
        gates=dict(worker_completed=child.returncode==0 and worker.get("status")=="SHADOW_INFERENCE_COMPLETE",
            generation_bound=worker.get("manifest_sha256")==pin and worker.get("model_sha256")==expected_model,
            scenario_count=worker.get("scenarios")==10000,
            no_fit=worker.get("fit_called") is False,provider_queries_zero=worker.get("provider_queries")==0,
            publication_closed=worker.get("publication_enabled") is False,
            rss_measured=0<peak<=limits["worker_as_limit_bytes"]<CONFIGURED_LIMIT,
            worker_rss_observed=type(reported_peak) is int and 0<reported_peak<=peak and child_peak>0,
            memory_reserve=min_available>=RESERVE and reason is None,
            oom_counter_unchanged=same_oom,legacy_process_and_health_unchanged=healthy,
            pointer_unchanged=load_state(root)==state)
        passed=all(gates.values())
        return dict(base,status="C4_C7_FLY_SHADOW_PASS" if passed else "C4_C7_FLY_SHADOW_NOT_ACCEPTED",
                    worker_started=True,fly_memory_verified=passed,worker=worker,gates=gates,
                    worker_exit=child.returncode,stop_reason=reason,peak_rss_bytes=peak,
                    child_peak_rss_bytes=child_peak,worker_reported_peak_rss_bytes=reported_peak,
                    min_guest_available_bytes=min_available,oom_before=before_oom,oom_after=after_oom,
                    seconds=round(time.monotonic()-began,3),cgroup_after=after_cg)

def emit(value):
    print(json.dumps(value,sort_keys=True,allow_nan=False),flush=True)

def main():
    p=argparse.ArgumentParser();p.add_argument("action",choices=("admit-shadow","shadow","rollback"))
    p.add_argument("--incoming",type=Path);p.add_argument("--expected-model")
    p.add_argument("--expected-size",type=int);p.add_argument("--expected-current");p.add_argument("--expected-manifest")
    args=p.parse_args()
    fly_identity()
    if args.action=="rollback":
        emit(rollback(ROOT,args.expected_current));return 0
    if not hexpin(args.expected_model) or not hexpin(args.expected_manifest):raise ValueError("FLY_SHADOW_EXPECTED_PACKAGE")
    if args.action=="admit-shadow":
        if not 0<args.expected_size<5*MIB:raise ValueError("FLY_SHADOW_EXPECTED_SIZE")
        if meminfo()["MemAvailable"]<16*MIB:
            emit(dict(status="C4_ADMISSION_DEFERRED_MEMORY",production_service_changed=False,
                      publication_enabled=False,fly_memory_verified=False));return 75
        emit(admit(ROOT,args.incoming,args.expected_model,args.expected_size,args.expected_manifest))
    result=shadow(ROOT,Path(__file__).resolve().parents[1],args.expected_manifest,args.expected_model);emit(result)
    return 0 if result["fly_memory_verified"] else 75 if result["status"].endswith("DEFERRED_MEMORY") else 2

if __name__=="__main__":
    try:raise SystemExit(main())
    except Exception as exc:
        message=str(exc)
        emit(dict(status="FLY_SHADOW_REFUSED",reason=message if message.isascii() and
                  message.replace("_","").isalnum() and len(message)<120 else "FLY_SHADOW_OPERATION_ERROR",
                  error_type=type(exc).__name__,errno=getattr(exc,"errno",None),
                  fly_memory_verified=False,publication_enabled=False,production_service_changed=False))
        raise SystemExit(2)
