#!/usr/bin/env python3
"""C4-C7 maintenance-window shadow runner.

The legacy bot must already be stopped by the host-side maintenance wrapper.
This runner never starts, edits, or publishes the legacy/V3 production service.
A failed or deferred shadow restores the previous generation pointer atomically.
"""
import argparse
import json
import os
from pathlib import Path
import sys

from scripts import v3_fly_shadow as core
from hybrid_engine.compact_generation_reader import hexpin
from hybrid_engine.sequential_runtime import meminfo, MIB

def _is_legacy_main_process(cmdline, executable):
    argv=cmdline.split(b"\\0")
    return (any(v in (b"main.py",b"/app/main.py") for v in argv[:4])
            and b"--staging" not in argv
            and Path(executable).name.startswith("python"))

def assert_legacy_absent():
    found=[]
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            if not _is_legacy_main_process((p/"cmdline").read_bytes(),
                                           os.readlink(p/"exe")):
                continue
            found.append(int(p.name))
        except (OSError,IndexError):
            continue
    if found:
        raise ValueError("MAINTENANCE_LEGACY_PROCESS_STILL_RUNNING")
    return (0,"maintenance-window")

def maintenance_health():
    # No HTTP health check is expected while the legacy service is stopped.
    # The process-absence check above is the maintenance-mode invariant.
    assert_legacy_absent()
    return True

def emit(value):
    print(json.dumps(value,sort_keys=True,allow_nan=False),flush=True)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--incoming",type=Path,required=True)
    p.add_argument("--expected-model",required=True)
    p.add_argument("--expected-size",type=int,required=True)
    p.add_argument("--expected-manifest",required=True)
    a=p.parse_args()
    if not hexpin(a.expected_model) or not hexpin(a.expected_manifest):
        raise ValueError("MAINTENANCE_EXPECTED_PACKAGE")
    if not 0<a.expected_size<5*MIB:
        raise ValueError("MAINTENANCE_EXPECTED_SIZE")

    core.fly_identity()
    assert_legacy_absent()
    available=meminfo()["MemAvailable"]
    if available<16*MIB:
        emit(dict(status="C4_ADMISSION_DEFERRED_MEMORY",worker_started=False,
                  production_service_changed=False,publication_enabled=False,
                  fly_memory_verified=False,mem_available_bytes=available))
        return 75

    admitted=False
    pin=a.expected_manifest
    try:
        admission=core.admit(core.ROOT,a.incoming,a.expected_model,
                             a.expected_size,a.expected_manifest)
        admitted=True
        # Reuse the same audited worker and memory gates. Only the legacy
        # process/HTTP checks are replaced with a strict process-absence gate.
        core.production_identity=assert_legacy_absent
        core.health=maintenance_health
        result=core.shadow(core.ROOT,Path(__file__).resolve().parents[1],
                           a.expected_manifest,a.expected_model)
        gates=dict(result.get("gates",{}))
        old_gate=gates.pop("legacy_process_and_health_unchanged",False)
        gates["legacy_process_absent"]=bool(old_gate)
        result["gates"]=gates
        passed=result.get("status")=="C4_C7_FLY_SHADOW_PASS" and all(gates.values())
        if not passed:
            rollback=core.rollback(core.ROOT,pin)
            emit(dict(status="C4_C7_MAINTENANCE_SHADOW_NOT_ACCEPTED",
                      admission=admission,shadow=result,automatic_rollback=rollback,
                      production_service_changed=False,publication_enabled=False,
                      fly_memory_verified=False))
            return 75 if result.get("status","").endswith("DEFERRED_MEMORY") else 2
        emit(dict(status="C4_C7_MAINTENANCE_SHADOW_PASS",admission=admission,
                  shadow=result,automatic_rollback=None,legacy_process_absent=True,
                  production_service_changed=False,publication_enabled=False,
                  fly_memory_verified=True))
        return 0
    except BaseException:
        if admitted:
            state=core.load_state(core.ROOT)
            if state.get("active")==pin:
                core.rollback(core.ROOT,pin)
        raise

if __name__=="__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        reason=str(exc)
        emit(dict(status="MAINTENANCE_SHADOW_REFUSED",
                  reason=reason if reason.isascii() and reason.replace("_","").isalnum()
                  and len(reason)<120 else "MAINTENANCE_SHADOW_ERROR",
                  error_type=type(exc).__name__,fly_memory_verified=False,
                  publication_enabled=False,production_service_changed=False))
        raise SystemExit(2)
