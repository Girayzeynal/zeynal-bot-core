"""Per-model, per-fixture read-only history using the operational verifier.

This module never repairs or rewrites production archive data. Every committed
model row is independently passed through RuntimeLedgerReports, so one corrupt
model record cannot hide a valid sibling record for the same fixture.
"""
from contextlib import closing
import sqlite3
import time

from core.league_identity import resolve_league
from hybrid_engine.runtime_reports import RuntimeLedgerReports

MAX_HISTORY_FIXTURES = 1000
MAX_HISTORY_ROWS = 1000

# These indicate a failed/bounded archive read, not a bad individual record.
_ARCHIVE_FAILURES = frozenset({
    "REPORT_SCAN_LIMIT",
    "REPORT_READ_BYTES_LIMIT",
    "REPORT_FIXTURE_ID_REQUIRED",
    "REPORT_SYMLINK_REFUSED",
})


def _error_code(exc):
    value = str(exc)
    if value and value.isascii() and value.replace("_", "").isalnum() and value.upper() == value:
        return value[:120]
    return "REPORT_VALIDATION_FAILED"


def read_history(reader, league="NBA"):
    """Return independently verified committed model rows.

    Receipt-less snapshots are counted separately and are never candidates for
    verified history. A validation failure rejects only its exact model row.
    SQLite/filesystem/runtime failures abort the whole read (fail closed).
    """
    if not isinstance(reader, RuntimeLedgerReports):
        raise TypeError("HISTORY_REQUIRES_RUNTIME_LEDGER_VERIFIER")
    code = resolve_league(league).code
    path = reader.path
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", forecasts=[], rejected_fixture_groups=0,
                    rejected_model_records=0, unconfirmed_snapshot_groups=0)
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"live_analysis_snapshots", "live_analysis_commit_receipts",
                    "verified_analysis_results"}
        if not required <= tables:
            return dict(status="NO_VERIFIED_LIVE_SCHEMA", forecasts=[],
                        rejected_fixture_groups=0, rejected_model_records=0,
                        unconfirmed_snapshot_groups=0)

        fixture_ids = [row[0] for row in db.execute(
            "SELECT DISTINCT fixture_id FROM live_analysis_snapshots "
            "WHERE league=? ORDER BY fixture_id LIMIT ?",
            (code, MAX_HISTORY_FIXTURES + 1)).fetchall()]
        if len(fixture_ids) > MAX_HISTORY_FIXTURES:
            raise ValueError("REPORT_SCAN_LIMIT")

        unconfirmed = db.execute(
            "SELECT COUNT(DISTINCT s.fixture_id), COUNT(*) "
            "FROM live_analysis_snapshots s "
            "LEFT JOIN live_analysis_commit_receipts r "
            "USING(league,fixture_id,model_digest) "
            "WHERE s.league=? AND r.model_digest IS NULL", (code,)
        ).fetchone()

        candidates = db.execute(
            "SELECT s.fixture_id,s.model_digest "
            "FROM live_analysis_snapshots s "
            "JOIN live_analysis_commit_receipts r "
            "USING(league,fixture_id,model_digest) "
            "WHERE s.league=? ORDER BY s.fixture_id,s.model_digest LIMIT ?",
            (code, MAX_HISTORY_ROWS + 1)).fetchall()
    if len(candidates) > MAX_HISTORY_ROWS:
        raise ValueError("REPORT_SCAN_LIMIT")

    forecasts = []
    rejected_by_fixture = set()
    rejected_errors = {}
    rejected_models = 0
    for fixture_id, model_digest in candidates:
        try:
            report = reader.read(code, fixture_id, fit=model_digest)
            if (not isinstance(report, dict) or
                    report.get("status") != "VERIFIED_LIVE_REPORT" or
                    report.get("query_read_only") is not True):
                raise RuntimeError("HISTORY_VERIFIER_UNAVAILABLE")
            rows = [row for row in report.get("forecasts", [])
                    if row.get("fixture_id") == fixture_id
                    and row.get("league") == code
                    and row.get("model_digest") == model_digest]
            if len(rows) != 1:
                raise ValueError("HISTORY_MODEL_ROW_CARDINALITY")
            if len(forecasts) + 1 > MAX_HISTORY_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            forecasts.extend(rows)
        except (sqlite3.Error, OSError, RuntimeError, TimeoutError):
            # Infrastructure failures are archive-wide; never mislabel them as
            # corrupt individual predictions.
            raise
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            error = _error_code(exc)
            if error in _ARCHIVE_FAILURES:
                raise
            rejected_models += 1
            rejected_by_fixture.add(fixture_id)
            rejected_errors[error] = rejected_errors.get(error, 0) + 1

    forecasts.sort(key=lambda row: (
        row.get("created_utc") or 0, row.get("fixture_id") or "",
        row.get("model_digest") or ""), reverse=True)
    return dict(
        status="VERIFIED_LIVE_REPORT", scope="REGULATION_ONLY", groups=[],
        forecasts=forecasts,
        unique_fixtures=len({row["fixture_id"] for row in forecasts}),
        pending=sum(row.get("actual") is None for row in forecasts),
        rejected_fixture_groups=len(rejected_by_fixture),
        rejected_model_records=rejected_models,
        rejected_error_codes=dict(sorted(rejected_errors.items())),
        unconfirmed_snapshot_groups=unconfirmed[0] or 0,
        unconfirmed_snapshot_records=unconfirmed[1] or 0,
        partial_archive=bool(rejected_models),
        research_backtests_included=False, query_read_only=True)
