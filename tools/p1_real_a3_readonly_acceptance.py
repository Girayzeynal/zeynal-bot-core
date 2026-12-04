"""Isolated, no-network, read-only real A3 acceptance probe; never promotes forecasts."""
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

started = time.monotonic()
soft_deadline = started + 80.0

def deny(*args, **kwargs):
    raise PermissionError("P1_NETWORK_OR_WRITE_DENIED")

socket.socket.connect = deny
socket.socket.connect_ex = deny
socket.create_connection = deny
socket.getaddrinfo = deny

_orig_connect = sqlite3.connect
def sqlite_readonly(database, *args, **kwargs):
    if isinstance(database, (str, bytes, os.PathLike)) and str(database) != ":memory:":
        from urllib.parse import quote
        raw = os.fsdecode(database)
        if raw.startswith("file:"):
            from urllib.parse import urlsplit, parse_qs
            if parse_qs(urlsplit(raw).query).get("mode") != ["ro"]:
                return deny()
            database = raw
        else:
            database = "file:" + quote(str(Path(raw).resolve())) + "?mode=ro"
        kwargs["uri"] = True
    return _orig_connect(database, *args, **kwargs)
sqlite3.connect = sqlite_readonly

_orig_os_open = os.open
def safe_os_open(path, flags, *args, **kwargs):
    if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        return deny()
    return _orig_os_open(path, flags, *args, **kwargs)
os.open = safe_os_open

from ledger_reports import LedgerReports
from hybrid_engine.pipeline_orchestrator import QuantCalibrationCriticAgent

root = Path("/home/userland/zeynal-test-isolated/data")
db = root / "live-nba/nba-hybrid.sqlite"
if not db.is_file():
    print("ACCEPTANCE=BLOCKED_LEDGER_MISSING")
    sys.exit(2)

sqlite_diagnostic = {"path": str(db), "uri": db.as_uri() + "?mode=ro"}
try:
    with sqlite_readonly(sqlite_diagnostic["uri"], timeout=3.0) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
    sqlite_diagnostic["status"] = "READ_OK"
except sqlite3.Error as exc:
    sqlite_diagnostic.update(status="FAILED", error_type=type(exc).__name__,
        message=str(exc), sqlite_errorcode=getattr(exc,"sqlite_errorcode",None),
        sqlite_errorname=getattr(exc,"sqlite_errorname",None))
    print(json.dumps(dict(acceptance="NOT_ACCEPTED", sqlite_diagnostic=sqlite_diagnostic), ensure_ascii=False), flush=True)
    sys.exit(1)

import signal

class SoftDeadline(BaseException):
    pass

def stop_at_deadline(signum, frame):
    raise SoftDeadline("P1_A3_SOFT_DEADLINE")

import hybrid_engine.paired_archive_continuation as pac
_original_report_protocol = pac.report_protocol
protocol_timings = []
def timed_protocol(family, folder, labels, cutoff):
    begin = time.monotonic()
    try:
        return _original_report_protocol(family, folder, labels, cutoff)
    finally:
        protocol_timings.append(dict(family=family, path=str(folder.relative_to(root)),
                                     seconds=round(time.monotonic()-begin, 3)))
pac.report_protocol = timed_protocol

agent = QuantCalibrationCriticAgent({"ledger_reports": LedgerReports(db)}, root)
now = int(time.time())
attempts = 0
result = None
error = None
signal.signal(signal.SIGALRM, stop_at_deadline)
signal.setitimer(signal.ITIMER_REAL, max(0.001, soft_deadline - time.monotonic()))
try:
    while time.monotonic() < soft_deadline:
        attempts += 1
        agent.deadline = soft_deadline
        result = agent.audit(now)
        data = result.get("data") or {}
        paired = (data.get("reports") or {}).get("paired_archive") or {}
        coverage = paired.get("coverage") or {}
        if coverage.get("state") in ("COMPLETE", "COMPLETE_WITH_FAILURES"):
            break
        if not agent.paired_continuation_requested:
            break
        if not agent.paired_continuation:
            break
        if coverage.get("page_scanned", 0) == 0:
            break
except SoftDeadline:
    error = "SOFT_DEADLINE_80S"
except Exception as exc:
    error = type(exc).__name__
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)

elapsed = time.monotonic() - started
data = (result or {}).get("data") or {}
paired = (data.get("reports") or {}).get("paired_archive") or {}
coverage = paired.get("coverage") or {}
continuation = agent.paired_continuation
if continuation is not None:
    coverage = dict(coverage, scanned=continuation.position, total=len(continuation.members))
archives = paired.get("archives") or (continuation.archives if continuation else {})
eligible = sum(v.get("eligible_fixtures", 0) for v in archives.values()
               if isinstance(v, dict) and v.get("status") == "READ")
reviews = continuation.reviews if continuation else []
protocol_failed = [dict(index=i, family=v.get("family"), reason=v.get("reason"))
                   for i,v in enumerate(reviews) if v.get("status")=="FAILED"]
protocol_valid = [v for v in reviews if v.get("status")!="FAILED"]
protocol_status_counts = {}
for v in reviews:
    key = v.get("status", "UNKNOWN")
    protocol_status_counts[key] = protocol_status_counts.get(key, 0) + 1
protocol_exclusions = {}
for v in protocol_valid:
    for key, count in (v.get("exclusions") or {}).items():
        protocol_exclusions[key] = protocol_exclusions.get(key, 0) + count
paired_groups = sum(len(v.get("groups") or []) for v in protocol_valid)
paired_group_fixtures = sum(g.get("n", 0) for v in protocol_valid for g in (v.get("groups") or []))
archive_failed = {k:v.get("reason") for k,v in archives.items()
                  if isinstance(v,dict) and v.get("status")=="FAILED"}
errors = data.get("errors") or {}
complete = coverage.get("state") == "COMPLETE"
nba_eligible = archives.get("NBA", {}).get("eligible_fixtures") or 0
paired_unique = len({(base["league"], base["season"], base["fixture_id"])
                     for _, groups in (continuation.comparisons if continuation else [])
                     for rows in groups.values() for _, base in rows})
# This probe is for the observed 72-protocol, 138-NBA-label baseline.
# A larger valid inventory is fine; a partial or shrunk baseline is not.
accepted = (error is None and elapsed < 80.0 and complete and not errors
            and not archive_failed and not protocol_failed
            and coverage.get("scanned") == coverage.get("total") == len(reviews)
            and len(reviews) >= 72 and nba_eligible >= 138
            and paired_groups > 0 and paired_unique > 0)
print(json.dumps(dict(candidate="P1_A3_PARALLEL_FULL_80S", elapsed_seconds=round(elapsed, 3),
    attempts=attempts, status=(result or {}).get("status"),
    records=(result or {}).get("records"), eligible_fixtures=eligible,
    coverage=coverage, errors=errors, interruption=error,
    report_names=sorted((data.get("reports") or {}).keys()),
    slowest_protocols=sorted(protocol_timings, key=lambda x:x["seconds"], reverse=True)[:5],
    protocol_reads=len(protocol_timings),
    sqlite_diagnostic=sqlite_diagnostic,
    protocol_success_count=len(protocol_valid),
    protocol_failed_count=len(protocol_failed),
    protocol_status_counts=protocol_status_counts,
    protocol_failures=protocol_failed,
    protocol_exclusions=protocol_exclusions,
    paired_groups=paired_groups,
    paired_unique_fixtures=paired_unique,
    nba_eligible_fixtures=nba_eligible,
    baseline_protocols=72, baseline_nba_eligible=138,
    paired_status='COMPLETE' if accepted else coverage.get('state', 'UNAVAILABLE'),
    acceptance_scope='PAIRED_ARCHIVE_ONLY',
    paired_group_fixtures=paired_group_fixtures,
    archive_failures=archive_failed,
    archive_statuses={k:dict(status=v.get("status"), reason=v.get("reason"),
                             eligible_fixtures=v.get("eligible_fixtures"))
                      for k,v in archives.items() if isinstance(v,dict)},
    incomplete_reasons=[dict(family=v.get("family"),reason=v.get("reason"))
                        for v in (continuation.reviews if continuation else [])
                        if v.get("status")=="FAILED"][:10],
    acceptance="PAIRED_A3_PASS_ONLY" if accepted else "NOT_ACCEPTED"),
    ensure_ascii=False, default=str), flush=True)
sys.stdout.flush()
# The isolated process owns only read-only workers. On SIGALRM do not let
# Python's executor atexit join turn a reported deadline into exit 124.
if error == "SOFT_DEADLINE_80S":
    os._exit(1)
sys.exit(0 if accepted else 1)
