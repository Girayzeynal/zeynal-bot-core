"""Transaction rollback contract for missing native result fixtures."""
from datetime import datetime, timezone
from pathlib import Path
import inspect
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from live_analysis_ledger import LiveAnalysisLedger
from season_archive_inventory import archive_catalog
from tests.test_release_integration import live_payload, MODEL_DIGEST
from tests.test_season_archive_audit import euro, NOW, START


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _prepared_ledger(path):
    native_game = euro()
    native_game.update(id=None, utcDate=_utc(START))
    document = {"total": 1, "data": [native_game]}

    with patch("time.time", return_value=NOW):
        catalog = archive_catalog(
            document,
            provider="EUROLEAGUE_LIVE",
            competition_code="E",
            season_start_year=2026,
            observed_at_utc=NOW - 1,
            ingested_at_utc=NOW,
        )

    fixture = catalog["payload"]["fixtures"][0]
    ledger = LiveAnalysisLedger(path)
    payload = live_payload(START)
    payload.update(
        league="EUROLEAGUE",
        season="2026/2027",
        fixture_id=fixture["canonical_id"],
        model_digest=MODEL_DIGEST,
        model_version="SYNTHETIC_ROLLBACK_TEST",
        provider_fixture_ids=list(fixture["provider_fixture_ids"]),
        fixture_start_utc=fixture["start_ts_utc"],
        input_clocks=[
            {
                "observed_at_utc": START - 102,
                "ingested_at_utc": START - 101,
            }
        ],
    )
    payload["home"].update(provider_id=fixture["home_team_id"])
    payload["away"].update(provider_id=fixture["away_team_id"])

    # The forecast and its durable commit receipt are committed before
    # reconciliation. Only the result transaction is under test below.
    with patch("time.time", return_value=START - 100):
        saved, created = ledger.commit(payload)
    if not created:
        raise AssertionError("TEST_FIXTURE_SNAPSHOT_NOT_CREATED")
    return ledger, catalog, saved


class LiveAnalysisReconcileRollbackTests(TestCase):
    def test_missing_source_fixture_aborts_result_reconciliation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reconcile-rollback.sqlite"
            ledger, catalog, _ = _prepared_ledger(path)

            try:
                with patch("time.time", return_value=NOW):
                    inserted = ledger.reconcile(
                        catalog, trusted_sha256=catalog["sha256"]
                    )
            except ValueError as exc:
                self.assertEqual(str(exc), "RESULT_SOURCE_FIXTURE_MISSING")
            else:
                with sqlite3.connect(path) as db:
                    result_count = db.execute(
                        "SELECT COUNT(*) FROM verified_analysis_results"
                    ).fetchone()[0]
                self.fail(
                    "RESULT_SOURCE_FIXTURE_MISSING was not raised; "
                    f"reconcile returned {inserted!r}; "
                    f"verified_analysis_results COUNT(*)={result_count}"
                )

            with sqlite3.connect(path) as db:
                result_count = db.execute(
                    "SELECT COUNT(*) FROM verified_analysis_results"
                ).fetchone()[0]
                snapshot_count = db.execute(
                    "SELECT COUNT(*) FROM live_analysis_snapshots"
                ).fetchone()[0]
                receipt_count = db.execute(
                    "SELECT COUNT(*) FROM live_analysis_commit_receipts"
                ).fetchone()[0]

            self.assertEqual(result_count, 0)
            self.assertEqual(snapshot_count, 1)
            self.assertEqual(receipt_count, 1)
            integrity = ledger.integrity()
            self.assertEqual(integrity["sqlite"], "ok")
            self.assertEqual(integrity["verified_results"], 0)

    def test_snapshot_scan_is_ordered_by_rowid(self):
        source = " ".join(inspect.getsource(LiveAnalysisLedger.reconcile).split())
        self.assertIn("ORDER BY s.rowid", source)
