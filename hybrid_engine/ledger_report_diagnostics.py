"""Read-only diagnostics for production accuracy reports.

This module deliberately lives outside ledger_reports.py: challenger protocol
source pins include that legacy module and must remain byte-for-byte stable.
"""
import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing

from core.team_identity import digest
from hybrid_engine.ledger_result_probe import (
    classify_result, tally, verdict_row,
)
from hybrid_engine.ledger_shape_diag import shape_key
from hybrid_engine.runtime_reports import _finite_non_negative
from live_analysis_ledger import LiveAnalysisLedger

LOG = logging.getLogger(__name__)
MAX_ROWS = 1000
MAX_PAYLOAD_BYTES = 512 * 1024
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")

# Failure-path read window. These diagnostics run only when /accuracy fails. They lock
# the archive only while raw rows are fetched; decoding, hashing, classification and
# section parsing happen after the connection is closed, so a live seal (which waits
# at most 1 s for the lock) is never kept waiting by them.
LOCK_HOLD_SECONDS = 0.75          # per short read transaction
LOCK_BUSY_SECONDS = .2            # unchanged busy wait of these diagnostics
LOCK_PROGRESS_OPS = 100
LOCK_READ_BYTES = 48 * 1024 * 1024  # 50,331,648 UTF-8 bytes of fetched text per short read
OVERSIZED_TOTAL_SECONDS = 3.0     # every read of one oversized diagnostic, retry included (the command waits 4 s)
# Worst-case time of one short read: busy wait plus lock hold. A read starts only when the
# budget still holds it and the closing recount (always reserved), so the worker ends by itself.
READ_SLOT_SECONDS = LOCK_BUSY_SECONDS + LOCK_HOLD_SECONDS
OVERSIZED_TIMEOUT_NOTE = "bölüm incelemesi süre sınırını aştı; bölümleri doğrulanmadı"
_lock_clock = time.monotonic


def _utf8_len(value):
    """UTF-8 byte length of one fetched value (bytes as stored); 0 for non-text values.

    ASCII text (every JSON payload the ledger writes today) is measured without copying.
    """
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value) if value.isascii() else len(value.encode("utf-8", "surrogatepass"))
    return 0


def _lock_row_seen():
    """Test seam: called once per fetched row while a read transaction is open."""


def _short_read(path, body, *, purpose="read"):
    """Run ``body(fetch)`` inside one short ``mode=ro`` transaction and return its value.

    ``body`` may only fetch raw rows. The lock is held at most LOCK_HOLD_SECONDS
    (progress handler inside SQLite plus a check after every row); exceeding it, or the
    LOCK_READ_BYTES budget (UTF-8 bytes of all fetched text), raises a REPORT_* code and
    returns nothing partial. The
    transaction is rolled back and the connection closed before anything is decoded.
    ``purpose`` names the read for diagnostics and tests only.
    """
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=LOCK_BUSY_SECONDS)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        limit = _lock_clock() + LOCK_HOLD_SECONDS
        size = [0]

        def past():
            return _lock_clock() > limit

        def check():
            if past():
                raise ValueError("REPORT_READ_DEADLINE")

        def fetch(sql, params=()):
            rows = []
            cursor = db.execute(sql, params)
            try:
                while True:
                    row = cursor.fetchone()
                    if row is None:
                        break
                    _lock_row_seen()
                    check()
                    size[0] += sum(_utf8_len(v) for v in row)
                    if size[0] > LOCK_READ_BYTES:
                        raise ValueError("REPORT_READ_BYTES_LIMIT")
                    rows.append(row)
            finally:
                cursor.close()
            check()
            return rows

        db.set_progress_handler(lambda: int(past()), LOCK_PROGRESS_OPS)
        try:
            try:
                return body(fetch)
            except sqlite3.OperationalError as exc:
                if str(exc).lower() == "interrupted" and past():
                    raise ValueError("REPORT_READ_DEADLINE") from None
                raise
        finally:
            db.set_progress_handler(None, 0)
            db.rollback()


def _last_frame(exc):
    tb, last = exc.__traceback__, None
    while tb is not None:
        last, tb = tb, tb.tb_next
    if last is None:
        return None
    code = last.tb_frame.f_code
    return f"{os.path.basename(code.co_filename)}:{code.co_name}:{last.tb_lineno}"


def report_failure(exc):
    """Map an exception to bounded public-safe code and validation stage."""
    raw = str(exc).split(":", 1)[0].strip()
    aliases = {
        "COMMIT_PROOF_CONFLICT": "REPORT_COMMIT_PROOF_CONFLICT",
        "NATIVE_FIXTURE_IDENTITY": "REPORT_NATIVE_FIXTURE_IDENTITY",
        "NATIVE_SCORE_CONFLICT": "REPORT_NATIVE_SCORE_CONFLICT",
        "NATIVE_FINAL_REQUIRED": "REPORT_NATIVE_FINAL_REQUIRED",
        "LIVE_SNAPSHOT_HASH_MISMATCH": "REPORT_SNAPSHOT_HASH_MISMATCH",
        "SNAPSHOT_INDEX_PAYLOAD_CONFLICT": "REPORT_SNAPSHOT_IDENTITY_CONFLICT",
        "RESULT_HASH_MISMATCH": "REPORT_RESULT_HASH_MISMATCH",
    }
    if raw in aliases:
        code = aliases[raw]
    elif re.fullmatch(r"REPORT_[A-Z0-9_]{1,80}", raw):
        code = raw
    elif isinstance(exc, sqlite3.Error):
        code = "REPORT_SQLITE_READ_FAILED"
    elif isinstance(exc, OSError):
        code = "REPORT_ARCHIVE_IO_FAILED"
    elif isinstance(exc, (ValueError, KeyError, TypeError)):
        code = "REPORT_VALIDATION_FAILED"
    else:
        code = "REPORT_INTERNAL_READ_FAILED"

    location = _last_frame(exc) or ""
    if "COMMIT" in code:
        stage = "commit_receipt_validation"
    elif "FIXTURE" in code or "IDENTITY" in code:
        stage = "fixture_identity_validation"
    elif "NATIVE" in code or "RESULT" in code or "FINAL" in code:
        stage = "native_final_validation"
    elif "PAYLOAD" in code or "SCAN_LIMIT" in code:
        stage = "bounded_payload_scan"
    elif "SQLITE" in code or "ARCHIVE" in code:
        stage = "archive_read"
    elif "SNAPSHOT" in code or "SCOPE" in code or "SCORE" in code:
        stage = "snapshot_validation"
    elif location.startswith("live_metrics.py:"):
        stage = "metrics_calculation"
    elif location.startswith("ledger_reports.py:render_accuracy:"):
        stage = "report_render"
    else:
        stage = "request_or_report_validation"
    return code, stage


def _empty_league():
    return {
        "total_forecasts": 0,
        "matching_receipts": 0,
        "missing_receipts": 0,
        "receipt_conflicts": 0,
        "verified_finals": 0,
        "invalid_snapshot_records": 0,
        "invalid_final_records": 0,
        "missing_final_records": 0,
        "result_predictions": {
            "verified": 0, "missing": 0, "invalid": 0,
        },
        "result_fixtures": {
            "total": 0, "verified_only": 0, "invalid_only": 0,
            "missing_only": 0, "mixed": 0,
        },
        "result_invalid_reasons": {},
        "result_failure_locations": {},
        "result_mismatch_fields": {},
        "result_probe_failures": {},
        "result_identity_reasons": {},
        "quarter_shapes": {},
    }


def _safe_league(value):
    return value if value in LEAGUES else "ALL"


OVERSIZED_LIST_LIMIT = 5
OVERSIZED_LOAD_LIMIT = 32 * 1024 * 1024


def _json_bytes(value):
    return len(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _largest_sections(payload, count=3):
    """Top-level sections of a stored payload by their serialized size (diagnostic only)."""
    if not isinstance(payload, dict):
        return []
    sizes = sorted(((key, _json_bytes(value)) for key, value in payload.items()), key=lambda kv: (-kv[1], kv[0]))
    out = []
    for key, size in sizes[:count]:
        children = []
        if isinstance(payload[key], dict):
            children = sorted(((k, _json_bytes(v)) for k, v in payload[key].items()), key=lambda kv: (-kv[1], kv[0]))[:3]
        out.append(dict(name=str(key), bytes=size, children=[dict(name=str(k), bytes=v) for k, v in children]))
    return out


def _official_name(payload, side):
    team = payload.get(side) if isinstance(payload, dict) else None
    name = team.get("official_name") if isinstance(team, dict) else None
    return name if isinstance(name, str) and name else None


def _sections_or_reason(raw):
    """Largest sections of one stored JSON text; malformed JSON is reported, never raised."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None, [], "JSON çözülemedi"
    return payload, _largest_sections(payload), None


def _record_limit(service):
    """Per-record limit of the reader that produced the report (pinned: 512 KB)."""
    value = getattr(service, "max_record_bytes", MAX_PAYLOAD_BYTES)
    return value if type(value) is int and value > 0 else MAX_PAYLOAD_BYTES


class _RecountChanged(Exception):
    """The closing recount differs from the listing: a record was added in between."""


def oversized_records(service, limit=OVERSIZED_LIST_LIMIT):
    """Read-only list of stored snapshots and results above the report payload limit.

    Snapshots and results are counted separately on their own primary keys, so a
    result shared by several model versions is counted once. Only ``limit`` rows of
    each kind are fetched. Nothing is skipped, repaired or written.
    """
    from pathlib import Path
    record_limit = _record_limit(service)
    empty = dict(status="ARCHIVE_UNAVAILABLE", snapshot_count=0, result_count=0, snapshots=[], results=[],
                 limit_bytes=record_limit, load_limit_bytes=OVERSIZED_LOAD_LIMIT)
    raw_path = getattr(service, "path", None)
    if raw_path is None:
        return empty
    path = Path(raw_path).absolute()
    if not path.is_file():
        return empty
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")
    size = "length(CAST(payload AS BLOB))"
    count_snapshots = f"SELECT COUNT(*) FROM live_analysis_snapshots WHERE {size}>?"
    count_results = f"SELECT COUNT(*) FROM verified_analysis_results WHERE scope='REGULATION_ONLY' AND {size}>?"

    def _fetch_listing(fetch):
        return (fetch(count_snapshots, (record_limit,)), fetch(count_results, (record_limit,)),
                fetch(f"SELECT league,fixture_id,model_digest,{size} FROM live_analysis_snapshots WHERE {size}>? "
                      "ORDER BY league,fixture_id,model_digest LIMIT ?", (record_limit, limit)),
                fetch(f"SELECT league,fixture_id,{size} FROM verified_analysis_results WHERE scope='REGULATION_ONLY' "
                      f"AND {size}>? ORDER BY league,fixture_id LIMIT ?", (record_limit, limit)))

    def _fetch_counts(fetch):
        return (fetch(count_snapshots, (record_limit,)), fetch(count_results, (record_limit,)))

    deadline = _lock_clock() + OVERSIZED_TOTAL_SECONDS

    def room(reads):
        return deadline - _lock_clock() >= reads * READ_SLOT_SECONDS

    def attempt():
        snapshot_rows, result_rows, snapshot_keys, result_keys = _short_read(path, _fetch_listing, purpose="listing")
        snapshot_count, result_count = snapshot_rows[0][0], result_rows[0][0]
        if len(snapshot_keys) != min(snapshot_count, limit) or len(result_keys) != min(result_count, limit):
            raise ValueError("REPORT_OVERSIZE_INCONSISTENT")
        uninspected = 0

        def load(sql, params, nbytes):
            """One record in its own short read; None when the time limit kept it from being read."""
            nonlocal uninspected
            if not room(2):                                    # this read plus the reserved recount
                uninspected += 1
                return None

            def _fetch_record(fetch):
                return fetch(sql, params)
            try:
                rows = _short_read(path, _fetch_record, purpose="record")
            except ValueError as exc:
                if str(exc) != "REPORT_READ_DEADLINE":
                    raise
                uninspected += 1
                return None
            if len(rows) != 1 or rows[0][1] != nbytes:
                raise ValueError("REPORT_OVERSIZE_INCONSISTENT")
            return rows[0][0]

        snapshots = []
        for league, fixture, model, nbytes in snapshot_keys:
            item = dict(league=league, fixture_id=fixture, model_digest=model, bytes=nbytes,
                        home=None, away=None, sections=[], sections_note=None)
            if nbytes > OVERSIZED_LOAD_LIMIT:
                item["sections_note"] = "bölüm incelemesi güvenlik sınırını aştı"
            else:
                raw = load(f"SELECT payload,{size} FROM live_analysis_snapshots WHERE league=? AND fixture_id=? "
                           "AND model_digest=?", (league, fixture, model), nbytes)
                if raw is None:
                    item["sections_note"] = OVERSIZED_TIMEOUT_NOTE
                else:
                    payload, item["sections"], item["sections_note"] = _sections_or_reason(raw)
                    item["home"], item["away"] = _official_name(payload, "home"), _official_name(payload, "away")
            snapshots.append(item)
        results = []
        for league, fixture, nbytes in result_keys:
            item = dict(league=league, fixture_id=fixture, bytes=nbytes, sections=[], sections_note=None)
            if nbytes > OVERSIZED_LOAD_LIMIT:
                item["sections_note"] = "bölüm incelemesi güvenlik sınırını aştı"
            else:
                raw = load(f"SELECT payload,{size} FROM verified_analysis_results WHERE league=? AND fixture_id=? "
                           "AND scope='REGULATION_ONLY'", (league, fixture), nbytes)
                if raw is None:
                    item["sections_note"] = OVERSIZED_TIMEOUT_NOTE
                else:
                    _, item["sections"], item["sections_note"] = _sections_or_reason(raw)
            results.append(item)
        # The listing and the per-record reads are separate transactions: a record added in
        # between makes the counts disagree with the listing; the caller repeats once.
        recount = _short_read(path, _fetch_counts, purpose="recount")
        if (recount[0][0][0], recount[1][0][0]) != (snapshot_count, result_count):
            raise _RecountChanged()
        return snapshot_count, result_count, snapshots, results, uninspected

    # A record sealed between the listing and the recount changes the counts. That is
    # legitimate growth, so the whole read is repeated once, inside the same budget;
    # a second change, or no budget left for a full repeat, is a coded error.
    try:
        snapshot_count, result_count, snapshots, results, uninspected = attempt()
    except _RecountChanged:
        if not room(2):
            raise ValueError("REPORT_OVERSIZE_INCONSISTENT") from None
        try:
            snapshot_count, result_count, snapshots, results, uninspected = attempt()
        except _RecountChanged:
            raise ValueError("REPORT_OVERSIZE_INCONSISTENT") from None
    return dict(status="READ_ONLY_OVERSIZED_RECORDS", snapshot_count=snapshot_count, result_count=result_count,
                snapshots=snapshots, results=results, limit_bytes=record_limit,
                load_limit_bytes=OVERSIZED_LOAD_LIMIT, query_read_only=True, uninspected_count=uninspected)


def _kb(n):
    return "yok" if n is None else f"{n / 1024:.0f} KB"


def _section_text(item):
    if item.get("sections_note"):
        return " | " + item["sections_note"]
    parts = []
    for sec in item["sections"]:
        child = ", ".join(f"{c['name']} {_kb(c['bytes'])}" for c in sec["children"])
        parts.append(f"{sec['name']} {_kb(sec['bytes'])}" + (f" ({child})" if child else ""))
    return (" | en büyük bölümler: " + "; ".join(parts)) if parts else ""


def render_oversized(report):
    if report.get("status") != "READ_ONLY_OVERSIZED_RECORDS" or not (report.get("snapshot_count") or report.get("result_count")):
        return ""
    lines = [f"Boyut sınırını aşan kayıt (sınır {_kb(report['limit_bytes'])}; salt okunur tanı, kayıtlar değiştirilmedi "
             f"veya atlanmadı): tahmin kaydı {report['snapshot_count']} · sonuç kaydı {report['result_count']}"]
    for r in report["snapshots"]:
        teams = f"{r['home']} – {r['away']} · " if r.get("home") and r.get("away") else ""
        lines.append(f"Tahmin · {r['league']} · {teams}fixture {str(r['fixture_id'])[:12]} · sürüm "
                     f"{str(r['model_digest'])[:8]} · {_kb(r['bytes'])}" + _section_text(r))
    if report["snapshot_count"] > len(report["snapshots"]):
        lines.append(f"… gösterilmeyen {report['snapshot_count'] - len(report['snapshots'])} tahmin kaydı")
    for r in report["results"]:
        lines.append(f"Sonuç · {r['league']} · fixture {str(r['fixture_id'])[:12]} · {_kb(r['bytes'])}" + _section_text(r))
    if report["result_count"] > len(report["results"]):
        lines.append(f"… gösterilmeyen {report['result_count'] - len(report['results'])} sonuç kaydı")
    if report.get("uninspected_count"):
        lines.append(f"incelenemeyen kayıt: {report['uninspected_count']} (süre sınırı; bölümleri doğrulanmadı)")
    return "\n".join(lines)


def cohort_inventory(service):
    """Bounded mode=ro LEFT JOIN inventory; no writes, repair, or network calls."""
    record_limit = _record_limit(service)
    from pathlib import Path

    raw_path = getattr(service, "path", None)
    empty = {name: _empty_league() for name in LEAGUES}
    if raw_path is None:
        return dict(status="ARCHIVE_UNAVAILABLE", leagues=empty, query_read_only=True)
    path = Path(raw_path).absolute()
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", leagues=empty, query_read_only=True)
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")

    scanned = 0
    result_rows = {name: [] for name in LEAGUES}
    required = {
        "live_analysis_snapshots", "live_analysis_commit_receipts",
        "verified_analysis_results",
    }
    sql = f"""
        SELECT s.league,s.fixture_id,s.model_digest,
               CASE WHEN length(CAST(s.payload AS BLOB)) <= {record_limit}
                    THEN s.payload END,
               s.sha256,r.snapshot_sha256,r.completed_utc,
               CASE WHEN length(CAST(o.payload AS BLOB)) <= {record_limit}
                    THEN o.payload END,
               o.sha256,length(CAST(s.payload AS BLOB)),
               length(CAST(o.payload AS BLOB))
        FROM live_analysis_snapshots s
        LEFT JOIN live_analysis_commit_receipts r
          USING(league,fixture_id,model_digest)
        LEFT JOIN verified_analysis_results o
          ON o.league=s.league AND o.fixture_id=s.fixture_id
         AND o.scope='REGULATION_ONLY'
        ORDER BY s.league,s.fixture_id,s.model_digest LIMIT ?
    """

    def _fetch_inventory(fetch):
        tables = {row[0] for row in fetch("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= tables:
            return None
        return fetch(sql, (MAX_ROWS + 1,))

    # Raw rows only inside the short transaction; every check below runs unlocked.
    fetched = _short_read(path, _fetch_inventory, purpose="cohort")
    if fetched is None:
        return dict(
            status="NO_VERIFIED_LIVE_SCHEMA",
            leagues=empty,
            query_read_only=True,
        )
    for row in fetched:
        scanned += 1
        if scanned > MAX_ROWS:
            raise ValueError("REPORT_SCAN_LIMIT")
        (
            league, fixture, model, raw, pin, receipt_pin, completed,
            outcome, outcome_pin, size, outcome_size,
        ) = row
        if league not in empty:
            continue
        item = empty[league]
        item["total_forecasts"] += 1
        if size is None or size > record_limit:
            item["invalid_snapshot_records"] += 1
            continue
        if receipt_pin is None:
            item["missing_receipts"] += 1
            continue

        try:
            if receipt_pin != pin or completed is None:
                item["receipt_conflicts"] += 1
                continue
            forecast = LiveAnalysisLedger._decode(
                raw, pin, expected=(league, fixture, model))
            deadline_utc = forecast.get(
                "record_deadline_utc", forecast["fixture_start_utc"])
            if not forecast["created_at_utc"] <= completed < deadline_utc:
                item["receipt_conflicts"] += 1
                continue
            item["matching_receipts"] += 1
            if forecast.get("scope") != "REGULATION_ONLY":
                raise ValueError("REPORT_FORECAST_SCOPE")
            if league == "NBA":
                ids = forecast["provider_fixture_ids"]
                identity = dict(
                    provider="ESPN",
                    league="NBA",
                    season_start_year=int(forecast["season"].split("/")[0]),
                    start_ts_utc=forecast["fixture_start_utc"],
                    home_team_id=forecast["home"]["provider_id"],
                    away_team_id=forecast["away"]["provider_id"],
                )
                if digest(identity) != fixture or not ids or any(
                    not isinstance(value, str)
                    or not value.isascii() or not value.isdigit()
                    for value in ids
                ):
                    raise ValueError("REPORT_NATIVE_FIXTURE_IDENTITY")
            generated = forecast.get("prediction_generated_at_utc")
            if generated is not None and (
                type(generated) is not int
                or not 0 < generated <= forecast["created_at_utc"]
            ):
                raise ValueError("REPORT_GENERATION_AFTER_SNAPSHOT")
            scores = [
                forecast["prediction"][side] for side in ("home", "away")
            ]
            if not all(_finite_non_negative(value) for value in scores):
                raise ValueError("REPORT_SCORE_REQUIRED")
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            item["invalid_snapshot_records"] += 1
            continue

        # Diagnostic-only count after snapshot validation; never changes verdict.
        shape = shape_key(
            forecast.get("model_version"),
            forecast.get("prediction", {}).get("quarters")
            if isinstance(forecast.get("prediction"), dict) else None,
        )
        item["quarter_shapes"][shape] = (
            item["quarter_shapes"].get(shape, 0) + 1
        )

        if outcome_size is not None and outcome_size > record_limit:
            verdict = (
                "invalid", "REPORT_PAYLOAD_LIMIT",
                {"at": "ledger_report_diagnostics:cohort_inventory"},
            )
        else:
            verdict = classify_result(
                service, outcome, outcome_pin, forecast)
        result_rows[league].append(
            verdict_row(league, fixture, verdict))

    summary = tally(
        row for league_rows in result_rows.values() for row in league_rows
    )
    for league in LEAGUES:
        item = empty[league]
        aggregate = summary.get(league)
        if aggregate is None:
            continue
        predictions = aggregate["predictions"]
        fixtures = aggregate["fixtures"]
        item["result_predictions"] = {
            "verified": predictions["verified"],
            "missing": predictions["missing"],
            "invalid": sum(predictions["invalid"].values()),
        }
        item["result_fixtures"] = dict(fixtures)
        # Compatibility field: count only fixtures containing a verified record.
        item["verified_finals"] = fixtures["with_verified"]
        item["invalid_final_records"] = sum(predictions["invalid"].values())
        item["missing_final_records"] = predictions["missing"]
        item["result_invalid_reasons"] = dict(predictions["invalid"])
        item["result_failure_locations"] = {
            reason: dict(locations)
            for reason, locations in aggregate["where"].items()
        }
        item["result_mismatch_fields"] = dict(aggregate["fields"])
        item["result_probe_failures"] = dict(aggregate["probe_failures"])
        item["result_identity_reasons"] = dict(aggregate["identity"])

    return dict(
        status="READ_ONLY_COHORT_INVENTORY",
        leagues=empty,
        scanned_forecasts=scanned,
        query_read_only=True,
    )


def _running_model_digest():
    """MODEL_DIGEST of the code serving /analyze; read only, never recomputed here."""
    try:
        from verified_analysis import MODEL_DIGEST
    except ImportError:
        return None
    return MODEL_DIGEST if isinstance(MODEL_DIGEST, str) and MODEL_DIGEST else None


async def accuracy_command(update, context, league=None):
    """Accuracy reply wrapper with safe failure telemetry and separate inventory."""
    state = context.application.bot_data
    # Fallback only when no accuracy reader was installed at all (isolated or
    # legacy wiring); production main() always installs one. Never by truthiness.
    reader = state.get("accuracy_reports")
    # The version-separated view is only for the production runtime reader;
    # isolated/Europe/decision readers keep the pinned render_accuracy text.
    versioned_view = reader is not None
    if reader is None:
        reader = state.get("ledger_reports")
    if reader is None:
        exc = ValueError("PRODUCTION_LEDGER_NOT_CONFIGURED")
        code, stage = report_failure(exc)
        await update.effective_message.reply_text(
            f"Arşiv doğrulanamadı; performans sonucu üretilmedi. "
            f"Hata: {code} | Aşama: {stage}")
        return

    # PR-6a: the production runtime reader (exact type only) is read through
    # EvaluationReader, which adds a bounded read and the count table from the
    # same rows; validation, exclusions and metrics stay the inherited code.
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    source = reader
    if versioned_view and type(reader) is RuntimeLedgerReports:
        from hybrid_engine.live_evaluation import EvaluationReader
        source = EvaluationReader(reader.path)
    try:
        from ledger_reports import render_accuracy
        report = await asyncio.wait_for(
            asyncio.to_thread(source.read, league, None), timeout=12)
        while isinstance(report, dict) and isinstance(report.get("report"), dict):
            report = report["report"]
        status = report.get("status") if isinstance(report, dict) else None
        if status == "ARCHIVE_UNAVAILABLE":
            raise ValueError("REPORT_ARCHIVE_UNAVAILABLE")
        if status == "NO_VERIFIED_LIVE_SCHEMA":
            raise ValueError("REPORT_SCHEMA_UNAVAILABLE")
        counts = report.pop("evaluation_counts", None) if isinstance(report, dict) else None
        metrics = report.pop("evaluation_metrics", None) if isinstance(report, dict) else None
        baselines = report.pop("evaluation_baselines", None) if isinstance(report, dict) else None
        if source is not reader and status == "VERIFIED_LIVE_REPORT" and (
                counts is None or metrics is None or baselines is None):
            raise ValueError("REPORT_EVALUATION_COUNTS_MISSING")
        if versioned_view:
            from hybrid_engine.accuracy_view import LIVE_INTERVAL_NOTE, render_versioned_accuracy
            running = _running_model_digest()
            value = render_versioned_accuracy(report, running,
                                              interval_note=LIVE_INTERVAL_NOTE if metrics is not None else None)
            if counts is not None:
                # Count table first (PR-6a), then the descriptive metrics (PR-6b), the simple
                # baselines (PR-6c), then the existing text, unchanged apart from the interval note.
                from hybrid_engine.live_evaluation import render_baselines, render_counts, render_metrics
                value = (render_counts(counts) + "\n\n" + render_metrics(metrics, running) + "\n\n"
                         + render_baselines(baselines, counts, running) + "\n\n" + value)
        else:
            value = render_accuracy(report)
    except (
        ValueError, KeyError, TypeError, sqlite3.Error, OSError,
        asyncio.TimeoutError, RuntimeError,
    ) as exc:
        code, stage = report_failure(exc)
        location = _last_frame(exc)
        LOG.warning("ledger_report_reply_failed", extra={
            "report_stage": stage,
            "error_class": type(exc).__name__,
            "error_code": code,
            "error_location": location,
            "league": _safe_league(league),
        })
        value = (
            "Arşiv doğrulanamadı; performans sonucu üretilmedi. "
            f"Hata: {code} | Aşama: {stage} | Tür: {type(exc).__name__}"
        )
        if location:
            value += f" | Konum: {location}"
        try:
            inventory = await asyncio.wait_for(
                asyncio.to_thread(cohort_inventory, reader), timeout=4)
            if inventory.get("status") == "READ_ONLY_COHORT_INVENTORY":
                parts = []
                for name in LEAGUES:
                    row = inventory["leagues"][name]
                    result = row["result_predictions"]
                    fixtures = row["result_fixtures"]
                    parts.append(
                        f"{name}: tahmin {row['total_forecasts']}, "
                        f"makbuz {row['matching_receipts']}/"
                        f"{row['missing_receipts']} eksik, "
                        f"final tahmini doğrulanmış {result['verified']}, "
                        f"sonuç satırı yok {result['missing']}, "
                        f"geçersiz {result['invalid']}; "
                        f"fixture doğrulanmış/karışık "
                        f"{fixtures['verified_only']}/"
                        f"{fixtures['mixed']}"
                    )
                    if row["quarter_shapes"]:
                        top_shapes = sorted(
                            row["quarter_shapes"].items(),
                            key=lambda pair: (-pair[1], pair[0]),
                        )[:3]
                        parts.append(
                            name + " çeyrek şekilleri: " + ", ".join(
                                f"{label}={count}" for label, count in top_shapes)
                        )
                    if row["result_identity_reasons"]:
                        top_identity = sorted(
                            row["result_identity_reasons"].items(),
                            key=lambda pair: (-pair[1], pair[0]),
                        )[:3]
                        parts.append(
                            name + " kimlik teşhisi: " + ", ".join(
                                f"{label}={count}"
                                for label, count in top_identity)
                        )
                    if row["result_invalid_reasons"]:
                        top = sorted(
                            row["result_invalid_reasons"].items(),
                            key=lambda pair: (-pair[1], pair[0]),
                        )[:3]
                        parts.append(
                            name + " nedenler: " + ", ".join(
                                f"{reason}={count}" for reason, count in top)
                        )
                value += "\nSalt-okunur kohort: " + " | ".join(parts)
            else:
                value += "\nSalt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
        except (
            ValueError, KeyError, TypeError, sqlite3.Error, OSError,
            RuntimeError, asyncio.TimeoutError,
        ):
            value += "\nSalt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
        try:
            oversized = await asyncio.wait_for(
                asyncio.to_thread(oversized_records, reader), timeout=4)
            text = render_oversized(oversized)
            if text:
                value += "\n" + text
        except (
            ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, OSError,
            RuntimeError, asyncio.TimeoutError,
        ):
            value += "\nBoyut tanısı: REPORT_OVERSIZE_DIAGNOSTIC_UNAVAILABLE"

    from hybrid_engine.predictions_command import split_plain
    for chunk in split_plain(value):
        await update.effective_message.reply_text(
            chunk, disable_web_page_preview=True)
