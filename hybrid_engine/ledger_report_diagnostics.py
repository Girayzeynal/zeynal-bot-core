"""Read-only diagnostics for production accuracy reports.

This module deliberately lives outside ledger_reports.py: challenger protocol
source pins include that legacy module and must remain byte-for-byte stable.
"""
import asyncio
import inspect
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
from live_analysis_ledger import LiveAnalysisLedger

LOG = logging.getLogger(__name__)
MAX_ROWS = 1000
MAX_PAYLOAD_BYTES = 512 * 1024
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")


def coverage_note(report):
    """Disclose opt-in legacy rows without presenting them as verified finals."""
    if not isinstance(report, dict):
        return ""
    counts = report.get("native_final_unverified")
    if not isinstance(counts, dict):
        return ""
    safe = {
        league: count for league, count in counts.items()
        if league in LEAGUES and type(count) is int and count > 0
    }
    if not safe:
        return ""
    total = sum(safe.values())
    detail = ", ".join(f"{league} {count}" for league, count in sorted(safe.items()))
    return (
        f"Kapsam notu: {total} tahmin kaydının yerel kaynak doğrulaması yapılamadı "
        f"(eski boş kaynak kaydı: {detail}). Bu kayıtlar metriklere dahil edilmedi "
        "ve doğrulanmış sayılmadı."
    )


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
        "receipt_rows": 0,
        "orphan_receipt_rows": 0,
        "result_rows": 0,
        "orphan_result_rows": 0,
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


def cohort_inventory(service):
    """Bounded mode=ro LEFT JOIN inventory; no writes, repair, or network calls."""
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
    inventory_rows = 0
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=.2
    )) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        tables = {
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")
        }
        required = {
            "live_analysis_snapshots", "live_analysis_commit_receipts",
            "verified_analysis_results",
        }
        if not required <= tables:
            return dict(
                status="NO_VERIFIED_LIVE_SCHEMA",
                leagues=empty,
                query_read_only=True,
            )

        sql = f"""
            SELECT s.league,s.fixture_id,s.model_digest,
                   CASE WHEN length(CAST(s.payload AS BLOB)) <= {MAX_PAYLOAD_BYTES}
                        THEN s.payload END,
                   s.sha256,r.snapshot_sha256,r.completed_utc,
                   CASE WHEN length(CAST(o.payload AS BLOB)) <= {MAX_PAYLOAD_BYTES}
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
        for row in db.execute(sql, (MAX_ROWS + 1,)):
            if time.monotonic() > deadline:
                raise ValueError("REPORT_INVENTORY_TIMEOUT")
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
            if size is None or size > MAX_PAYLOAD_BYTES:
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
                if not all(
                    type(value) in (int, float)
                    and math.isfinite(value) and value >= 0
                    for value in scores
                ):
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

            if time.monotonic() > deadline:
                raise ValueError("REPORT_INVENTORY_TIMEOUT")
            if outcome_size is not None and outcome_size > MAX_PAYLOAD_BYTES:
                verdict = (
                    "invalid", "REPORT_PAYLOAD_LIMIT",
                    {"at": "ledger_report_diagnostics:cohort_inventory"},
                )
            else:
                verdict = classify_result(
                    service, outcome, outcome_pin, forecast)
            # Classify once per forecast/model, even when several models
            # share the same fixture-level native final. tally() aggregates
            # prediction records and unique fixtures independently.
            result_rows[league].append(
                verdict_row(league, fixture, verdict))
            if time.monotonic() > deadline:
                raise ValueError("REPORT_INVENTORY_TIMEOUT")

        # Count receipts and results independently of snapshots. These bounded
        # scans expose orphan rows and avoid multiplying one final by each model.
        for league, fixture, model in db.execute(
            "SELECT league,fixture_id,model_digest FROM live_analysis_commit_receipts "
            "ORDER BY league,fixture_id,model_digest LIMIT ?", (MAX_ROWS + 1,)
        ):
            if time.monotonic() > deadline:
                raise ValueError("REPORT_INVENTORY_TIMEOUT")
            inventory_rows += 1
            if inventory_rows > MAX_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            if league not in empty:
                continue
            item = empty[league]
            item["receipt_rows"] += 1
            exists = db.execute(
                "SELECT 1 FROM live_analysis_snapshots "
                "WHERE league=? AND fixture_id=? AND model_digest=?",
                (league, fixture, model),
            ).fetchone()
            if exists is None:
                item["orphan_receipt_rows"] += 1

        for league, fixture, payload_size in db.execute(
            "SELECT league,fixture_id,length(CAST(payload AS BLOB)) "
            "FROM verified_analysis_results ORDER BY league,fixture_id,scope "
            "LIMIT ?", (MAX_ROWS + 1,)
        ):
            if time.monotonic() > deadline:
                raise ValueError("REPORT_INVENTORY_TIMEOUT")
            inventory_rows += 1
            if inventory_rows > MAX_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            if league not in empty:
                continue
            item = empty[league]
            item["result_rows"] += 1
            exists = db.execute(
                "SELECT 1 FROM live_analysis_snapshots "
                "WHERE league=? AND fixture_id=? LIMIT 1",
                (league, fixture),
            ).fetchone()
            if exists is None:
                item["orphan_result_rows"] += 1
                result_rows[league].append(verdict_row(
                    league, fixture, ("missing", "ORPHAN_RESULT_WITHOUT_SNAPSHOT", {})
                ))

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


def _success_inventory_note(inventory, league):
    """Render a bounded, non-authoritative inventory beside a successful Europe report."""
    if not isinstance(inventory, dict) or inventory.get("status") != "READ_ONLY_COHORT_INVENTORY":
        return "Salt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
    if league not in ("EUROLEAGUE", "EUROCUP"):
        return ""
    row = inventory.get("leagues", {}).get(league)
    if not isinstance(row, dict):
        return "Salt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
    predictions = row.get("result_predictions", {})
    invalid = row.get("result_invalid_reasons", {})
    top = sorted(
        ((key, count) for key, count in invalid.items()
         if isinstance(key, str) and type(count) is int and count > 0),
        key=lambda pair: (-pair[1], pair[0]),
    )[:3]
    reasons = ", ".join(f"{key}={count}" for key, count in top) or "yok"
    return (
        f"Salt-okunur kohort ({league}; karar/MAE girdisi değildir): "
        f"tahmin={row.get('total_forecasts', 0)}, "
        f"makbuz eksik={row.get('missing_receipts', 0)}, "
        f"sonuç satırı={row.get('result_rows', 0)}, "
        f"final doğrulanmış={predictions.get('verified', 0)}, "
        f"eksik={predictions.get('missing', 0)}, "
        f"geçersiz={predictions.get('invalid', 0)}, "
        f"yetim sonuç={row.get('orphan_result_rows', 0)}; "
        f"geçersiz nedenleri: {reasons}"
    )


def _runtime_accuracy_reader(reader, league):
    """Use the operational reader only for Europe; preserve the pinned NBA reader."""
    if league not in ("EUROLEAGUE", "EUROCUP"):
        return reader
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    if isinstance(reader, RuntimeLedgerReports):
        return reader
    path = getattr(reader, "path", None)
    return RuntimeLedgerReports(path) if path is not None else reader


async def accuracy_command(update, context, league=None):
    """Accuracy reply wrapper with safe failure telemetry and separate inventory."""
    reader = context.application.bot_data.get("ledger_reports")
    if reader is None:
        exc = ValueError("PRODUCTION_LEDGER_NOT_CONFIGURED")
        code, stage = report_failure(exc)
        await update.effective_message.reply_text(
            f"Arşiv doğrulanamadı; performans sonucu üretilmedi. "
            f"Hata: {code} | Aşama: {stage}")
        return

    try:
        from ledger_reports import render_accuracy
        report_reader = _runtime_accuracy_reader(reader, league)
        read_kwargs = {}
        try:
            if "tolerate_legacy_empty_source" in inspect.signature(report_reader.read).parameters:
                read_kwargs["tolerate_legacy_empty_source"] = True
        except (TypeError, ValueError):
            pass
        report = await asyncio.wait_for(
            asyncio.to_thread(report_reader.read, league, None, **read_kwargs), timeout=12)
        while isinstance(report, dict) and isinstance(report.get("report"), dict):
            report = report["report"]
        status = report.get("status") if isinstance(report, dict) else None
        if status == "ARCHIVE_UNAVAILABLE":
            raise ValueError("REPORT_ARCHIVE_UNAVAILABLE")
        if status == "NO_VERIFIED_LIVE_SCHEMA":
            raise ValueError("REPORT_SCHEMA_UNAVAILABLE")
        value = render_accuracy(report)
        note = coverage_note(report)
        if note:
            value += "\n" + note
        if league in ("EUROLEAGUE", "EUROCUP"):
            try:
                inventory = await asyncio.wait_for(
                    asyncio.to_thread(cohort_inventory, report_reader), timeout=4)
                value += "\n" + _success_inventory_note(inventory, league)
            except (
                ValueError, KeyError, TypeError, sqlite3.Error, OSError,
                RuntimeError, asyncio.TimeoutError,
            ):
                value += "\nSalt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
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

    from hybrid_engine.predictions_command import split_plain
    for chunk in split_plain(value):
        await update.effective_message.reply_text(
            chunk, disable_web_page_preview=True)
