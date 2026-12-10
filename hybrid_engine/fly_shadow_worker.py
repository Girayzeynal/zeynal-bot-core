"""One bounded, publication-closed inference process on the Fly guest.

The inference path is deliberately standard-library-only.  It reproduces the
pinned NBA recency/opponent-rate equations with a small pure-Python RQMC worker,
rather than importing NumPy/BLAS, the compact presentation adapter, or fit-time
research modules into the 192 MiB guest process.
"""
import argparse
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import random
import resource
import struct
import sys
import time
import tracemalloc
from statistics import NormalDist


VERSION = "NBA_RECENCY_OPPONENT_RATE_CORRELATED_RQMC_V3"
POLICY = dict(half_life_days=14.,minimum_games=30,minimum_team_games=6,maximum_team_age_days=14,
    maximum_history_games=3000,scenarios=10000,seed=20261118,coefficient_prior_sd=5.,
    covariance_shrinkage=.5,minimum_lead_seconds=300,refresh_seconds=21600)
BASES = (2,3,5,7,11,13,17,19)
SCENARIOS = 10000


def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def _vector(teams,own,other,home):
    if own not in teams or other not in teams:raise ValueError("SHADOW_UNKNOWN_TARGET_TEAM")
    out=[0.0]*(2+2*len(teams));out[0]=1.0;out[1]=float(home)
    out[2+teams.index(own)]=1.0;out[2+len(teams)+teams.index(other)]=1.0
    return out


def _cholesky(matrix):
    n=len(matrix);lower=[[0.0]*n for _ in range(n)]
    for i in range(n):
        for j in range(i+1):
            value=matrix[i][j]-sum(lower[i][k]*lower[j][k] for k in range(j))
            if i==j:
                if not value>0.0:raise ValueError("SHADOW_COVARIANCE_NOT_POSITIVE_DEFINITE")
                lower[i][j]=math.sqrt(value)
            else:lower[i][j]=value/lower[j][j]
    return lower


def _weighted(values,weights):
    total=sum(weights)
    if total<=0:raise ValueError("SHADOW_EMPTY_RECENCY_WEIGHTS")
    return sum(v*w for v,w in zip(values,weights))/total


def _peak_rss_bytes():
    # /proc status belongs to this post-exec process image; getrusage.ru_maxrss
    # can retain the forked test parent's historical high-water mark.
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            fields=line.split()
            if len(fields)>=2 and fields[1].isdigit():return int(fields[1])*1024
    raise ValueError("SHADOW_RSS_METRIC_UNAVAILABLE")


def _predict(model,target,cutoff):
    p=model["payload"]
    if (p.get("format")!=VERSION or p.get("policy")!=POLICY
            or p.get("production_enabled") is not False
            or model.get("sha256")!=hashlib.sha256(json.dumps(p,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()):
        raise ValueError("SHADOW_MODEL_PIN")
    if (not 0<p["cutoff_utc"]<=p["prepared_at_utc"]<=cutoff
            or cutoff>=target["fixture_start_utc"]-POLICY["minimum_lead_seconds"]
            or target["fixture_id"] in p["training_ids"]
            or (target["league"],target["season"])!=("NBA",p["season"])
            or p["training_available_max"]>p["cutoff_utc"]):
        raise ValueError("SHADOW_MODEL_OR_PREMATCH_CLOCK")
    history=p["training"]
    profiles=[]
    for side in ("home","away"):
        tid=target[side+"_team_id"]
        entries=sorted((r for r in history if tid in (r["home"],r["away"])),key=lambda r:r["start"])
        if len(entries)<6 or cutoff-max(r["start"] for r in entries)>14*86400:
            raise ValueError("SHADOW_RECENT_TEAM_HISTORY_REQUIRED")
        entries=entries[-10:]
        weights=[2**(-(cutoff-r["start"])/(86400*POLICY["half_life_days"])) for r in entries]
        q=[]
        for quarter in range(4):
            q.append(_weighted([r["quarters"][quarter][0 if tid==r["home"] else 1] for r in entries],weights))
        total=sum(q)
        if total<=0:raise ValueError("SHADOW_PERIOD_PROFILE_INVALID")
        profiles.append([v/total for v in q])
    recent={}
    for tid in (target["home_team_id"],target["away_team_id"]):
        entries=sorted((r for r in history if tid in (r["home"],r["away"])),key=lambda r:r["start"])[-10:]
        for row in entries:recent[row["fixture_id"]]=row
    recent_rows=list(recent.values())
    rw=[2**(-(cutoff-r["start"])/(86400*POLICY["half_life_days"])) for r in recent_rows]
    pace=_weighted([r["pace"] for r in recent_rows],rw)
    teams=p["teams"]
    x=[_vector(teams,target[s+"_team_id"],target[o+"_team_id"],s=="home")
       for s,o in (("home","away"),("away","home"))]
    coefficients=p["coefficients"]
    rates=[sum(a*b for a,b in zip(row,coefficients)) for row in x]
    means=[v*pace/100 for v in rates]
    if any(v<50 or v>180 for v in means):raise ValueError("SHADOW_SCORE_OUT_OF_RANGE")
    quarter=[[profiles[s][q]*means[s] for s in range(2)] for q in range(4)]
    project=[[0.0,0.0] for _ in range(8)]
    for q in range(4):
        for side in range(2):project[2*q+side][side]=profiles[side][q]*pace/100
    pc=p["parameter_covariance"]
    parameter_projection=[[sum(x[i][a]*pc[a][b]*x[j][b] for a in range(len(x[i])) for b in range(len(x[j])))
                            for j in range(2)] for i in range(2)]
    residual=p["residual_covariance"]
    covariance=[]
    for i in range(8):
        row=[]
        for j in range(8):
            projected=sum(project[i][a]*parameter_projection[a][b]*project[j][b]
                          for a in range(2) for b in range(2))
            row.append(float(residual[i][j])+projected)
        covariance.append(row)
    lower=_cholesky(covariance)
    rng=random.Random(POLICY["seed"]);shifts=[rng.random() for _ in BASES];normal=NormalDist()
    means_flat=[quarter[q][s] for q in range(4) for s in range(2)]
    sums=[0.0]*8;squares=[0.0]*8;wins=[0,0,0]
    hasher=hashlib.sha256();hasher.update(b"<i4");hasher.update(b"(10000, 4, 2)")
    for scenario in range(1,SCENARIOS+1):
        z=[]
        for j,base in enumerate(BASES):
            index=scenario;factor=1.0;value=0.0
            while index:
                factor/=base;value+=factor*(index%base);index//=base
            u=(value+shifts[j])%1.0
            z.append(normal.inv_cdf(min(1-1e-12,max(1e-12,u))))
        path=[]
        for j in range(8):
            noise=sum(z[k]*lower[j][k] for k in range(j+1))
            score=max(0,int(round(means_flat[j]+noise)))
            path.append(score);sums[j]+=score;squares[j]+=score*score
        hasher.update(struct.pack("<8i",*path))
        home=sum(path[0::2]);away=sum(path[1::2])
        wins[0 if home>away else 1 if home==away else 2]+=1
    means_out=[[sums[2*q+s]/SCENARIOS for s in range(2)] for q in range(4)]
    std_out=[[math.sqrt(max(0.0,squares[2*q+s]/SCENARIOS-means_out[q][s]**2)) for s in range(2)] for q in range(4)]
    winner=[v/SCENARIOS for v in wins]
    return dict(mean=means_out,std=std_out,winner=winner,sample_sha256=hasher.hexdigest(),
                model_sha256=model["sha256"],scenarios=SCENARIOS,sampler="PURE_PYTHON_RANDOM_SHIFTED_HALTON_8D")


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--package",required=True,type=Path)
    p.add_argument("--key",required=True,type=Path)
    p.add_argument("--as-limit",required=True,type=int)
    args=p.parse_args()
    if not 96*1024**2<=args.as_limit<=192*1024**2:raise ValueError("SHADOW_AS_LIMIT")
    if any(os.environ.get(k)!="1" for k in ("OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS")):
        raise ValueError("SHADOW_THREAD_LIMIT")
    resource.setrlimit(resource.RLIMIT_AS,(args.as_limit,args.as_limit))
    tracemalloc.start(1)
    gc.collect()
    if len(os.listdir('/proc/self/task')) != 1:
        raise ValueError('SHADOW_SINGLE_THREAD_REQUIRED')
    forbidden = {'numpy','scipy','hybrid_engine.compact_v3_adapter','hybrid_engine.nba_dynamic'}
    if forbidden.intersection(sys.modules):
        raise ValueError('SHADOW_HEAVY_IMPORT_FORBIDDEN')
    def deny(event,values):
        if event.startswith("socket.") or event in ("subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("SHADOW_PROVIDER_OR_CHILD_FORBIDDEN")
        if event=="open" and isinstance(values[0],(str,bytes)):
            name=os.fsdecode(values[0])
            if name.startswith("/data/") and not name.startswith("/data/v3-compact/"):
                raise PermissionError("SHADOW_LEGACY_DATA_FORBIDDEN")
    sys.addaudithook(deny)
    from hybrid_engine.compact_generation_reader import CompactGeneration,read_key,MAX_AGE
    from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
    global POLICY
    POLICY["minimum_lead_seconds"]=PREMATCH_MINIMUM_LEAD_SECONDS
    began=time.monotonic()
    with CompactGeneration(args.package,key=read_key(args.key)) as reader:
        at=int(time.time())
        if (not reader.manifest["created_at_utc"]<=at<=int(time.time())
                or at-reader.manifest["cutoff_utc"]>MAX_AGE):
            raise ValueError("SHADOW_GENERATION_EXPIRED")
        eligible=[]
        for key,record in reader.fixtures():
            target=record["target"]
            if (record["fixture_evidence"]=="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS"
                    and target["fixture_id"]==key
                    and target["fixture_start_utc"]-PREMATCH_MINIMUM_LEAD_SECONDS>at):
                eligible.append((target["fixture_start_utc"],key,target))
        if not eligible:raise ValueError("SHADOW_NO_ELIGIBLE_FIXTURE")
        _,key,target=min(eligible)
        model=reader.model()
        gc.collect()
        result=_predict(model,target,at)
        reader.check_stable()
        result.update(status="SHADOW_INFERENCE_COMPLETE",manifest_sha256=reader.manifest_sha256,
                      fixture_id=key,cutoff_utc=at,seconds=round(time.monotonic()-began,3),
                      fit_called=False,provider_queries=0,publication_enabled=False,
                      fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS")
        del model,target,eligible
        gc.collect()
    gc.collect()
    traced_current,traced_peak=tracemalloc.get_traced_memory()
    result['tracemalloc_current_bytes']=traced_current
    result['tracemalloc_peak_bytes']=traced_peak
    tracemalloc.stop()
    result['peak_rss_bytes']=_peak_rss_bytes()
    print(json.dumps(result,sort_keys=True,allow_nan=False),flush=True)


if __name__=="__main__":
    try:main()
    except BaseException as exc:
        reason=str(exc)
        print(json.dumps(dict(status="SHADOW_INFERENCE_REFUSED",
             reason=reason if reason.isascii() and reason.replace("_","").isalnum() and len(reason)<120
             else "SHADOW_INFERENCE_ERROR",error_type=type(exc).__name__,provider_queries=0,
             publication_enabled=False)),flush=True)
        raise SystemExit(2)
