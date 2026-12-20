"""Transaction rollback contract for missing native result fixtures."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import inspect
import json
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ledger_reports import LedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from hybrid_engine.ledger_result_probe import classify_result
from season_archive_inventory import archive_catalog
from tests.test_release_integration import live_payload, MODEL_DIGEST
from tests.test_season_archive_audit import euro, nba, NOW, START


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


def _prepared_espn_ledger(path):
    target = nba("401000123")
    decoy = nba("401000124")
    decoy["identifier"] = "401000123"
    decoy["date"] = _utc(START + 86400)
    decoy["competitions"][0]["competitors"][0]["team"]["id"] = "3"
    decoy["competitions"][0]["competitors"][1]["team"]["id"] = "4"
    document = {"events": [target, decoy]}

    with patch("time.time", return_value=NOW):
        catalog = archive_catalog(
            document,
            provider="ESPN",
            season_start_year=2026,
            observed_at_utc=NOW - 1,
            ingested_at_utc=NOW,
        )

    fixture = next(
        item for item in catalog["payload"]["fixtures"]
        if "401000123" in item["provider_fixture_ids"]
    )
    ledger = LiveAnalysisLedger(path)
    payload = live_payload(START)
    payload.update(
        league="NBA",
        season="2026/2027",
        fixture_id=fixture["canonical_id"],
        scope="REGULATION_ONLY",
        model_digest=MODEL_DIGEST,
        model_version="SYNTHETIC_ESPN_ID_TEST",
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
    with patch("time.time", return_value=START - 100):
        _, created = ledger.commit(payload)
    if not created:
        raise AssertionError("TEST_FIXTURE_SNAPSHOT_NOT_CREATED")
    with patch("time.time", return_value=NOW):
        ledger.reconcile(catalog, trusted_sha256=catalog["sha256"])
    return ledger, catalog, fixture


class LiveAnalysisReconcileRollbackTests(TestCase):
    def test_espn_uses_event_id_and_ignores_identifier_collision(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reconcile-espn-id.sqlite"
            ledger, catalog, fixture = _prepared_espn_ledger(path)
            service = LedgerReports(path)
            with sqlite3.connect(path) as db:
                raw, pin = db.execute(
                    "SELECT payload, sha256 FROM verified_analysis_results "
                    "WHERE league='NBA'"
                ).fetchone()
                snapshot_raw, snapshot_pin, league, fixture_id, model = db.execute(
                    "SELECT payload, sha256, league, fixture_id, model_digest "
                    "FROM live_analysis_snapshots WHERE league='NBA'"
                ).fetchone()

            forecast = LiveAnalysisLedger._decode(
                snapshot_raw,
                snapshot_pin,
                expected=(league, fixture_id, model),
            )
            result = json.loads(raw)
            self.assertEqual(len(result["source_fixture"]), 1)
            self.assertEqual(
                result["source_fixture"][0]["id"],
                fixture["provider_fixture_ids"][0],
            )
            with patch("time.time", return_value=NOW):
                verdict = classify_result(service, raw, pin, forecast)
            self.assertEqual(verdict[0], "verified", verdict)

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


    def test_snapshot_scan_uses_rowid_order_under_reverse_unordered_selects(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reconcile-order.sqlite"
            ledger, catalog, _ = _prepared_ledger(path)

            query = (
                "SELECT s.payload,s.sha256 FROM live_analysis_snapshots s "
                "JOIN live_analysis_commit_receipts r "
                "USING(league,fixture_id,model_digest)"
            )
            with sqlite3.connect(path) as db:
                db.execute("PRAGMA reverse_unordered_selects=ON")
                unordered = [
                    json.loads(row[0])["fixture_id"]
                    for row in db.execute(query).fetchall()
                ]
                expected = [
                    json.loads(row[0])["fixture_id"]
                    for row in db.execute(query + " ORDER BY s.rowid").fetchall()
                ]
                self.assertEqual(len(expected), 2)
                self.assertNotEqual(
                    unordered,
                    expected,
                    "TEST_PRECONDITION_FAILED: unordered scan did not differ "
                    "from explicit rowid order",
                )
                db.executescript(
                    """
                    CREATE TABLE result_insert_order (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        fixture_id TEXT NOT NULL
                    );
                    CREATE TRIGGER capture_result_insert_order
                    AFTER INSERT ON verified_analysis_results
                    BEGIN
                        INSERT INTO result_insert_order(fixture_id)
                        VALUES (NEW.fixture_id);
                    END;
                    """
                )

            original_connect = sqlite3.connect

            def reverse_unordered_connect(*args, **kwargs):
                db = original_connect(*args, **kwargs)
                db.execute("PRAGMA reverse_unordered_selects=ON")
                return db

            with patch(
                "live_analysis_ledger.sqlite3.connect",
                side_effect=reverse_unordered_connect,
            ):
                with patch("time.time", return_value=NOW):
                    inserted = ledger.reconcile(
                        catalog, trusted_sha256=catalog["sha256"]
                    )

            self.assertEqual(inserted, 2)
            with sqlite3.connect(path) as db:
                actual = [
                    row[0]
                    for row in db.execute(
                        "SELECT fixture_id FROM result_insert_order "
                        "ORDER BY sequence"
                    ).fetchall()
                ]

            self.assertEqual(
                actual,
                expected,
                "reconcile did not process committed snapshots in rowid order",
            )
