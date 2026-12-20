"""Transaction rollback contract for missing native result fixtures."""
from copy import deepcopy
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
    first = euro()
    second = deepcopy(first)
    second.update(
        identifier="E2026_2",
        gameCode=2,
        utcDate=_utc(START + 86400),
    )
    first.update(id=None, utcDate=_utc(START))
    second["id"] = None
    document = {"total": 2, "data": [first, second]}

    with patch("time.time", return_value=NOW):
        catalog = archive_catalog(
            document,
            provider="EUROLEAGUE_LIVE",
            competition_code="E",
            season_start_year=2026,
            observed_at_utc=NOW - 1,
            ingested_at_utc=NOW,
        )

    ledger = LiveAnalysisLedger(path)
    fixtures = catalog["payload"]["fixtures"]
    # Commit in catalog order. The test later removes the native source row
    # for the second committed snapshot, after the first result INSERT.
    for fixture in fixtures:
        payload = live_payload(fixture["start_ts_utc"])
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
                    "observed_at_utc": fixture["start_ts_utc"] - 102,
                    "ingested_at_utc": fixture["start_ts_utc"] - 101,
                }
            ],
        )
        payload["home"].update(provider_id=fixture["home_team_id"])
        payload["away"].update(provider_id=fixture["away_team_id"])
        with patch("time.time", return_value=fixture["start_ts_utc"] - 100):
            _, created = ledger.commit(payload)
        if not created:
            raise AssertionError("TEST_FIXTURE_SNAPSHOT_NOT_CREATED")

    first_fixture = fixtures[0]
    first_id = first_fixture["provider_fixture_ids"][0]
    truncated = deepcopy(catalog["payload"])
    truncated["raw"]["data"] = [
        row for row in truncated["raw"]["data"]
        if row.get("identifier") == first_id
    ]
    return ledger, catalog, truncated


class LiveAnalysisReconcileRollbackTests(TestCase):
    def test_missing_source_fixture_rolls_back_prior_result_insert(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reconcile-rollback.sqlite"
            ledger, catalog, truncated = _prepared_ledger(path)
            statements = []
            original_connect = sqlite3.connect

            def traced_connect(*args, **kwargs):
                db = original_connect(*args, **kwargs)
                db.set_trace_callback(statements.append)
                return db

            # This controlled validator result simulates a catalog whose
            # fixture index contains two games but whose native page has lost
            # the second source row. The first result is inserted before the
            # second fixture must fail closed, exercising transaction rollback.
            with patch("live_analysis_ledger.validate_catalog", return_value=truncated):
                with patch("live_analysis_ledger.sqlite3.connect", side_effect=traced_connect):
                    with patch("time.time", return_value=NOW):
                        with self.assertRaisesRegex(
                            ValueError, "^RESULT_SOURCE_FIXTURE_MISSING$"
                        ):
                            ledger.reconcile(
                                catalog, trusted_sha256=catalog["sha256"]
                            )

            result_inserts = [
                sql for sql in statements
                if sql.lstrip().upper().startswith(
                    "INSERT INTO VERIFIED_ANALYSIS_RESULTS"
                )
            ]
            self.assertEqual(len(result_inserts), 1)
            self.assertTrue(
                any(sql.strip().upper() == "ROLLBACK" for sql in statements),
                statements,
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
            self.assertEqual(snapshot_count, 2)
            self.assertEqual(receipt_count, 2)
            integrity = ledger.integrity()
            self.assertEqual(integrity["sqlite"], "ok")
            self.assertEqual(integrity["verified_results"], 0)

    def test_native_source_payload_must_be_a_list(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid-native-payload.sqlite"
            ledger, catalog, _ = _prepared_ledger(path)
            invalid = deepcopy(catalog["payload"])
            invalid["raw"]["data"] = None

            with patch("live_analysis_ledger.validate_catalog", return_value=invalid):
                with patch("time.time", return_value=NOW):
                    with self.assertRaisesRegex(
                        ValueError, "^RESULT_SOURCE_FIXTURE_PAYLOAD_INVALID$"
                    ):
                        ledger.reconcile(
                            catalog, trusted_sha256=catalog["sha256"]
                        )

            with sqlite3.connect(path) as db:
                result_count = db.execute(
                    "SELECT COUNT(*) FROM verified_analysis_results"
                ).fetchone()[0]
            self.assertEqual(result_count, 0)

    def test_snapshot_scan_is_ordered_by_rowid(self):
        source = " ".join(inspect.getsource(LiveAnalysisLedger.reconcile).split())
        self.assertIn("ORDER BY s.rowid", source)
