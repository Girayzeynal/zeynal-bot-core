"""One bounded, publication-closed inference process on the Fly guest."""
import argparse
import json
import os
from pathlib import Path
import resource
import sys
import time

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--package",required=True,type=Path)
    p.add_argument("--key",required=True,type=Path)
    p.add_argument("--as-limit",required=True,type=int)
    args=p.parse_args()
    if not 96*1024**2<=args.as_limit<=192*1024**2:
        raise ValueError("SHADOW_AS_LIMIT")
    if any(os.environ.get(k)!="1" for k in ("OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS")):
        raise ValueError("SHADOW_THREAD_LIMIT")
    resource.setrlimit(resource.RLIMIT_AS,(args.as_limit,args.as_limit))
    def deny(event,values):
        if event.startswith("socket.") or event in ("subprocess.Popen","os.system","os.posix_spawn","os.exec"):
            raise PermissionError("SHADOW_PROVIDER_OR_CHILD_FORBIDDEN")
        if event=="open" and isinstance(values[0],(str,bytes)):
            name=os.fsdecode(values[0])
            if name.startswith("/data/") and not name.startswith("/data/v3-compact/"):
                raise PermissionError("SHADOW_LEGACY_DATA_FORBIDDEN")
    sys.addaudithook(deny)
    # The inference worker never fits. nba_dynamic imports adaptive_models only
    # for fit-time cohort preparation; loading that research stack pulls in
    # unnecessary hierarchy/player dependencies and breaches the 192 MiB RSS
    # envelope. Install a fail-closed fit-only stub before importing the pinned
    # predictor. Prediction equations and all compact science pins stay intact.
    import types
    fit_module=types.ModuleType('hybrid_engine.adaptive_models')
    def forbidden_fit_input(*a,**k):raise RuntimeError('SHADOW_FIT_FORBIDDEN')
    fit_module.checked_rows=forbidden_fit_input
    fit_module.box_rows=forbidden_fit_input
    sys.modules.setdefault('hybrid_engine.adaptive_models',fit_module)
    from hybrid_engine.compact_generation_reader import CompactGeneration,read_key,MAX_AGE
    from hybrid_engine.compact_v3_adapter import predict_compact,numerical_signature
    from hybrid_engine import nba_dynamic
    from hybrid_engine.data import Abstain
    from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
    # No fit call is permitted even through an accidental future adapter change.
    def fit_forbidden(*a,**k):raise RuntimeError("SHADOW_FIT_FORBIDDEN")
    nba_dynamic.fit=fit_forbidden
    began=time.monotonic()
    with CompactGeneration(args.package,key=read_key(args.key)) as reader:
        at=int(time.time())
        if at-reader.manifest["cutoff_utc"]>MAX_AGE:
            raise ValueError("SHADOW_GENERATION_EXPIRED")
        targets=sorted(((v["target"]["fixture_start_utc"],k) for k,v in reader.fixtures()))
        for tip,key in targets:
            if tip-PREMATCH_MINIMUM_LEAD_SECONDS<=at:continue
            try:forecast=predict_compact(reader,key,cutoff_utc=at)
            except Abstain:continue
            sig=numerical_signature(forecast)
            reader.check_stable()
            result=dict(status="SHADOW_INFERENCE_COMPLETE",manifest_sha256=reader.manifest_sha256,
                        model_sha256=sig["model_sha256"],sample_sha256=sig["sample_sha256"],
                        scenarios=sig["scenarios"],fixture_id=key,cutoff_utc=at,
                        seconds=round(time.monotonic()-began,3),mean=sig["mean"],std=sig["std"],winner=sig["winner"],
                        fit_called=False,provider_queries=0,publication_enabled=False,
                        fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS")
            break
        else:raise ValueError("SHADOW_NO_ELIGIBLE_FIXTURE")
    result["peak_rss_bytes"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024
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
