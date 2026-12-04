"""Isolated, no-network, read-only real A3 acceptance probe; never promotes forecasts."""
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

started = time.monotonic()
resumable = '--resume-in-memory' in sys.argv[1:]
rolling_only = '--rolling-100' in sys.argv[1:]
three_leagues = '--three-leagues' in sys.argv[1:]
if three_leagues and rolling_only:
    raise SystemExit('THREE_LEAGUE_FULL_PROBE_REQUIRED')
index_dir = os.environ.get('ZEYNAL_A3_INDEX_DIR')
if index_dir:
    # Explicitly authorized derived index; never source archive writes.
    from hybrid_engine.paired_incremental_index import private_directory
    index_dir = str(private_directory(index_dir, Path('/home/userland/zeynal-test-isolated/data')))
# Separate multi-slice research acceptance; never a cold staging A3 PASS.
soft_deadline = started + (280.0 if resumable else 80.0)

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
        candidate = Path(path).absolute() if isinstance(path,(str,os.PathLike)) else None
        if not (index_dir and candidate is not None and candidate.parent == Path(index_dir)
                and candidate.name.startswith('.a3-') and candidate.suffix == '.tmp'
                and flags & os.O_EXCL and flags & os.O_CREAT):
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

reader = LedgerReports(db)
if three_leagues:
    from hybrid_engine.europe_live import EuropeanRegistry, EuropeanService
    from hybrid_engine.europe_reports import EuropeanReports, EuropeanReportRouter
    from hybrid_engine.data import local_path

    class NativeReadOnlyRegistry(EuropeanRegistry):
        def __init__(self, league, path):
            self.root = local_path(path)
            self.league = league

    class NativeReadOnlyService(EuropeanService):
        def __init__(self, league, path):
            self.league = league
            self.registry = NativeReadOnlyRegistry(league, path)

    class RequiredNativeReport:
        def __init__(self, league):
            self.league = league
            self.path = root/'europe'/league.lower()

        def read(self, league, fixture):
            if league != self.league or not self.path.is_dir():
                raise ValueError('EUROPE_INDEPENDENT_ARCHIVE_MISSING')
            return EuropeanReports(NativeReadOnlyService(league,self.path)).read(league,fixture)

    reader = EuropeanReportRouter(reader, {code: RequiredNativeReport(code)
                                          for code in ('EUROLEAGUE','EUROCUP')})
agent = QuantCalibrationCriticAgent({"ledger_reports": reader, "a3_index_dir": index_dir, "a3_rolling_only": rolling_only}, root)
now = int(time.time())
attempts = 0
result = None
error = None
signal.signal(signal.SIGALRM, stop_at_deadline)
signal.setitimer(signal.ITIMER_REAL, max(0.001, soft_deadline - time.monotonic()))
stages = []
try:
    if resumable:
        # Retain authenticated labels, cursor, reviews and pairs in memory.
        # No archive or checkpoint files are written.
        scan = pac.PairedArchiveContinuation(root, reader, now,index_dir=index_dir,window_only=rolling_only)
        agent.paired_continuation = scan
        agent.paired_continuation_requested = True
        stage_start = started
        while time.monotonic() < soft_deadline and len(stages) < 8:
            before = scan.position
            before_steps = scan._detail_summary('PENDING')['checkpoints']
            stage_deadline = min(stage_start + 60.0, soft_deadline)
            if before == len(scan.members):
                # Finalize in a fresh slice; never restart completed protocols.
                stage_deadline = min(stage_start + 75.0, soft_deadline)
                attempts += 1
                paired = scan.advance(int(time.time()), deadline=stage_deadline)
            else:
                paired = scan._pending_coverage()
                while time.monotonic() < stage_deadline and scan.position < len(scan.members):
                    if scan.position > before and stage_deadline-time.monotonic() < 18.0:
                        break
                    prev = scan.position
                    prev_steps = scan._detail_summary('PENDING')['checkpoints']
                    attempts += 1
                    paired = scan.advance(int(time.time()), deadline=stage_deadline,
                                          page_size=4, finalize=False)
                    if scan.position == prev and scan._detail_summary('PENDING')['checkpoints'] == prev_steps:
                        break
            stage = dict(index=len(stages)+1, scanned_from=before, scanned_to=scan.position,
                         total=len(scan.members), elapsed_seconds=round(time.monotonic()-stage_start, 3),
                         state=paired['coverage']['state'],
                         detail_checkpoints=scan._detail_summary(paired['coverage']['state'])['checkpoints'])
            stages.append(stage)
            print(json.dumps(dict(checkpoint=stage), ensure_ascii=False), flush=True)
            state = paired['coverage']['state']
            errs = {}
            if state == 'PENDING':
                errs['paired_archive'] = 'PAIRED_CONTINUATION_PENDING'
            elif state in ('COMPLETE_WITH_FAILURES','WINDOW_COMPLETE_WITH_FAILURES'):
                errs['paired_archive'] = 'PARTIAL_ARCHIVE_READ'
            result = dict(status='PAIRED_ONLY', records=scan.retained_pairs,
                          data=dict(reports=dict(paired_archive=paired), errors=errs))
            if state in ('COMPLETE', 'COMPLETE_WITH_FAILURES', 'WINDOW_COMPLETE', 'WINDOW_COMPLETE_WITH_FAILURES'):
                break
            if stage['elapsed_seconds'] >= 80.0:
                error = 'RESUME_SLICE_BUDGET_EXCEEDED'
                break
            if before == scan.position and stage['detail_checkpoints'] == before_steps:
                error = 'RESUME_NO_PROGRESS'
                break
            stage_start = time.monotonic()
    else:
        while time.monotonic() < soft_deadline:
            attempts += 1
            agent.deadline = soft_deadline
            result = agent.audit(now)
            data = result.get("data") or {}
            paired = (data.get("reports") or {}).get("paired_archive") or {}
            coverage = paired.get("coverage") or {}
            if coverage.get("state") in ("COMPLETE", "COMPLETE_WITH_FAILURES", "WINDOW_COMPLETE", "WINDOW_COMPLETE_WITH_FAILURES"):
                break
            if not agent.paired_continuation_requested:
                break
            if not agent.paired_continuation:
                break
            if coverage.get('page_scanned',0) == 0 and not (paired.get('detail_density') or {}).get('pending_protocols'):
                break
except SoftDeadline:
    error = "RESUMABLE_TOTAL_DEADLINE" if resumable else "SOFT_DEADLINE_80S"
except Exception as exc:
    error = type(exc).__name__ + ': ' + str(exc)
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
complete = coverage.get('state') == ('WINDOW_COMPLETE' if rolling_only else 'COMPLETE')
if continuation is not None:
    paired.update(continuation._details(coverage.get('state','PENDING')))
    if index_dir:
        protocol_timings = list(continuation.detail_timings)
nba_eligible = archives.get("NBA", {}).get("eligible_fixtures") or 0
paired_unique = len({(base["league"], base["season"], base["fixture_id"])
                     for _, groups in (continuation.comparisons if continuation else [])
                     for rows in groups.values() for _, base in rows})
if rolling_only:
    paired_unique = (paired.get('rolling_window') or {}).get('matched_unique_fixtures',0)
    if errors == {'paired_archive':'ROLLING_WINDOW_NOT_FULL_ACCEPTANCE'} and complete:
        errors = {}  # only the explicitly separate CLI window result may pass
league_coverage = {}
if three_leagues:
    from tools.p1_integrated_evidence import summarize_leagues
    league_coverage = summarize_leagues(archives, continuation.comparisons if continuation else [],
                                       coverage.get('state','UNAVAILABLE'), protocol_failed)
# This probe is for the observed 72-protocol, 138-NBA-label baseline.
# A larger valid inventory is fine; a partial or shrunk baseline is not.
budget_ok = (elapsed < 280.0 and bool(stages) and all(v["elapsed_seconds"] < 80.0 for v in stages)) if resumable else elapsed < 80.0
accepted = (error is None and budget_ok and complete and not errors
            and not archive_failed and not protocol_failed
            and coverage.get("scanned") == coverage.get("total") == len(reviews)
            and len(reviews) >= 72 and nba_eligible >= 138
            and paired_groups > 0 and paired_unique > 0
            and (not three_leagues or all(v['coverage_state']=='COMPLETE' for v in league_coverage.values())))
print(json.dumps(dict(candidate="P1_A3_RESUMABLE" if resumable else "P1_A3_PARALLEL_FULL_80S", elapsed_seconds=round(elapsed, 3),
    league_coverage=league_coverage if three_leagues else None,
    timing_acceptance=('PASS' if accepted and elapsed < 90.0 else 'NEEDS_SLICE' if (elapsed >= 90.0 or coverage.get('state')=='PENDING') else 'PARTIAL'),
    measurement_scope='ISOLATED_CONTINUATION' if resumable else 'ISOLATED_A3_AGENT_CALLS',
    staging_acceptance=False,
    stages=stages, cold_80s_pass=bool(accepted and elapsed < 80.0 and not resumable and not index_dir and not rolling_only),
    incremental_index=paired.get('incremental_index'), rolling_window=paired.get('rolling_window'),
    detail_density=paired.get('detail_density'),
    limit_reasons=sorted(set(paired.get('limit_reasons',[])) | ({error} if error else set()) | {v for v in errors.values() if any(k in v for k in ('LIMIT','BUDGET','DEADLINE','TIMEOUT','INTERRUPT'))}),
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
    paired_status=coverage.get('state', 'UNAVAILABLE'),
    acceptance_scope='THREE_LEAGUE_INDEXED_PAIRED_ONLY' if three_leagues else 'ROLLING_WINDOW_ONLY' if rolling_only else ('INDEXED_PAIRED_ARCHIVE_ONLY' if index_dir else ('RESUMABLE_PAIRED_ARCHIVE_ONLY' if resumable else 'PAIRED_ARCHIVE_ONLY')),
    paired_group_fixtures=paired_group_fixtures,
    archive_failures=archive_failed,
    archive_statuses={k:dict(status=v.get("status"), reason=v.get("reason"),
                             eligible_fixtures=v.get("eligible_fixtures"))
                      for k,v in archives.items() if isinstance(v,dict)},
    incomplete_reasons=[dict(family=v.get("family"),reason=v.get("reason"))
                        for v in (continuation.reviews if continuation else [])
                        if v.get("status")=="FAILED"][:10],
    acceptance=("THREE_LEAGUE_INDEXED_PASS_ONLY" if three_leagues else "ROLLING_WINDOW_PASS_ONLY" if rolling_only else ("PAIRED_INDEXED_PASS_ONLY" if index_dir else ("PAIRED_RESUMABLE_PASS_ONLY" if resumable else "PAIRED_A3_PASS_ONLY"))) if accepted else "NOT_ACCEPTED"),
    ensure_ascii=False, default=str), flush=True)
sys.stdout.flush()
# The isolated process owns only read-only workers. On SIGALRM do not let
# Python's executor atexit join turn a reported deadline into exit 124.
if error in ("SOFT_DEADLINE_80S", "RESUMABLE_TOTAL_DEADLINE"):
    os._exit(1)
sys.exit(0 if accepted else 1)
