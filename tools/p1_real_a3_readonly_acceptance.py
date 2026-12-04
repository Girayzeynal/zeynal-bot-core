"""Isolated, no-network, read-only real A3 acceptance probe; never promotes forecasts."""
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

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
        database = "file:" + quote(str(Path(database).resolve())) + "?mode=ro"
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

agent = QuantCalibrationCriticAgent({"ledger_reports": LedgerReports(db)}, root)
started = time.monotonic()
deadline = started + 80
now = int(time.time())
attempts = 0
last_scanned = -1
result = None
while time.monotonic() < deadline:
    attempts += 1
    agent.deadline = deadline
    result = agent.audit(now)
    data = result.get("data") or {}
    paired = (data.get("reports") or {}).get("paired_archive") or {}
    coverage = paired.get("coverage") or {}
    scanned = coverage.get("scanned", 0)
    if coverage.get("state") in ("COMPLETE", "COMPLETE_WITH_FAILURES"):
        break
    if not agent.paired_continuation_requested or scanned <= last_scanned:
        break
    last_scanned = scanned

elapsed = time.monotonic() - started
data = (result or {}).get("data") or {}
paired = (data.get("reports") or {}).get("paired_archive") or {}
coverage = paired.get("coverage") or {}
errors = data.get("errors") or {}
archives = paired.get("archives") or {}
eligible = sum(v.get("eligible_fixtures", 0) for v in archives.values()
               if isinstance(v, dict) and v.get("status") == "READ")
accepted = (elapsed < 90 and (result or {}).get("status") == "PASS"
            and coverage.get("state") == "COMPLETE" and not errors
            and coverage.get("scanned") == coverage.get("total")
            and eligible > 0)
print(json.dumps(dict(candidate="4fcf2c5a094071f4ed0275e6b9849427995b20f3",
    elapsed_seconds=round(elapsed, 3), attempts=attempts,
    status=(result or {}).get("status"), records=(result or {}).get("records"),
    eligible_fixtures=eligible, coverage=coverage, errors=errors,
    report_names=sorted((data.get("reports") or {}).keys()),
    acceptance="PASS" if accepted else "NOT_ACCEPTED"), ensure_ascii=False, default=str))
sys.exit(0 if accepted else 1)
