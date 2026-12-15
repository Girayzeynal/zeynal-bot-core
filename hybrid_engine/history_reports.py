"""Per-fixture, read-only history view using the canonical LedgerReports verifier.

This module is intentionally outside the challenger protocol source-pin set:
history presentation is not an input to that immutable offline experiment.
It does not reimplement or weaken snapshot, receipt, or native-result checks.
"""
from contextlib import closing
import sqlite3
import time

from core.league_identity import resolve_league

MAX_HISTORY_FIXTURES = 1000
MAX_HISTORY_ROWS = 1000


def read_history(reader, league="NBA"):
    """Return valid fixture groups and count rejected groups without repairing them.

    Each candidate is still passed through LedgerReports.read(), the existing
    strict verifier. Alias matches returned by that method are filtered back to
    the exact canonical fixture. A malformed row that contaminates a candidate
    query causes that candidate to be rejected, never accepted.
    """
    code = resolve_league(league).code
    path = reader.path
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", forecasts=[], rejected_fixture_groups=0)
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"live_analysis_snapshots", "live_analysis_commit_receipts", "verified_analysis_results"}
        if not required <= tables:
            return dict(status="NO_VERIFIED_LIVE_SCHEMA", forecasts=[], rejected_fixture_groups=0)
        fixtures = [row[0] for row in db.execute(
            "SELECT DISTINCT fixture_id FROM live_analysis_snapshots WHERE league=? ORDER BY fixture_id LIMIT ?",
            (code, MAX_HISTORY_FIXTURES + 1)).fetchall()]
    if len(fixtures) > MAX_HISTORY_FIXTURES:
        raise ValueError("REPORT_SCAN_LIMIT")
    forecasts = []
    rejected = 0
    for fixture_id in fixtures:
        try:
            report = reader.read(code, fixture_id)
            if (not isinstance(report, dict) or report.get("status") != "VERIFIED_LIVE_REPORT" or
                    report.get("query_read_only") is not True):
                rejected += 1
                continue
            rows = [row for row in report.get("forecasts", [])
                    if row.get("fixture_id") == fixture_id and row.get("league") == code]
            if not rows or len(forecasts) + len(rows) > MAX_HISTORY_ROWS:
                rejected += 1
                continue
            forecasts.extend(rows)
        except (ValueError, TypeError, KeyError, OverflowError):
            rejected += 1
    forecasts.sort(key=lambda row: (row.get("created_utc") or 0, row.get("fixture_id") or ""), reverse=True)
    return dict(status="VERIFIED_LIVE_REPORT", scope="REGULATION_ONLY", groups=[], forecasts=forecasts,
                unique_fixtures=len({row["fixture_id"] for row in forecasts}),
                pending=sum(row.get("actual") is None for row in forecasts),
                rejected_fixture_groups=rejected, partial_archive=bool(rejected),
                research_backtests_included=False, query_read_only=True)
