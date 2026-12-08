#!/usr/bin/env python3
"""Bounded production identity and native-input inventory. No application imports.

Never initializes a database, copies a volume, changes a release, calls a
sports provider or enables publication. Schema compatibility is preliminary,
not a full audit or proof of production V3 execution.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from contextlib import closing

APP = "zeynal-bot-core"
TABLES = {"live_analysis_snapshots", "live_analysis_commit_receipts",
          "verified_analysis_results"}
NATIVE_FIELDS = ("input_asset", "prepared_asset", "source_assets",
                 "parameter_fit_cutoff_utc", "feature_cutoff_utc",
                 "simulation_completed_at_utc", "prepared_artifact_sha256")
ALLOWED_ENV = {"ZEYNAL_RELEASE_SHA", "FLY_APP_NAME", "FLY_MACHINE_ID",
               "PREDICTION_LEDGER_DB", "ZEYNAL_HYBRID_RESEARCH_DIR"}

def pin(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()

def regular(path):
    try:
        return path.resolve() == path and stat.S_ISREG(path.lstat().st_mode)
    except (OSError, RuntimeError):
        return False

def directory(path):
    try:
        return path.resolve() == path and stat.S_ISDIR(path.lstat().st_mode)
    except (OSError, RuntimeError):
        return False

def running_main():
    found = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            with (p / "cmdline").open("rb") as f:
                argv = f.read(65536).split(b"\0")
            if not any(v in (b"main.py", b"/app/main.py") for v in argv[:4]):
                continue
            if b"--staging" in argv or not Path(os.readlink(p / "exe")).name.startswith("python"):
                continue
            start = (p / "stat").read_text().rsplit(")", 1)[1].split()[19]
            with (p / "environ").open("rb") as f:
                raw = f.read(512 * 1024 + 1)
            if len(raw) > 512 * 1024:
                continue
            env = {}
            for item in raw.split(b"\0"):
                key, sep, value = item.partition(b"=")
                name = key.decode("ascii", "ignore")
                if sep and name in ALLOWED_ENV:
                    env[name] = value.decode("utf-8", "strict")
            after = (p / "stat").read_text().rsplit(")", 1)[1].split()[19]
            if start == after:
                found.append((int(p.name), start, env))
        except (OSError, ValueError, IndexError, UnicodeError):
            continue
    return found

def db_inventory(path):
    result = {"present": regular(path), "schema_observed": False}
    if not result["present"]:
        return result
    try:
        with path.open("rb") as f:
            header = f.read(100)
        if not header.startswith(b"SQLite format 3\x00"):
            raise ValueError("SQLITE_HEADER")
        # Opening a live WAL DB must not create missing sidecars.
        if header[18:20] == b"\x02\x02" and not all(
                regular(Path(str(path) + s)) for s in ("-wal", "-shm")):
            raise ValueError("WAL_SIDECARS_NOT_OBSERVED")
        deadline = time.monotonic() + 5
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.execute("BEGIN")
            tables = {v[0] for v in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' LIMIT 256")}
            result["required_tables_present"] = sorted(TABLES & tables)
            if not TABLES <= tables:
                result["reason"] = "NATIVE_TABLES_MISSING"
                return result
            result["schema_observed"] = True
            # Bounded observation only. No source payload leaves the machine.
            rows = db.execute(
                "SELECT s.league, CASE WHEN length(CAST(s.payload AS BLOB))<=524288 "
                "THEN s.payload END, s.sha256, r.snapshot_sha256 "
                "FROM live_analysis_snapshots s JOIN live_analysis_commit_receipts r "
                "USING(league,fixture_id,model_digest) LIMIT 1001")
            counts = {}; native = 0; incomplete = 0; mismatch = 0; total = 0; size = 0
            for league, raw, sha, receipt_sha in rows:
                total += 1
                size += len(raw.encode('utf-8')) if isinstance(raw, str) else 0
                if total > 1000 or size > 48 * 1024 * 1024 or time.monotonic() >= deadline:
                    result["sample_truncated"] = True
                    break
                label = league if league in ("NBA", "EUROLEAGUE", "EUROCUP") else "OTHER"
                counts[label] = counts.get(label, 0) + 1
                if sha != receipt_sha:
                    mismatch += 1
                if label == "NBA":
                    try:
                        p = json.loads(raw) if raw is not None else {}
                        if not isinstance(p, dict) or not all(k in p for k in NATIVE_FIELDS):
                            incomplete += 1
                        else:
                            native += 1
                    except (ValueError, TypeError):
                        incomplete += 1
            result.update(committed_sample_counts=counts, nba_native_field_rows=native,
                          nba_missing_native_fields=incomplete, receipt_pin_mismatches=mismatch,
                          sample_truncated=result.get("sample_truncated", False),
                          native_shape_only_not_scientifically_audited=True)
    except (OSError, sqlite3.Error, ValueError) as exc:
        result.update(schema_observed=False, error_type=type(exc).__name__,
                      reason=str(exc) if isinstance(exc, ValueError) and
                      str(exc) in ("SQLITE_HEADER", "WAL_SIDECARS_NOT_OBSERVED")
                      else "READ_ONLY_INVENTORY_REFUSED")
    return result

def count_files(path, prefix=None):
    if not directory(path):
        return {"present": False}
    count = scanned = 0
    try:
        with os.scandir(path) as items:
            for item in items:
                scanned += 1
                if scanned > 4096:
                    return {"present": True, "files_observed": count, "scan_truncated": True}
                if item.is_file(follow_symlinks=False) and (
                        prefix is None or item.name.startswith(prefix)):
                    count += 1
        return {"present": True, "files_observed": count, "scan_truncated": False}
    except OSError:
        return {"present": True, "scan_refused": True}

def inspect():
    app = os.getenv("FLY_APP_NAME")
    machine = os.getenv("FLY_MACHINE_ID")
    processes = running_main()
    report = dict(format="PRODUCTION_V3_READ_ONLY_PREFLIGHT_V1",
                  observed_at_utc=int(time.time()), app_identity_match=app == APP,
                  fly_machine_id=machine if machine and re.fullmatch(r"[0-9a-f]{1,32}", machine) else None,
                  main_default_process_count=len(processes),
                  data_mount_present=os.path.ismount("/data"),
                  provider_queries=0, production_changed=False, publication_enabled=False,
                  publication_scope='NEW_V3_PREFLIGHT_ONLY_NOT_EXISTING_PRODUCTION',
                  production_live_v3_worker_integration_verified=False,
                  rollback_identity_verified=False)
    if app != APP or len(processes) != 1:
        report.update(status="PRODUCTION_IDENTITY_NOT_ACCEPTED")
        return report
    pid, start, env = processes[0]
    sha = env.get("ZEYNAL_RELEASE_SHA", "")
    report["live_release_sha"] = sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None
    report["process_start_ticks"] = start
    report["live_pid"] = pid
    report["process_machine_identity_match"] = bool(machine and
        env.get("FLY_MACHINE_ID") == machine and env.get("FLY_APP_NAME") == APP)
    if not report["data_mount_present"]:
        report.update(status="PRODUCTION_VOLUME_NOT_OBSERVED")
        return report
    ledger = Path(env.get("PREDICTION_LEDGER_DB", "/data/prediction_ledger.sqlite")).absolute()
    if Path("/data") not in ledger.parents or ledger.resolve() != ledger:
        report.update(status="PRODUCTION_LEDGER_SCOPE_REFUSED")
        return report
    report["production_ledger"] = db_inventory(ledger)
    # Candidate locations, not assumptions of deployed native state.
    native = Path("/data/live-nba")
    report["native_volume_inventory"] = {
        "ledger": db_inventory(native / "nba-hybrid.sqlite"),
        "assets": count_files(native / "assets"),
        "feature_feeds": count_files(Path("/data/adaptive-v2/inputs"), "feed-"),
        "native_history": count_files(Path("/data/adaptive-v2/inputs/native")),
        "boxes": count_files(Path("/data/adaptive-v2/inputs/boxes"))}
    report["optional_isolated_research_configured"] = bool(env.get("ZEYNAL_HYBRID_RESEARCH_DIR"))
    research = env.get("ZEYNAL_HYBRID_RESEARCH_DIR")
    if research:
        p = Path(research).absolute()
        if directory(p) and p != Path("/data") and Path("/data") not in p.parents:
            report["optional_isolated_research_inventory"] = {
                "ledger": db_inventory(p / "nba-hybrid.sqlite"),
                "assets": count_files(p / "assets")}
    report.update(status="PRODUCTION_PREFLIGHT_OBSERVED_NOT_RELEASE_ACCEPTANCE",
                  generation_transfer_verified=False, production_publication_gate="CLOSED")
    return report

if __name__ == "__main__":
    try:
        r = inspect()
    except Exception as exc:
        r = dict(format="PRODUCTION_V3_READ_ONLY_PREFLIGHT_V1", status="PREFLIGHT_REFUSED",
                 error_type=type(exc).__name__, provider_queries=0, production_changed=False,
                 publication_enabled=False, production_live_v3_worker_integration_verified=False)
    print(json.dumps(dict(payload=r, sha256=pin(r)), sort_keys=True, allow_nan=False))
