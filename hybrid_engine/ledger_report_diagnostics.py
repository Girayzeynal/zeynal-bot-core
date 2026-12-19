"""Read-only diagnostics for production accuracy reports.

This module deliberately lives outside ledger_reports.py: challenger protocol
source pins include that legacy module and must remain byte-for-byte stable.
"""
import asyncio
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing

from core.team_identity import digest
from live_analysis_ledger import LiveAnalysisLedger

LOG = logging.getLogger(__name__)
MAX_ROWS = 1000
MAX_PAYLOAD_BYTES = 512 * 1024
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")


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
    else:
        stage = "request_or_report_validation"
    return code, stage


def _safe_league(value):
    return value if value in LEAGUES else "ALL"


def cohort_inventory(service):
    """Bounded mode=ro LEFT JOIN cohort inventory; never writes or repairs."""
    from pathlib import Path

    raw_path = getattr(service, "path", None)
    empty = {name: dict(total_forecasts=0, matching_receipts=0,
                        missing_receipts=0, receipt_conflicts=0,
                        verified_finals=0, invalid_snapshot_records=0,
                        invalid_final_records=0) for name in LEAGUES}
    if raw_path is None:
        return dict(status="ARCHIVE_UNAVAILABLE", leagues=empty, query_read_only=True)
    path = Path(raw_path).absolute()
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", leagues=empty, query_read_only=True)
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")
    scanned = 0
    verified = {name: set() for name in LEAGUES}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"live_analysis_snapshots", "live_analysis_commit_receipts",
                "verified_analysis_results"} <= tables:
            return dict(status="NO_VERIFIED_LIVE_SCHEMA", leagues=empty, query_read_only=True)
        sql = """
            SELECT s.league,s.fixture_id,s.model_digest,s.payload,s.sha256,
                   r.snapshot_sha256,r.completed_utc,o.payload,o.sha256,
                   length(CAST(s.payload AS BLOB)),length(CAST(o.payload AS BLOB))
            FROM live_analysis_snapshots s
            LEFT JOIN live_analysis_commit_receipts r
              USING(league,fixture_id,model_digest)
            LEFT JOIN verified_analysis_results o
              ON o.league=s.league AND o.fixture_id=s.fixture_id
             AND o.scope='REGULATION_ONLY'
            ORDER BY s.league,s.fixture_id,s.model_digest LIMIT ?
        """
        for row in db.execute(sql, (MAX_ROWS + 1,)):
            scanned += 1
            if scanned > MAX_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            (league, fixture, model, raw, pin, receipt_pin, completed,
             outcome, outcome_pin, size, outcome_size) = row
            if league not in empty:
                continue
            item = empty[league]
            item["total_forecasts"] += 1
            if size is None or size > MAX_PAYLOAD_BYTES or (outcome_size or 0) > MAX_PAYLOAD_BYTES:
                item["invalid_snapshot_records"] += 1
                continue
            if receipt_pin is None:
                item["missing_receipts"] += 1
                continue
            try:
                if receipt_pin != pin or completed is None:
                    item["receipt_conflicts"] += 1
                    continue
                forecast = LiveAnalysisLedger._decode(raw, pin, expected=(league, fixture, model))
                deadline_utc = forecast.get("record_deadline_utc", forecast["fixture_start_utc"])
                if not forecast["created_at_utc"] <= completed < deadline_utc:
                    item["receipt_conflicts"] += 1
                    continue
                item["matching_receipts"] += 1
                if forecast.get("scope") != "REGULATION_ONLY":
                    raise ValueError("REPORT_FORECAST_SCOPE")
                if league == "NBA":
                    ids = forecast["provider_fixture_ids"]
                    identity = dict(provider="ESPN", league="NBA",
                        season_start_year=int(forecast["season"].split("/")[0]),
                        start_ts_utc=forecast["fixture_start_utc"],
                        home_team_id=forecast["home"]["provider_id"],
                        away_team_id=forecast["away"]["provider_id"])
                    if digest(identity) != fixture or not ids or any(
                        not isinstance(v, str) or not v.isascii() or not v.isdigit() for v in ids):
                        raise ValueError("REPORT_NATIVE_FIXTURE_IDENTITY")
                generated = forecast.get("prediction_generated_at_utc")
                if generated is not None and (type(generated) is not int or
                    not 0 < generated <= forecast["created_at_utc"]):
                    raise ValueError("REPORT_GENERATION_AFTER_SNAPSHOT")
                scores = [forecast["prediction"][side] for side in ("home", "away")]
                if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in scores):
                    raise ValueError("REPORT_SCORE_REQUIRED")
            except (ValueError, KeyError, TypeError, sqlite3.Error):
                item["invalid_snapshot_records"] += 1
                continue
            if outcome is None:
                continue
            try:
                result = service._result(outcome, outcome_pin, forecast)
                if result["observed_at_utc"] <= forecast["fixture_start_utc"]:
                    raise ValueError("REPORT_FINAL_BEFORE_TIPOFF")
                if fixture not in verified[league]:
                    verified[league].add(fixture)
                    item["verified_finals"] += 1
            except (ValueError, KeyError, TypeError, sqlite3.Error, OSError, RuntimeError):
                item["invalid_final_records"] += 1
    return dict(status="READ_ONLY_COHORT_INVENTORY", leagues=empty,
                scanned_forecasts=scanned, query_read_only=True)


async def accuracy_command(update, context, league=None):
    """Accuracy reply wrapper with safe failure telemetry and separate inventory."""
    reader = context.application.bot_data.get("ledger_reports")
    if reader is None:
        exc = ValueError("PRODUCTION_LEDGER_NOT_CONFIGURED")
        code, stage = report_failure(exc)
        await update.effective_message.reply_text(
            f"Arşiv doğrulanamadı; performans sonucu üretilmedi. Hata: {code} | Aşama: {stage}")
        return
    try:
        from ledger_reports import render_accuracy
        report = await asyncio.wait_for(asyncio.to_thread(reader.read, league, None), timeout=12)
        while isinstance(report, dict) and isinstance(report.get("report"), dict):
            report = report["report"]
        status = report.get("status") if isinstance(report, dict) else None
        if status == "ARCHIVE_UNAVAILABLE":
            raise ValueError("REPORT_ARCHIVE_UNAVAILABLE")
        if status == "NO_VERIFIED_LIVE_SCHEMA":
            raise ValueError("REPORT_SCHEMA_UNAVAILABLE")
        value = render_accuracy(report)
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError, asyncio.TimeoutError, RuntimeError) as exc:
        code, stage = report_failure(exc)
        LOG.warning("ledger_report_reply_failed", extra={
            "report_stage": stage, "error_class": type(exc).__name__,
            "error_code": code, "league": _safe_league(league),
        })
        value = ("Arşiv doğrulanamadı; performans sonucu üretilmedi. "
                 f"Hata: {code} | Aşama: {stage} | Tür: {type(exc).__name__}")
        try:
            inventory = await asyncio.wait_for(asyncio.to_thread(cohort_inventory, reader), timeout=4)
            if inventory.get("status") == "READ_ONLY_COHORT_INVENTORY":
                parts = []
                for name in LEAGUES:
                    row = inventory["leagues"][name]
                    parts.append(f"{name}: tahmin {row['total_forecasts']}, "
                        f"eşleşen makbuz {row['matching_receipts']}, "
                        f"eksik makbuz {row['missing_receipts']}, "
                        f"doğrulanmış final {row['verified_finals']}")
                value += "\nSalt-okunur kohort: " + " | ".join(parts)
            else:
                value += "\nSalt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
        except (ValueError, KeyError, TypeError, sqlite3.Error, OSError, RuntimeError, asyncio.TimeoutError):
            value += "\nSalt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE"
    from hybrid_engine.predictions_command import split_plain
    for chunk in split_plain(value):
        await update.effective_message.reply_text(chunk, disable_web_page_preview=True)
