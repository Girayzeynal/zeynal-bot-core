"""Regression tests for per-model history isolation; synthetic SQLite only."""
import hashlib
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from hybrid_engine.history_reports import read_history
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_ledger_reports import fixture


def test_history_keeps_valid_fixture_and_excludes_corrupt_fixture_without_mutation():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        _, game = fixture(path, settled=False)
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, 1, "{}", "0"*64))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, "0"*64, 2))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        report = read_history(RuntimeLedgerReports(path), "NBA")
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        assert before == after
        assert report["status"] == "VERIFIED_LIVE_REPORT"
        assert [row["fixture_id"] for row in report["forecasts"]] == [game["canonical_id"]]
        assert report["rejected_fixture_groups"] == 1
        assert report["rejected_model_records"] == 1
        assert report["partial_archive"] is True


def test_history_isolates_corrupt_model_from_valid_sibling_for_same_fixture():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        _, game = fixture(path, settled=False, models=2)
        with sqlite3.connect(path) as db:
            rows = db.execute(
                "SELECT model_digest FROM live_analysis_snapshots "
                "WHERE league='NBA' AND fixture_id=? ORDER BY model_digest",
                (game["canonical_id"],)).fetchall()
            corrupt_model = rows[0][0]
            # Synthetic test only: simulate an immutable-row tamper after
            # dropping the guard in this disposable database.
            db.execute("DROP TRIGGER live_analysis_no_update")
            db.execute(
                "UPDATE live_analysis_snapshots SET payload=? "
                "WHERE league='NBA' AND fixture_id=? AND model_digest=?",
                ("{}", game["canonical_id"], corrupt_model))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        report = read_history(RuntimeLedgerReports(path), "NBA")
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        assert before == after
        assert len(report["forecasts"]) == 1
        assert report["forecasts"][0]["model_digest"] != corrupt_model
        assert report["rejected_model_records"] == 1
        assert report["rejected_fixture_groups"] == 1
        assert report["rejected_error_codes"] == {"LIVE_SNAPSHOT_HASH_MISMATCH": 1}


def test_unconfirmed_snapshots_are_separate_and_not_counted_as_rejected():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        fixture(path, settled=False)
        with sqlite3.connect(path) as db:
            db.execute("DROP TRIGGER live_receipt_no_delete")
            db.execute("DELETE FROM live_analysis_commit_receipts")
        report = read_history(RuntimeLedgerReports(path), "NBA")
        assert report["forecasts"] == []
        assert report["rejected_fixture_groups"] == 0
        assert report["rejected_model_records"] == 0
        assert report["unconfirmed_snapshot_groups"] == 1
        assert report["unconfirmed_snapshot_records"] == 1
        assert report["partial_archive"] is False


def test_history_missing_archive_is_read_only_and_not_created():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "missing.sqlite"
        report = read_history(RuntimeLedgerReports(path), "NBA")
        assert report["status"] == "ARCHIVE_UNAVAILABLE"
        assert not path.exists()


def test_history_rejects_symlinked_archive():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "real.sqlite"
        fixture(path, settled=False)
        link = Path(tmp) / "link.sqlite"
        link.symlink_to(path)
        try:
            read_history(RuntimeLedgerReports(link), "NBA")
        except ValueError as exc:
            assert "SYMLINK" in str(exc)
        else:
            raise AssertionError("symlinked history database accepted")
